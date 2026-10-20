"""Tests for the dependency-free Skimmi control engine."""

import asyncio

import pytest

import custom_components.dolphin_skimmi.control as control_module
from custom_components.dolphin_skimmi.control import (
    ControlAckTimeout,
    ControlCommandRejected,
    ControlEngine,
)
from custom_components.dolphin_skimmi.protocol import ProtocolFrame, build_manual_body
from custom_components.dolphin_skimmi.telemetry import SystemStatus

SUCCESS = b"\x50\x00\x00\x00"


def status(
    *,
    program: str = "edge",
    operating_state: str = "idle",
    duration: int = 90,
) -> SystemStatus:
    """Build the small set of status fields used by control tests."""
    main_state = {
        "initializing": 0,
        "active": 2,
        "finishing": 4,
        "idle": 7,
    }[operating_state]
    operation_type = {
        "eco": 0x11,
        "edge_free": 0x00,
        "edge": 0x21,
        "leaves": 0x20,
        "manual": 0x11,
        "pickup": 0x11,
    }[program]
    cycle_type = {
        "manual": 8,
        "pickup": 5,
    }.get(program, 0)
    return SystemStatus(main_state, 0, duration, cycle_type, operation_type, 0, 80)


def response(opcode: int, body: bytes = SUCCESS) -> ProtocolFrame:
    """Build a valid response-shaped frame for the ACK router."""
    return ProtocolFrame(
        raw=b"",
        destination=0x6E,
        source=0x64,
        opcode=opcode.to_bytes(2, "little").hex(),
        body=body,
        valid_crc=True,
    )


@pytest.mark.asyncio
async def test_reboot_sends_once_without_requesting_status() -> None:
    harness = Harness()
    await harness.engine.async_reboot()
    assert harness.writes == [(0x0317, b"")]
    assert harness.status_requests == 0


@pytest.mark.asyncio
async def test_reboot_timeout_does_not_retry_or_send_motor_commands(monkeypatch) -> None:
    harness = Harness()
    monkeypatch.setattr(control_module, "ACK_TIMEOUT_SECONDS", 0.01)

    async def send_without_ack(frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _ = parse_frames(frame)
        harness.writes.append((frames[0].opcode_value, frames[0].body))

    harness.engine._send_frame = send_without_ack
    with pytest.raises(ControlAckTimeout):
        await harness.engine.async_reboot()
    assert harness.writes == [(0x0317, b"")]
    assert harness.status_requests == 0


class Harness:
    """Automatically acknowledge writes and expose fresh status requests."""

    def __init__(self, *, status_value: SystemStatus | None = None) -> None:
        self.writes: list[tuple[int, bytes]] = []
        self.status_requests = 0
        self.status_value = status_value
        self.engine = ControlEngine(
            send_frame=self.send,
            request_status=self.request_status,
        )

    async def send(self, frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _remaining = parse_frames(frame)
        assert len(frames) == 1
        command = frames[0]
        self.writes.append((command.opcode_value, command.body))
        self.engine.accept_protocol_frame(response(command.opcode_value))

    async def request_status(self) -> None:
        self.status_requests += 1
        if self.status_value is not None:
            self.engine.accept_system_status(self.status_value)


@pytest.mark.parametrize(
    ("program", "expected_body"),
    [
        ("eco", bytes.fromhex("0011007800000000")),
        ("edge_free", bytes.fromhex("0000005a00780000")),
        ("edge", bytes.fromhex("0921005a00780000")),
        ("leaves", bytes.fromhex("0020005a00780000")),
    ],
)
async def test_start_uses_the_shared_program_body(
    program: str, expected_body: bytes
) -> None:
    harness = Harness(status_value=status(program=program))

    await harness.engine.async_start_program(program)

    assert harness.writes[-1] == (0x0300, expected_body)
    assert harness.status_requests == 1


async def test_vacuum_start_starts_eco_without_configuring_it() -> None:
    harness = Harness(status_value=status(program="eco", duration=20))

    await harness.engine.async_start_cleaning()

    assert harness.writes == [(0x0300, bytes.fromhex("0011007800000000"))]


async def test_start_rejects_unsupported_program() -> None:
    harness = Harness()

    with pytest.raises(ValueError, match="unsupported cleaning program"):
        await harness.engine.async_start_program("manual")


async def test_start_exits_manual_mode_before_automatic_start() -> None:
    harness = Harness(status_value=status(program="edge"))
    harness.engine.accept_system_status(status(program="manual"))

    await harness.engine.async_start_program("edge")

    assert [opcode for opcode, _body in harness.writes] == [
        0x010A,
        0x0300,
    ]


@pytest.mark.parametrize("manual", [False, True])
async def test_stop_handles_automatic_and_manual_states(manual: bool) -> None:
    harness = Harness(status_value=status(program="edge", operating_state="active"))
    if manual:
        harness.engine.accept_system_status(status(program="manual"))

    await harness.engine.async_stop_cleaning()

    expected = [0x010A] if manual else [0x0301]
    assert [opcode for opcode, _body in harness.writes] == expected


@pytest.mark.parametrize(
    ("action", "expected_body"),
    [
        ("spin", bytes.fromhex("e21e0000")),
        ("come_over", bytes.fromhex("a6a60000")),
    ],
)
async def test_pickup_control_enters_pickup_and_sends_one_movement_frame(
    monkeypatch, action: str, expected_body: bytes
) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))

    await harness.engine.async_pickup_control(action=action)

    assert harness.writes == [
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, expected_body),
    ]
    assert harness.engine.pickup_action == action
    await harness.engine.async_shutdown()


async def test_pickup_control_stops_active_cleaning_before_pickup(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness()
    harness.engine.accept_system_status(
        status(program="edge", operating_state="active")
    )

    async def request_idle_status() -> None:
        harness.status_requests += 1
        harness.engine.accept_system_status(
            status(program="edge", operating_state="idle")
        )

    harness.engine._request_status = request_idle_status

    await harness.engine.async_pickup_control(action="come_over")

    assert harness.writes == [
        (0x0301, b""),
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, bytes.fromhex("a6a60000")),
    ]
    assert harness.status_requests == 1
    await harness.engine.async_shutdown()


async def test_pickup_stop_cancels_latch_and_sends_acknowledged_all_off(
    monkeypatch,
) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))

    await harness.engine.async_pickup_control(action="come_over")
    await harness.engine.async_pickup_control(action="stop")
    await asyncio.sleep(0.04)

    assert harness.engine.pickup_action is None
    assert harness.writes == [
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, bytes.fromhex("a6a60000")),
        (0x0109, bytes(4)),
        (0x010A, b""),
    ]


async def test_pickup_shutdown_cancels_latch_and_sends_all_off(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))

    await harness.engine.async_pickup_control(action="spin")
    await harness.engine.async_shutdown()
    await asyncio.sleep(0.04)

    assert harness.engine.pickup_action is None
    assert harness.writes == [
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, bytes.fromhex("e21e0000")),
        (0x0109, bytes(4)),
        (0x010A, b""),
    ]


async def test_replacement_pickup_action_invalidates_old_latch(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))

    await harness.engine.async_pickup_control(action="spin")
    await harness.engine.async_pickup_control(action="come_over")
    await asyncio.sleep(0.02)

    assert harness.engine.pickup_action == "come_over"
    assert harness.writes == [
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, bytes.fromhex("e21e0000")),
        (0x0109, bytes.fromhex("a6a60000")),
    ]
    await harness.engine.async_pickup_control(action="stop")


async def test_manual_control_replaces_pickup_latch(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))

    await harness.engine.async_pickup_control(action="spin")
    harness.status_value = status(program="manual")
    await harness.engine.async_manual_control_raw(
        right_speed=1,
        left_speed=2,
        front_speed=3,
        timeout=1,
    )
    await asyncio.sleep(0.04)

    assert harness.engine.pickup_action is None
    assert harness.writes[-1] == (0x0109, bytes.fromhex("01020300"))
    harness.engine.manual.clear()
    await harness.engine.async_shutdown()


async def test_pickup_latch_persists_and_accepts_steering(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))
    await harness.engine.async_pickup_control(action="come_over")
    assert harness.engine.manual.snapshot.drive_latch == "forward"
    assert harness.engine.manual.current_speeds() == (-90, -90, 0)
    await harness.engine.async_manual_control(
        channel="drive", direction="steer_left", timeout=5
    )
    assert harness.engine.manual.current_speeds() == (-90, -18, 0)
    assert harness.engine.pickup_action == "come_over"
    await harness.engine.async_manual_control(channel="drive", direction="release")
    assert harness.engine.manual.current_speeds() == (-90, -90, 0)
    assert sum(opcode == 0x010C for opcode, _ in harness.writes) == 1
    await harness.engine.async_manual_control(channel="drive", direction="stop")
    assert harness.engine.manual.snapshot.drive_latch is None
    assert harness.engine.pickup_action is None
    assert harness.engine._manual_stream_task is None
    assert harness.writes[-1] == (0x010A, b"")


async def test_pickup_spin_is_manual_turn_latch(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))
    await harness.engine.async_pickup_control(action="spin")
    assert harness.engine.manual.snapshot.drive_latch == "turn_left"
    assert harness.engine.manual.current_speeds() == (-30, 30, 0)
    harness.engine.accept_system_status(status(program="eco"))
    assert not harness.engine.manual.snapshot.active
    assert harness.engine._manual_stream_task is None
    assert harness.engine.pickup_action is None


async def test_transport_loss_invalidates_pickup_latch(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))

    await harness.engine.async_pickup_control(action="come_over")
    harness.engine.notify_transport_lost()
    await asyncio.sleep(0.03)

    assert harness.engine.pickup_action is None
    assert harness.writes[-1] == (0x0109, bytes.fromhex("a6a60000"))


async def test_idle_status_cancels_pickup_latch(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    harness = Harness(status_value=status(program="edge"))
    await harness.engine.async_pickup_control(action="come_over")
    harness.engine.accept_system_status(
        status(program="manual", operating_state="active")
    )
    assert harness.engine.pickup_action == "come_over"
    writes = list(harness.writes)
    harness.engine.accept_system_status(status(program="eco"))
    assert harness.engine.pickup_action is None
    await asyncio.sleep(0.03)
    assert harness.writes == writes


async def test_pickup_mode_rejection_attempts_untracked_all_off(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    writes: list[tuple[int, bytes]] = []
    engine: ControlEngine

    async def send(frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _remaining = parse_frames(frame)
        command = frames[0]
        writes.append((command.opcode_value, command.body))
        body = b"\x51\x00\x00\x00" if command.opcode_value == 0x010C else SUCCESS
        engine.accept_protocol_frame(response(command.opcode_value, body))

    engine = ControlEngine(send_frame=send)
    engine.accept_system_status(status(program="edge"))

    with pytest.raises(ControlCommandRejected):
        await engine.async_pickup_control(action="spin")

    assert writes == [
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, bytes(4)),
    ]
    assert engine.pickup_action is None


async def test_pickup_ack_timeout_attempts_one_untracked_all_off(monkeypatch) -> None:
    monkeypatch.setattr(control_module, "PICKUP_MODE_SETTLE_SECONDS", 0)
    monkeypatch.setattr(control_module, "ACK_TIMEOUT_SECONDS", 0.01)
    writes: list[tuple[int, bytes]] = []
    resets: list[str] = []
    engine: ControlEngine

    async def send(frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _remaining = parse_frames(frame)
        command = frames[0]
        writes.append((command.opcode_value, command.body))
        if command.opcode_value == 0x0109 and command.body == bytes(4):
            engine.accept_protocol_frame(response(command.opcode_value))

    async def reset(reason: str) -> None:
        resets.append(reason)

    engine = ControlEngine(send_frame=send, reset_transport=reset)
    engine.accept_system_status(status(program="edge"))

    with pytest.raises(ControlAckTimeout):
        await engine.async_pickup_control(action="come_over")

    assert writes == [
        (0x0109, bytes(4)),
        (0x010C, b""),
        (0x0109, bytes(4)),
    ]
    assert resets == ["control_ack_timeout"]
    assert engine.pickup_action is None


async def test_pickup_control_rejects_unknown_action() -> None:
    harness = Harness(status_value=status(program="edge"))

    with pytest.raises(ValueError, match="spin, come_over, or stop"):
        await harness.engine.async_pickup_control(action="forward")

    assert harness.writes == []


@pytest.mark.parametrize("speed", [-128, 127])
async def test_manual_raw_accepts_signed_motor_bounds(speed: int) -> None:
    harness = Harness(status_value=status(program="manual"))

    await harness.engine.async_manual_control_raw(
        right_speed=speed,
        left_speed=0,
        front_speed=0,
        timeout=1,
    )

    assert harness.writes[-1][1] == bytes((speed & 0xFF, 0, 0, 0))
    await harness.engine.async_shutdown()


async def test_manual_deadline_replacement_and_expiry_all_off() -> None:
    harness = Harness(status_value=status(program="manual"))
    await harness.engine.async_manual_control_raw(
        right_speed=1, left_speed=1, front_speed=0, timeout=0.1
    )
    await asyncio.sleep(0.06)
    await harness.engine.async_manual_control_raw(
        right_speed=2, left_speed=2, front_speed=0, timeout=0.1
    )
    await asyncio.sleep(0.06)
    assert [body for opcode, body in harness.writes if opcode == 0x0109][-1] == bytes(
        (0, 0, 0, 0)
    ) or harness.engine.manual_snapshot.raw_speeds is not None
    await asyncio.sleep(0.06)

    assert harness.engine.manual_snapshot.raw_speeds is None
    assert harness.writes[-1] == (0x0109, bytes(4))
    await harness.engine.async_shutdown()


async def test_manual_queue_keeps_latest_stateful_request() -> None:
    writes: list[tuple[int, bytes]] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    engine: ControlEngine

    async def send(frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _remaining = parse_frames(frame)
        command = frames[0]
        writes.append((command.opcode_value, command.body))
        if len(writes) == 1:
            first_started.set()
            await release_first.wait()
        engine.accept_protocol_frame(response(command.opcode_value))

    engine = ControlEngine(send_frame=send)
    engine.accept_system_status(status(program="manual"))

    first = asyncio.create_task(
        engine.async_manual_control(channel="drive", direction="backward", latch=True)
    )
    await first_started.wait()

    second = asyncio.create_task(
        engine.async_manual_control(channel="drive", direction="forward", latch=True)
    )
    third = asyncio.create_task(
        engine.async_manual_control(channel="drive", direction="steer_right", timeout=1)
    )
    await asyncio.sleep(0)

    assert writes == [(0x0109, build_manual_body(100, 100, 0))]
    assert engine.manual_snapshot.drive_latch == "forward"
    assert engine.manual_snapshot.drive_command == "steer_right"

    release_first.set()
    await asyncio.gather(first, second, third)

    assert writes == [
        (0x0109, build_manual_body(100, 100, 0)),
        (0x0109, build_manual_body(0, 0, 0)),
        (0x0109, build_manual_body(-20, -100, 0)),
    ]
    await engine.async_shutdown()


async def test_zero_manual_command_is_one_direct_all_off() -> None:
    harness = Harness(status_value=status(program="manual"))

    await harness.engine.async_manual_control_raw(
        right_speed=0, left_speed=0, front_speed=0, timeout=1
    )

    assert harness.writes == [(0x0109, bytes(4))]
    assert not harness.engine.manual_snapshot.active
    assert harness.status_requests == 0


async def test_raw_manual_send_arms_shutdown_all_off_only_for_four_byte_body() -> None:
    harness = Harness()

    await harness.engine.async_send_command(0x0109, bytes.fromhex("01020300"))
    await harness.engine.async_shutdown()

    assert harness.writes == [
        (0x0109, bytes.fromhex("01020300")),
        (0x0109, bytes(4)),
    ]

    other = Harness()
    await other.engine.async_send_command(0x0109, b"")
    await other.engine.async_shutdown()
    assert other.writes == [(0x0109, b"")]


async def test_ack_timeout_sends_untracked_all_off_and_resets_transport(
    monkeypatch,
) -> None:
    writes: list[tuple[int, bytes]] = []
    resets: list[str] = []

    async def send(frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _remaining = parse_frames(frame)
        writes.append((frames[0].opcode_value, frames[0].body))

    async def reset(reason: str) -> None:
        resets.append(reason)

    async def request_status() -> None:
        return

    monkeypatch.setattr(control_module, "ACK_TIMEOUT_SECONDS", 0.01)
    engine = ControlEngine(
        send_frame=send,
        request_status=request_status,
        reset_transport=reset,
    )

    with pytest.raises(ControlAckTimeout):
        await engine._send_control_command(0x0300)

    assert writes == [(0x0300, b""), (0x0109, bytes(4))]
    assert resets == ["control_ack_timeout"]


async def test_same_opcode_ack_waiters_are_fifo() -> None:
    writes: list[tuple[int, bytes]] = []
    sent = asyncio.Event()

    async def send(frame: bytes) -> None:
        from custom_components.dolphin_skimmi.protocol import parse_frames

        frames, _remaining = parse_frames(frame)
        writes.append((frames[0].opcode_value, frames[0].body))
        if len(writes) == 2:
            sent.set()

    engine = ControlEngine(send_frame=send)
    first = asyncio.create_task(engine._send_tracked(0x0109, b"first"))
    second = asyncio.create_task(engine._send_tracked(0x0109, b"second"))
    await sent.wait()
    engine.accept_protocol_frame(response(0x0109, b"reject"))
    engine.accept_protocol_frame(response(0x0109, SUCCESS))

    with pytest.raises(ControlCommandRejected):
        await first
    await second
    assert writes == [(0x0109, b"first"), (0x0109, b"second")]


async def test_shutdown_sends_best_effort_all_off_and_clears_state() -> None:
    harness = Harness(status_value=status(program="manual"))
    await harness.engine.async_manual_control_raw(
        right_speed=1, left_speed=1, front_speed=0, timeout=30
    )

    await harness.engine.async_shutdown()

    assert harness.writes[-2:] == [(0x0109, bytes(4)), (0x010A, b"")]
    assert not harness.engine.manual_snapshot.active
    assert harness.engine.last_system_status is None


async def _noop() -> None:
    """Provide a successful no-op status callback for test harnesses."""


@pytest.mark.parametrize(
    ("initial", "direction", "expected"),
    [
        ("forward", "steer_left", (-100, 100, -10)),
        ("forward", "steer_right", (100, -100, -10)),
        ("forward", "backward", (100, 100, -10)),
        ("backward", "forward", (-100, -100, -10)),
    ],
)
async def test_drive_reversal_stops_for_250_ms(initial, direction, expected) -> None:
    harness = Harness(status_value=status(program="manual"))
    writes = []
    original_send = harness.engine._send_frame

    async def timed_send(frame):
        writes.append(asyncio.get_running_loop().time())
        await original_send(frame)

    harness.engine._send_frame = timed_send
    try:
        await harness.engine.async_manual_control(
            channel="front", direction="forward", latch=True
        )
        await harness.engine.async_manual_control(
            channel="drive", direction=initial, timeout=5
        )
        start = len(harness.writes)
        await harness.engine.async_manual_control(
            channel="drive", direction=direction, timeout=5
        )
        assert harness.writes[start:] == [
            (0x0109, build_manual_body(0, 0, -10)),
            (0x0109, build_manual_body(*expected)),
        ]
        assert writes[-1] - writes[-2] >= 0.25
    finally:
        await harness.engine.async_shutdown()


@pytest.mark.parametrize("replacement", ["stop", "release", "forward", "steer_right"])
async def test_new_request_during_reversal_supersedes_old_direction(
    replacement,
) -> None:
    harness = Harness(status_value=status(program="manual"))
    stopped = asyncio.Event()
    original_send = harness.engine._send_frame

    async def observe_send(frame):
        await original_send(frame)
        if harness.writes[-1] == (0x0109, bytes(4)):
            stopped.set()

    harness.engine._send_frame = observe_send
    try:
        await harness.engine.async_manual_control(
            channel="drive", direction="forward", timeout=5
        )
        start = len(harness.writes)
        turning = asyncio.create_task(
            harness.engine.async_manual_control(
                channel="drive", direction="steer_left", timeout=5
            )
        )
        await asyncio.wait_for(stopped.wait(), 1)
        options = {} if replacement in {"stop", "release"} else {"timeout": 5}
        await harness.engine.async_manual_control(
            channel="drive", direction=replacement, **options
        )
        await turning
        assert (0x0109, build_manual_body(-100, 100, 0)) not in harness.writes[start:]
        expected = {
            "stop": (0, 0, 0),
            "release": (0, 0, 0),
            "forward": (-100, -100, 0),
            "steer_right": (100, -100, 0),
        }[replacement]
        assert harness.writes[-1] == (0x0109, build_manual_body(*expected))
    finally:
        await harness.engine.async_shutdown()


async def test_curved_steering_does_not_stop_drive() -> None:
    harness = Harness(status_value=status(program="manual"))
    try:
        await harness.engine.async_manual_control(
            channel="drive", direction="forward", latch=True
        )
        start = len(harness.writes)
        await harness.engine.async_manual_control(
            channel="drive", direction="steer_left", timeout=5
        )
        await harness.engine.async_manual_control(channel="drive", direction="release")
        assert harness.writes[start:] == [
            (0x0109, build_manual_body(-100, -20, 0)),
            (0x0109, build_manual_body(-100, -100, 0)),
        ]
    finally:
        await harness.engine.async_shutdown()


async def test_transport_loss_during_reversal_does_not_resume_motion() -> None:
    harness = Harness(status_value=status(program="manual"))
    stopped = asyncio.Event()
    original_send = harness.engine._send_frame

    async def observe_send(frame):
        await original_send(frame)
        if harness.writes[-1] == (0x0109, bytes(4)):
            stopped.set()

    harness.engine._send_frame = observe_send
    try:
        await harness.engine.async_manual_control(
            channel="drive", direction="forward", timeout=5
        )
        start = len(harness.writes)
        turning = asyncio.create_task(
            harness.engine.async_manual_control(
                channel="drive", direction="steer_left", timeout=5
            )
        )
        await asyncio.wait_for(stopped.wait(), 1)
        harness.engine.notify_transport_lost()
        await turning
        assert harness.writes[start:] == [(0x0109, bytes(4))]
        assert not harness.engine.manual.snapshot.active
    finally:
        await harness.engine.async_shutdown()


async def test_raw_drive_reversal_also_stops() -> None:
    harness = Harness(status_value=status(program="manual"))
    try:
        await harness.engine.async_manual_control_raw(
            right_speed=-80, left_speed=-80, front_speed=10, timeout=5
        )
        start = len(harness.writes)
        await harness.engine.async_manual_control_raw(
            right_speed=-80, left_speed=80, front_speed=10, timeout=5
        )
        assert harness.writes[start:] == [
            (0x0109, build_manual_body(0, 0, 10)),
            (0x0109, build_manual_body(-80, 80, 10)),
        ]
    finally:
        await harness.engine.async_shutdown()
