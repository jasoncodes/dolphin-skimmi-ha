"""Connection ownership through response, cancellation and graceful close."""

import asyncio

import pytest

from custom_components.dolphin_skimmi.connection_manager import (
    ConnectionLifecycleManager,
    ConnectionReason,
)
from custom_components.dolphin_skimmi.control import ControlEngine
from custom_components.dolphin_skimmi.protocol import (
    build_frame,
    crc_trailer,
    parse_frames,
)
from custom_components.dolphin_skimmi.request_session import ConfigurationRequestSession
from custom_components.dolphin_skimmi.telemetry import TelemetryEngine
from custom_components.dolphin_skimmi.transport import SerializedFrameWriter


def response(opcode, body):
    frame = build_frame(opcode, body)
    raw = frame[:-4][:4] + bytes((0x6E, 0x64)) + frame[:-4][6:]
    return raw + crc_trailer(raw)


async def noop(*_args):
    pass


def test_same_reason_handles_release_independently():
    manager = ConnectionLifecycleManager()
    first = manager.acquire(ConnectionReason.CONFIG)
    second = manager.acquire(ConnectionReason.CONFIG)
    first.release()
    first.release()
    assert not manager.can_disconnect()
    second.release()
    assert manager.can_disconnect()


async def test_closing_blocks_acquisition_until_transport_teardown_finishes():
    manager = ConnectionLifecycleManager()
    assert manager.begin_close()
    with pytest.raises(ConnectionError, match="closing"):
        manager.acquire(ConnectionReason.CONFIG)
    waiting = asyncio.create_task(manager.wait_until_open())
    await asyncio.sleep(0)
    assert not waiting.done()
    manager.finish_close()
    await waiting
    with manager.acquire(ConnectionReason.CONFIG):
        assert not manager.begin_close()
    assert manager.begin_close()
    manager.finish_close()


@pytest.mark.parametrize("ending", ["response", "cancel", "timeout", "loss"])
async def test_configuration_read_owns_connection_until_its_own_completion(ending):
    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        assert not manager.can_disconnect()
        sent.set()

    session = ConfigurationRequestSession(
        send_frame=send, acquire_lease=manager.acquire
    )
    task = asyncio.create_task(session.read_config(0x15, 0x01, timeout=0.02))
    await sent.wait()
    assert not manager.can_disconnect()
    assert manager.reasons == (ConnectionReason.SNAPSHOT,)
    if ending == "response":
        frames, _ = parse_frames(response("0202", bytes.fromhex("50150102b0040000")))
        session.accept_protocol_frame(frames[0])
        assert (await task).value == 1200
    elif ending == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif ending == "timeout":
        with pytest.raises(TimeoutError):
            await task
    else:
        session.fail_pending(ConnectionError("lost"))
        with pytest.raises(ConnectionError):
            await task
    assert manager.can_disconnect()


async def test_configuration_write_transport_loss_fails_ack_and_releases_handle():
    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        sent.set()

    session = ConfigurationRequestSession(
        send_frame=send, acquire_lease=manager.acquire
    )
    task = asyncio.create_task(session.write_config(0x15, 0x01, 1200, timeout=30))
    await sent.wait()
    session.fail_pending(ConnectionError("lost"))
    with pytest.raises(ConnectionError):
        await task
    assert manager.can_disconnect()


async def test_control_ack_retains_ownership_after_write():
    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        sent.set()

    engine = ControlEngine(send_frame=send, acquire_lease=manager.acquire)
    task = asyncio.create_task(engine._send_tracked(0x0109))
    await sent.wait()
    assert not manager.can_disconnect()
    frames, _ = parse_frames(response("0901", bytes.fromhex("50000000")))
    engine.accept_protocol_frame(frames[0])
    await task
    assert manager.can_disconnect()
    await engine.async_shutdown()


async def test_frame_waiting_for_writer_lock_owns_connection_and_cancellation_releases():
    manager = ConnectionLifecycleManager()
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def send(_frame):
        entered.set()
        await finish.wait()

    writer = SerializedFrameWriter(send, acquire_lease=manager.acquire)
    first = asyncio.create_task(writer.write(b"a"))
    await entered.wait()
    second = asyncio.create_task(writer.write(b"b"))
    await asyncio.sleep(0)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert not manager.can_disconnect()
    finish.set()
    await first
    assert manager.can_disconnect()


async def test_telemetry_responses_release_only_the_matching_request():
    manager = ConnectionLifecycleManager()
    engine = TelemetryEngine(
        send_frame=noop, reset_connection=noop, acquire_lease=manager.acquire
    )
    await engine.session_started()
    assert len(manager._leases) == 3
    engine.handle_protocol_notification(
        None,
        response("0701", bytes([0x50, 7, 0, 1, 0, 70, 0, 45, 0, 0, 0, 0, 0, 0, 17, 0])),
    )
    assert len(manager._leases) == 2
    await engine.session_stopped()
    assert manager.can_disconnect()


async def test_telemetry_timeout_transfers_response_ownership_to_recovery():
    manager = ConnectionLifecycleManager()
    reset = asyncio.Event()

    async def reset_connection(_reason):
        reset.set()

    engine = TelemetryEngine(
        send_frame=noop,
        reset_connection=reset_connection,
        acquire_lease=manager.acquire,
    )
    engine.STALE_SECONDS = 0.01
    await engine.session_started()
    await asyncio.sleep(0.02)
    assert not reset.is_set()
    assert manager.reasons == (ConnectionReason.RECOVERY,)
    assert not manager.can_disconnect()
    await engine.session_stopped()
    assert manager.can_disconnect()


async def test_telemetry_write_cancellation_releases_pending_request():
    manager = ConnectionLifecycleManager()
    entered = asyncio.Event()

    async def send(_frame):
        entered.set()
        await asyncio.Event().wait()

    engine = TelemetryEngine(
        send_frame=send, reset_connection=noop, acquire_lease=manager.acquire
    )
    task = asyncio.create_task(engine.session_started())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager.can_disconnect()
    await engine.session_stopped()


@pytest.mark.parametrize("reply", ["ack", "reject", "timeout", "loss"])
async def test_recovery_write_retains_lease_until_bounded_response(reply, monkeypatch):
    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        sent.set()

    engine = ControlEngine(send_frame=send, acquire_lease=manager.acquire)
    monkeypatch.setattr(
        "custom_components.dolphin_skimmi.control.ACK_TIMEOUT_SECONDS", 0.02
    )
    task = asyncio.create_task(engine._send_best_effort_all_off())
    await sent.wait()
    assert not task.done()
    assert not manager.can_disconnect()
    if reply in {"ack", "reject"}:
        body = bytes.fromhex("50000000" if reply == "ack" else "86000000")
        frames, _ = parse_frames(response("0901", body))
        engine.accept_protocol_frame(frames[0])
    elif reply == "loss":
        engine.notify_transport_lost()
    await task
    assert manager.can_disconnect()
    await engine.async_shutdown()


async def test_raw_command_waits_for_data_response_without_assuming_success_ack():
    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        sent.set()

    engine = ControlEngine(send_frame=send, acquire_lease=manager.acquire)
    task = asyncio.create_task(engine.async_send_command(0x0013))
    await sent.wait()
    assert not task.done()
    assert not manager.can_disconnect()
    frames, _ = parse_frames(response("1300", b"device info"))
    engine.accept_protocol_frame(frames[0])
    await task
    assert manager.can_disconnect()
    await engine.async_shutdown()


async def test_shutdown_recovery_waits_for_ack_before_releasing_ownership():
    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        sent.set()

    engine = ControlEngine(send_frame=send, acquire_lease=manager.acquire)
    engine._raw_manual_shutdown_armed = True
    task = asyncio.create_task(engine.async_shutdown())
    await sent.wait()
    assert not task.done()
    assert not manager.can_disconnect()
    frames, _ = parse_frames(response("0901", bytes.fromhex("50000000")))
    engine.accept_protocol_frame(frames[0])
    await task
    assert manager.can_disconnect()


async def test_cancelled_caller_does_not_release_shared_connection_setup():
    manager = ConnectionLifecycleManager()
    started = asyncio.Event()
    finish = asyncio.Event()

    async def connect():
        started.set()
        await finish.wait()

    caller = asyncio.create_task(manager.run_shared(connect))
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not manager.can_disconnect()
    finish.set()
    await manager.run_shared(connect)
    assert manager.can_disconnect()


async def test_cancelled_manual_caller_retains_stream_ownership():
    from custom_components.dolphin_skimmi.telemetry import SystemStatus

    manager = ConnectionLifecycleManager()
    sent = asyncio.Event()

    async def send(_frame):
        sent.set()

    engine = ControlEngine(send_frame=send, acquire_lease=manager.acquire)
    engine._last_system_status = SystemStatus(7, 1, 45, 8, 17, 0, 80)
    caller = asyncio.create_task(
        engine.async_manual_control(channel="drive", direction="forward", latch=True)
    )
    await sent.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not manager.can_disconnect()
    frames, _ = parse_frames(response("0901", bytes.fromhex("50000000")))
    engine.accept_protocol_frame(frames[0])
    worker = engine._manual_worker_task
    if worker is not None:
        await worker
    await asyncio.sleep(0)
    assert not manager.can_disconnect()
    engine._stop_manual_stream()
    assert manager.can_disconnect()
    engine.manual.clear()
    engine._manual_status_observed = False
    engine._last_system_status = None
    await engine.async_shutdown()


async def test_background_snapshots_do_not_roll_an_unanswered_request_forward():
    manager = ConnectionLifecycleManager()
    writes = []

    async def send(frame):
        writes.append(frame)

    engine = TelemetryEngine(
        send_frame=send, reset_connection=noop, acquire_lease=manager.acquire
    )
    await engine.session_started()
    for _ in range(3):
        engine._debug_generation += 1
        await engine.request_snapshot()
    assert len(writes) == 3
    assert len(manager._leases) == 3
    engine.handle_protocol_notification(
        None, response("0d00", bytes.fromhex("5000e22a31000d012f000000"))
    )
    engine.handle_protocol_notification(
        None,
        response("0701", bytes([0x50, 7, 0, 1, 0, 70, 0, 45, 0, 0, 0, 0, 0, 0, 17, 0])),
    )
    engine.handle_protocol_notification(
        None, response("1300", bytes([0x50]) + bytes(39))
    )
    assert manager.can_disconnect()
    assert all(not pending for pending in engine._pending.values())
    await engine.session_stopped()


async def test_idle_shutdown_does_not_acquire_control_ownership():
    manager = ConnectionLifecycleManager()
    acquisitions = []
    writes = []

    def acquire(reason):
        acquisitions.append(reason)
        return manager.acquire(reason)

    async def send(frame):
        writes.append(frame)

    engine = ControlEngine(send_frame=send, acquire_lease=acquire)
    await engine.async_shutdown()
    assert acquisitions == []
    assert writes == []
    assert manager.can_disconnect()


async def test_manual_release_does_not_wait_for_movement_ack(monkeypatch):
    import custom_components.dolphin_skimmi.control as module

    monkeypatch.setattr(module, "MANUAL_REPEAT_SECONDS", 0.01)
    writes = []

    async def send(frame):
        frames, _ = parse_frames(frame)
        writes.append(frames[0].body)

    engine = ControlEngine(send_frame=send)
    await engine.async_manual_control(channel="drive", direction="forward", latch=True)
    await engine.async_manual_control(channel="drive", direction="release")
    # Release removes an override; stop explicitly clears a latch.
    await engine.async_manual_control(channel="drive", direction="stop")
    assert writes[-1] == bytes(4)
    await asyncio.sleep(0.025)
    assert writes[-1] == bytes(4)
    engine._stop_manual_stream()
    engine._cancel_manual_idle_exit()
    engine.manual.clear()


async def test_manual_ack_silence_recovers_and_stops_repeats(monkeypatch):
    import custom_components.dolphin_skimmi.control as module

    monkeypatch.setattr(module, "MANUAL_REPEAT_SECONDS", 0.01)
    monkeypatch.setattr(module, "MANUAL_ACK_SILENCE_SECONDS", 0.025)
    recovered = asyncio.Event()
    engine = ControlEngine(send_frame=noop)

    async def recover(error):
        assert isinstance(error, module.ControlAckTimeout)
        recovered.set()

    engine._async_manual_safety_stop = recover
    await engine.async_manual_control(channel="drive", direction="forward", latch=True)
    await asyncio.wait_for(recovered.wait(), 0.2)
    assert engine._manual_stream_task is None
    assert not engine.manual.snapshot.active
    engine._cancel_manual_idle_exit()


async def test_manual_acks_refresh_shared_heartbeat_and_exit_stops_repeats(monkeypatch):
    import custom_components.dolphin_skimmi.control as module

    monkeypatch.setattr(module, "MANUAL_REPEAT_SECONDS", 0.01)
    monkeypatch.setattr(module, "MANUAL_ACK_SILENCE_SECONDS", 0.025)
    writes = []
    engine = None

    async def send(frame):
        frames, _ = parse_frames(frame)
        command = frames[0]
        writes.append(command.opcode_value)
        replies, _ = parse_frames(
            response(command.opcode_value.to_bytes(2, "little").hex(), bytes.fromhex("50000000"))
        )
        engine.accept_protocol_frame(replies[0])

    engine = ControlEngine(send_frame=send)
    await engine.async_manual_control(channel="drive", direction="forward", latch=True)
    await asyncio.sleep(0.06)
    assert engine._manual_stream_task is not None
    assert writes.count(0x0109) >= 3
    await engine._send_control_command(0x010A)
    count = len(writes)
    await asyncio.sleep(0.025)
    assert len(writes) == count
    assert engine._manual_stream_task is None
    engine._cancel_manual_idle_exit()
    engine.manual.clear()


async def test_poll_reads_wait_for_matching_response_but_controls_bypass():
    sent = []

    async def send(frame):
        sent.append(frame)

    writer = SerializedFrameWriter(send, serialize_reads=True)
    await writer.write(build_frame("0d00"))
    next_read = asyncio.create_task(writer.write(build_frame("0701")))
    await asyncio.sleep(0)
    assert len(sent) == 1
    await writer.write(build_frame("0901", bytes(4)))
    assert len(sent) == 2
    # An unrelated or malformed response must not unlock the next read.
    frames, _ = parse_frames(response("0701", b"bad"))
    writer.accept_protocol_frame(frames[0])
    await asyncio.sleep(0)
    assert not next_read.done()
    frames, _ = parse_frames(response("0d00", bytes.fromhex("5000af2d2400f10063000000")))
    writer.accept_protocol_frame(frames[0])
    await next_read
    assert sent[-1] == build_frame("0701")
    writer.reset()


async def test_read_timeout_advances_queue_and_reset_rejects_queued_reads():
    writer = SerializedFrameWriter(noop, serialize_reads=True)
    writer.READ_TIMEOUT_SECONDS = 0.01
    await writer.write(build_frame("0d00"))
    await asyncio.wait_for(writer.write(build_frame("1300")), 1)
    queued = asyncio.create_task(writer.write(build_frame("0701")))
    await asyncio.sleep(0)
    writer.reset()
    with pytest.raises(ConnectionError):
        await queued


async def test_configuration_read_requires_matching_group_and_parameter():
    from custom_components.dolphin_skimmi.protocol import build_configuration_read_body
    writer = SerializedFrameWriter(noop, serialize_reads=True)
    await writer.write(build_frame("0202", build_configuration_read_body(0x15, 1)))
    queued = asyncio.create_task(writer.write(build_frame("1300")))
    await asyncio.sleep(0)
    frames, _ = parse_frames(response("0202", bytes.fromhex("50150202b0040000")))
    writer.accept_protocol_frame(frames[0])
    await asyncio.sleep(0)
    assert not queued.done()
    frames, _ = parse_frames(response("0202", bytes.fromhex("50150102b0040000")))
    writer.accept_protocol_frame(frames[0])
    await queued
    writer.reset()
