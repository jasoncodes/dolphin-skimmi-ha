import asyncio
import logging
from datetime import UTC, datetime

import pytest

from custom_components.dolphin_skimmi.protocol import (
    build_frame,
    crc_trailer,
    encode_debug_record,
)
from custom_components.dolphin_skimmi.telemetry import (
    DeviceInfoTelemetry,
    SensorKey,
    SystemStatus,
    TelemetryEngine,
    parse_battery_message,
    parse_battery_telemetry,
)


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


def response_frame(opcode: str, body: bytes) -> bytes:
    """Build a valid response frame for an engine test."""
    request = build_frame(opcode, body)
    without_crc = request[:-4][:4] + bytes((0x6E, 0x64)) + request[:-4][6:]
    return without_crc + crc_trailer(without_crc)


def battery_record(
    soc: int,
    pv: int = 11634,
    charge_current: int = 5,
    firmware_timestamp_ms: int = 1,
) -> bytes:
    return encode_debug_record(
        f"[I] {firmware_timestamp_ms}: [Manager] Bat: v 11464, curr 681, "
        f"temp 263, soc {soc}, "
        f"pv {pv}, chgCur {charge_current}\r\n".encode()
    )


def status_response(
    *, main_state: int = 7, charge_flags: int = 1, soc: int = 70
) -> bytes:
    """Build a valid status response frame."""
    return response_frame(
        "0701",
        bytes(
            [
                0x50,
                main_state,
                0,
                charge_flags,
                0,
                soc,
                0,
                45,
                0,
                0,
                0,
                0,
                0,
                0,
                0x11,
                0,
            ]
        ),
    )


def system_status(
    state: int, duration: int = 45, program: str = "eco"
) -> SystemStatus:
    """Build a decoded status for cycle-estimate tests."""
    operation_type = {
        "eco": 0x11,
        "edge_free": 0x00,
        "edge": 0x21,
        "leaves": 0x20,
    }[program]
    return SystemStatus(
        main_state=state,
        charge_flags=1,
        cycle_duration_minutes=duration,
        cycle_type=0,
        operation_type=operation_type,
        error_code=0,
        reported_soc=70,
    )


def test_cycle_completion_tracks_qualified_edges_and_invalidates_unknown_paths() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        current = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            wall_clock=lambda: current,
        )

        engine._accept_system_status(system_status(7))
        current = datetime(2026, 9, 1, 8, 1, tzinfo=UTC)
        engine._accept_system_status(system_status(0))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 46, tzinfo=UTC
        )
        current = datetime(2026, 9, 1, 8, 2, tzinfo=UTC)
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 47, tzinfo=UTC
        )
        # Repeated active reports do not move an overdue prediction.
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 47, tzinfo=UTC
        )
        current = datetime(2026, 9, 1, 8, 48, tzinfo=UTC)
        engine._accept_system_status(system_status(4))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 47, tzinfo=UTC
        )
        current = datetime(2026, 9, 1, 8, 49, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == current

        current = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
        engine._accept_system_status(system_status(0))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 9, 45, tzinfo=UTC
        )
        current = datetime(2026, 9, 1, 9, 1, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None

        current = datetime(2026, 9, 1, 9, 2, tzinfo=UTC)
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 9, 47, tzinfo=UTC
        )
        await engine.session_stopped()

    asyncio.run(run())


def test_manual_status_does_not_seed_or_complete_cycle_estimate() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        current = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            wall_clock=lambda: current,
        )

        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        current = datetime(2026, 9, 1, 8, 0, 30, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        completed = engine.values[SensorKey.CYCLE_COMPLETION_TIME]
        manual = SystemStatus(
            main_state=2,
            charge_flags=1,
            cycle_duration_minutes=45,
            cycle_type=8,
            operation_type=0,
            error_code=0,
            reported_soc=70,
        )
        current = datetime(2026, 9, 1, 8, 1, tzinfo=UTC)
        engine._accept_system_status(manual)
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == completed
        current = datetime(2026, 9, 1, 8, 2, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == completed
        current = datetime(2026, 9, 1, 8, 3, tzinfo=UTC)
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 48, tzinfo=UTC
        )

    asyncio.run(run())


@pytest.mark.parametrize("program", ["edge_free", "edge", "leaves"])
def test_non_eco_modes_do_not_seed_or_retain_cycle_estimate(program: str) -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        current = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            wall_clock=lambda: current,
        )

        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is not None

        # Switching modes while active must clear Eco's old estimate.
        engine._accept_system_status(system_status(2, program=program))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None

        # A non-Eco start edge and the short-connection midpoint path must not
        # create a new estimate from the reported duration.
        engine._accept_system_status(system_status(7, program=program))
        engine._accept_system_status(system_status(2, program=program))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None
        engine.seed_estimated_cycle_completion(
            system_status(2, program=program), current
        )
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None
        await engine.session_stopped()

    asyncio.run(run())


def test_control_modes_publish_operating_mode_without_overwriting_program() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        updates = []
        current = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            wall_clock=lambda: current,
            on_sensor_update=updates.append,
        )

        engine._accept_system_status(system_status(7))
        assert engine.values[SensorKey.CLEANING_PROGRAM] == "eco"
        assert engine.values[SensorKey.OPERATING_MODE] == "idle"

        manual = SystemStatus(2, 1, 45, 8, 0x11, 0, 70)
        updates.clear()
        engine._accept_system_status(manual)
        assert engine.values[SensorKey.CLEANING_PROGRAM] == "eco"
        assert engine.values[SensorKey.OPERATING_MODE] == "manual"
        assert SensorKey.CLEANING_PROGRAM not in {update.key for update in updates}
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None

        pickup = SystemStatus(2, 1, 45, 5, 0x11, 0, 70)
        updates.clear()
        engine._accept_system_status(pickup)
        assert engine.values[SensorKey.CLEANING_PROGRAM] == "eco"
        assert engine.values[SensorKey.OPERATING_MODE] == "pickup"
        assert SensorKey.CLEANING_PROGRAM not in {update.key for update in updates}
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None

        engine.seed_estimated_cycle_completion(pickup, current)
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None
        await engine.session_stopped()

    asyncio.run(run())


def test_cycle_completion_requires_observed_start_and_supports_direct_finish() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        now = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(send_frame=send, reset_connection=reset, wall_clock=lambda: now)
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None

        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 45, tzinfo=UTC
        )
        engine._accept_system_status(system_status(7))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == now
        await engine.session_stopped()

    asyncio.run(run())


def test_cycle_completion_duration_change_preserves_existing_estimate() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        now = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(send_frame=send, reset_connection=reset, wall_clock=lambda: now)
        engine._accept_system_status(system_status(7, 45))
        engine._accept_system_status(system_status(2, 45))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 45, tzinfo=UTC
        )
        engine._accept_system_status(system_status(2, 90))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 45, tzinfo=UTC
        )
        engine._accept_system_status(system_status(7, 90))
        engine._accept_system_status(system_status(0, 90))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 9, 30, tzinfo=UTC
        )
        await engine.session_stopped()

    asyncio.run(run())


def test_cycle_completion_survives_reconnect_when_counter_matches() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        now = datetime(2026, 9, 1, 8, 10, tzinfo=UTC)
        engine = TelemetryEngine(send_frame=send, reset_connection=reset, wall_clock=lambda: now)
        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 101, 4))
        await engine.session_stopped()
        await engine.session_started()

        now = datetime(2026, 9, 1, 8, 14, tzinfo=UTC)
        engine._accept_system_status(system_status(2))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 101, 4))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 55, tzinfo=UTC
        )
        await engine.session_stopped()

    asyncio.run(run())


def test_reconnect_idle_retains_passed_eta_but_clears_future_eta() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        now = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(send_frame=send, reset_connection=reset, wall_clock=lambda: now)
        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 101, 4))
        await engine.session_stopped()
        await engine.session_started()
        now = datetime(2026, 9, 1, 8, 50, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 101, 4))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == datetime(
            2026, 9, 1, 8, 45, tzinfo=UTC
        )

        now = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 102, 4))
        await engine.session_stopped()
        await engine.session_started()
        now = datetime(2026, 9, 1, 9, 1, tzinfo=UTC)
        engine._accept_system_status(system_status(7))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 102, 4))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None
        await engine.session_stopped()

    asyncio.run(run())


def test_stale_invalidation_hides_but_retains_cycle_context() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        now = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            wall_clock=lambda: now,
        )
        engine._accept_system_status(system_status(7))
        engine._accept_system_status(system_status(2))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 101, 4))
        completion = engine.values[SensorKey.CYCLE_COMPLETION_TIME]

        engine.invalidate_robot_state()
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == completion
        assert not engine.availability[SensorKey.CYCLE_COMPLETION_TIME]

        await engine.session_stopped()
        await engine.session_started()
        now = datetime(2026, 9, 1, 8, 4, tzinfo=UTC)
        engine._accept_system_status(system_status(2))
        engine._accept_device_info(DeviceInfoTelemetry(1, 0, 101, 4))
        assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == completion
        assert engine.availability[SensorKey.CYCLE_COMPLETION_TIME]
        await engine.session_stopped()

    asyncio.run(run())


def test_battery_message_requires_exact_complete_six_field_message() -> None:
    parsed = parse_battery_message(
        "Bat: v 11464, curr -681, temp 263, soc 82, pv 11634, chgCur -5"
    )
    assert parsed is not None
    assert parsed.voltage_v == 11.464
    assert parsed.consumption_current_a == -0.681
    assert parsed.temperature_c == 26.3
    assert parsed.soc_percent == 82
    assert parsed.pv_voltage_v == 11.634
    assert parsed.charge_current_a == -0.005

    assert parse_battery_message("prefix " + "Bat: v 1, curr 2, temp 3, soc 4, pv 5, chgCur 6") is None
    assert parse_battery_message("Bat: v 1, curr 2, temp 3, soc 4, pv 5") is None
    assert parse_battery_message("Bat: v 1, curr 2, temp 3, soc 4, pv 5, chgCur 6 suffix") is None


def test_legacy_battery_parser_can_find_line_inside_diagnostic_text() -> None:
    parsed = parse_battery_telemetry(
        "[I] 1: [Manager] Bat: v 1000, curr 20, temp 250, soc 50, pv 3000, chgCur 40\r\n"
    )
    assert parsed is not None
    assert parsed.soc_percent == 50


def test_engine_correlates_battery_logs_and_status() -> None:
    async def run() -> None:
        clock = FakeClock()
        sent: list[bytes] = []
        updates = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            on_sensor_update=updates.append,
            monotonic=clock,
        )
        await engine.session_started()
        engine.handle_debug_notification(
            None, battery_record(82, firmware_timestamp_ms=41_251)
        )
        await asyncio.sleep(0)
        assert [frame[8:10].hex() for frame in sent[-3:]] == [
            "0d00", "0701", "1300"
        ]
        assert engine.values[SensorKey.DEVICE_UPTIME] == 41.251

        status_body = bytes(
            [0x50, 2, 1, 5, 0, 0x46, 0, 0x14, 0, 0, 0, 0, 0, 0, 0x11, 0]
        )
        engine.handle_protocol_notification(None, response_frame("0701", status_body))
        assert engine.values[SensorKey.OPERATING_STATE] == "active"
        assert engine.values[SensorKey.CHARGE_SOURCE] == "solar"
        assert engine.values[SensorKey.BATTERY_SOC] == 82
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_preserves_android_charge_flag_semantics() -> None:
    async def run() -> None:
        sent: list[bytes] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=FakeClock(),
        )
        await engine.session_started()
        engine.handle_debug_notification(
            None,
            battery_record(11, pv=148, charge_current=1286),
        )
        await asyncio.sleep(0)
        status_body = bytes(
            [0x50, 7, 0, 5, 0, 0x0B, 0, 0x2D, 0, 0, 0, 0, 0, 0, 0x11, 0]
        )
        engine.handle_protocol_notification(
            None,
            response_frame("0701", status_body),
        )
        # Android decodes bit 0x04 as solarCharging and does not consult the
        # analog PV/current fields, even when those fields look like mains
        # charging. Preserve that raw firmware classification here.
        assert engine.values[SensorKey.CHARGE_SOURCE] == "solar"
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_uses_charge_flags_when_pv_is_high_during_ac_charge() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        # A mains charger can coexist with a high PV reading.  The Android
        # status flags, not the analog values, identify the source.
        engine.handle_debug_notification(
            None,
            battery_record(75, pv=18000, charge_current=1200),
        )
        await asyncio.sleep(0)
        status_body = bytes(
            [0x50, 7, 0, 3, 0, 0x4B, 0, 0x2D, 0, 0, 0, 0, 0, 0, 0x11, 0]
        )
        engine.handle_protocol_notification(
            None,
            response_frame("0701", status_body),
        )
        assert engine.values[SensorKey.CHARGE_SOURCE] == "ac_adapter"
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_requests_snapshot_on_session_start() -> None:
    async def run() -> None:
        sent: list[bytes] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300"
        ]
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_refreshes_full_snapshot_each_minute_while_session_continues() -> None:
    async def run() -> None:
        sent: list[bytes] = []
        clock = FakeClock()

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=clock,
        )
        await engine.session_started()
        complete_snapshot(engine)
        sent.clear()
        engine._last_battery_log_at = clock.value
        clock.value = 60
        await engine.process_deadlines()
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300"
        ]
        await engine.session_stopped()

    asyncio.run(run())


def test_device_info_snapshot_publishes_fractional_hours_and_measurement_values() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        engine.handle_protocol_notification(
            None,
            response_frame(
                "1300",
                bytes.fromhex(
                    "5008534b494d4d493031000000000000000000000000"
                    "1500140001004a0100a4002a0065000b0000"
                ),
            ),
        )
        assert engine.values[SensorKey.PCB_OPERATING_HOURS] == 164.7
        assert engine.values[SensorKey.CLEANING_CYCLE_COUNTER] == 101
        assert engine.values[SensorKey.CHARGING_COUNTER] == 11
        assert all(
            engine.availability[key]
            for key in (
                SensorKey.PCB_OPERATING_HOURS,
                SensorKey.CLEANING_CYCLE_COUNTER,
                SensorKey.CHARGING_COUNTER,
            )
        )
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_reconnects_once_per_missing_log_outage_then_falls_back() -> None:
    async def run() -> None:
        clock = FakeClock()
        sent: list[bytes] = []
        reset_reasons: list[str] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=clock,
        )
        await engine.session_started()
        complete_snapshot(engine)
        clock.value = 60
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == ["log_timeout"]

        await engine.session_stopped()
        await engine.session_started()
        complete_snapshot(engine)
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300",
            "0d00", "0701", "1300",
            "0d00", "0701", "1300",
        ]

        clock.value = 120
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == ["log_timeout"]
        assert [frame[8:10].hex() for frame in sent[-3:]] == [
            "0d00", "0701", "1300"
        ]

        engine.handle_debug_notification(None, battery_record(81, 11000))
        await asyncio.sleep(0)
        engine.handle_protocol_notification(
            None,
            response_frame("0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")),
        )
        assert engine.values[SensorKey.BATTERY_SOC] == 81
        assert engine.values[SensorKey.PV_VOLTAGE] == 11.0

        clock.value = 180
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == ["log_timeout", "log_timeout"]
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_resets_when_snapshot_responses_remain_stale() -> None:
    async def run() -> None:
        clock = FakeClock()
        reset_reasons: list[str] = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=clock,
        )
        await engine.session_started()
        clock.value = 60
        await engine.process_deadlines()
        await asyncio.sleep(0)

        await engine.session_stopped()
        await engine.session_started()
        clock.value = 120
        await engine.process_deadlines()
        clock.value = 180
        await engine.process_deadlines()
        await asyncio.sleep(0)

        assert reset_reasons == ["log_timeout", "poll_timeout"]
        await engine.session_stopped()

    asyncio.run(run())


def test_engine_emits_raw_and_decoded_debug_diagnostics(caplog) -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        engine = TelemetryEngine(send_frame=send, reset_connection=reset, title="SKIMMI01")
        await engine.session_started()
        payload = encode_debug_record(b"[W] 42: [Other] warning\r\n")
        engine.handle_debug_notification(None, payload)
        await asyncio.sleep(0)
        await engine.session_stopped()

    caplog.set_level(logging.DEBUG, logger="dolphin_skimmi")
    asyncio.run(run())
    messages = [record.getMessage() for record in caplog.records]
    assert any("SKIMMI01: debug notify raw=" in message for message in messages)
    assert any("SKIMMI01: debug payload raw=" in message for message in messages)
    assert any("SKIMMI01: firmware W timestamp=42 facility=Other" in message for message in messages)


def test_engine_logs_decoded_polled_status(caplog) -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            return

        engine = TelemetryEngine(send_frame=send, reset_connection=reset, title="SKIMMI01")
        await engine.session_started()
        engine.handle_debug_notification(None, battery_record(82))
        await asyncio.sleep(0)
        status_body = bytes(
            [0x50, 2, 1, 3, 0, 0x52, 0, 0x2D, 0, 0, 0, 0, 0, 0, 0x11, 0]
        )
        engine.handle_protocol_notification(None, response_frame("0701", status_body))
        await engine.session_stopped()

    caplog.set_level(logging.DEBUG, logger="dolphin_skimmi")
    asyncio.run(run())
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "SKIMMI01: decoded 0x0107 status=SystemStatus(" in message
        and "operating_state=active" in message
        and "charge_source=ac_adapter" in message
        for message in messages
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"[W] 1: [Manager] Bat: v 1, curr 2, temp 3, soc 4, pv 5, chgCur 6\r\n",
        b"[I] 1: [manager] Bat: v 1, curr 2, temp 3, soc 4, pv 5, chgCur 6\r\n",
        b"[I] 1: [Manager] Other Bat: v 1, curr 2, temp 3, soc 4, pv 5, chgCur 6\r\n",
        b"[I] 1: [Manager] Bat: v 1, curr 2, temp 3, soc 4, pv 5\r\n",
        b"not structured\r\n",
    ],
)
def test_engine_strictly_rejects_non_battery_debug_records(payload: bytes) -> None:
    async def run() -> None:
        sent: list[bytes] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        engine.handle_debug_notification(None, encode_debug_record(payload))
        await asyncio.sleep(0)
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300"
        ]
        assert not any(value for key, value in engine.availability.items() if key != SensorKey.MOTOR_FAULT_RATE)
        await engine.session_stopped()

    asyncio.run(run())


def test_every_battery_record_publishes_values_uptime_and_requests_status() -> None:
    async def run() -> None:
        sent: list[bytes] = []
        updates = []
        received_at = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            on_sensor_update=updates.append,
            wall_clock=lambda: received_at,
        )
        await engine.session_started()
        updates.clear()

        engine.handle_debug_notification(None, battery_record(82, 11634, 5))
        engine.handle_debug_notification(None, battery_record(81, 12000, 10))
        await asyncio.sleep(0)

        assert [update.key for update in updates] == [
            SensorKey.BATTERY_VOLTAGE,
            SensorKey.CONSUMPTION_CURRENT,
            SensorKey.BATTERY_TEMPERATURE,
            SensorKey.BATTERY_SOC,
            SensorKey.PV_VOLTAGE,
            SensorKey.CHARGE_CURRENT,
            SensorKey.DEVICE_UPTIME,
            SensorKey.LAST_FULL_UPDATE,
        ] * 2
        assert all(update.source == "log" for update in updates)
        assert all(update.received_at == received_at for update in updates)
        assert engine.values[SensorKey.BATTERY_SOC] == 81
        assert engine.values[SensorKey.PV_VOLTAGE] == 12.0
        assert engine.values[SensorKey.LAST_FULL_UPDATE] == received_at
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300",
        ]
        await engine.session_stopped()

    asyncio.run(run())


def test_battery_log_refreshes_polling_only_sensor_families() -> None:
    async def run() -> None:
        sent: list[bytes] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()

        # Complete the startup snapshot so the log-triggered snapshot can be
        # distinguished from the initial polling requests.
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        engine.handle_protocol_notification(
            None,
            response_frame(
                "1300",
                bytes.fromhex(
                    "5008534b494d4d493031000000000000000000000000"
                    "1500140001004a0100a4002a0065000b0000"
                ),
            ),
        )
        sent.clear()

        engine.handle_debug_notification(None, battery_record(82))
        await asyncio.sleep(0)

        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300"
        ]

        engine.handle_protocol_notification(
            None,
            response_frame(
                "1300",
                bytes.fromhex(
                    "5008534b494d4d493031000000000000000000000000"
                    "1500140001004a0100a4002a0065000b0000"
                ),
            ),
        )
        assert engine.values[SensorKey.PCB_OPERATING_HOURS] == 164.7
        await engine.session_stopped()

    asyncio.run(run())


def test_log_only_session_publishes_debug_telemetry_without_sending_frames() -> None:
    async def run() -> None:
        sent: list[bytes] = []
        battery_logs = 0

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        def battery_log() -> None:
            nonlocal battery_logs
            battery_logs += 1

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            on_battery_log=battery_log,
        )
        await engine.session_started(log_only=True)
        engine.handle_debug_notification(None, battery_record(82, 11634, 5))
        await asyncio.sleep(0)

        assert sent == []
        assert battery_logs == 1
        assert engine.values[SensorKey.BATTERY_SOC] == 82
        assert engine._scheduler_task is not None

        await engine.session_stopped(preserve_log_values=True)
        assert engine.values[SensorKey.BATTERY_SOC] == 82
        assert engine.availability[SensorKey.BATTERY_SOC]
        await engine.session_started(log_only=True)
        engine.handle_debug_notification(None, battery_record(82, 11634, 5))
        await asyncio.sleep(0)

        await engine.session_stopped(preserve_uptime=True)
        assert engine.values[SensorKey.DEVICE_UPTIME] == 0.001
        assert engine.availability[SensorKey.DEVICE_UPTIME]
        assert engine.values[SensorKey.PV_VOLTAGE] is None
        assert not engine.availability[SensorKey.PV_VOLTAGE]

    asyncio.run(run())


def test_protocol_stream_publishes_battery_and_status_responses_independently() -> None:
    async def run() -> None:
        updates = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            on_sensor_update=updates.append,
        )
        await engine.session_started()
        updates.clear()  # Ignore the session-start motor fault count.
        battery = response_frame(
            "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
        )
        status = status_response(main_state=2, charge_flags=3, soc=12)

        engine.handle_protocol_notification(None, battery[:8])
        assert not updates
        engine.handle_protocol_notification(None, battery[8:] + status)

        assert [update.key for update in updates[:4]] == [
            SensorKey.BATTERY_VOLTAGE,
            SensorKey.CONSUMPTION_CURRENT,
            SensorKey.BATTERY_TEMPERATURE,
            SensorKey.BATTERY_SOC,
        ]
        assert [update.key for update in updates[4:]] == [
            SensorKey.LAST_QUICK_UPDATE,
            SensorKey.OPERATING_STATE,
            SensorKey.OPERATING_MODE,
            SensorKey.CHARGE_SOURCE,
            SensorKey.CYCLE_DURATION,
            SensorKey.CLEANING_PROGRAM,
            SensorKey.ERROR_CODE,
            SensorKey.CYCLE_COMPLETION_TIME,
        ]
        assert engine.values[SensorKey.BATTERY_SOC] == 99
        assert engine.values[SensorKey.OPERATING_STATE] == "active"
        await engine.session_stopped()

    asyncio.run(run())


def test_status_reported_soc_never_updates_battery_soc() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        engine.handle_protocol_notification(None, status_response(soc=12))
        assert engine.values[SensorKey.BATTERY_SOC] is None
        assert not engine.availability[SensorKey.BATTERY_SOC]
        await engine.session_stopped()

    asyncio.run(run())


def test_unsolicited_status_publishes_but_battery_and_invalid_frames_do_not() -> None:
    async def run() -> None:
        updates = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            on_sensor_update=updates.append,
        )
        await engine.session_started()
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        battery = response_frame(
            "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
        )
        engine.handle_protocol_notification(None, battery)
        updates.clear()

        engine.handle_protocol_notification(None, status_response(main_state=0))
        assert [update.key for update in updates] == [
            SensorKey.LAST_QUICK_UPDATE,
            SensorKey.OPERATING_STATE,
            SensorKey.OPERATING_MODE,
            SensorKey.CHARGE_SOURCE,
            SensorKey.CYCLE_DURATION,
            SensorKey.CLEANING_PROGRAM,
            SensorKey.ERROR_CODE,
            SensorKey.CYCLE_COMPLETION_TIME,
        ]
        assert engine.values[SensorKey.OPERATING_STATE] == "initializing"

        updates.clear()
        engine.handle_protocol_notification(None, battery)
        corrupt = bytearray(status_response(main_state=2))
        corrupt[-1] ^= 1
        engine.handle_protocol_notification(None, bytes(corrupt))
        assert updates == []
        await engine.session_stopped()

    asyncio.run(run())


def test_fallback_repeats_each_minute_and_debug_cancels_the_deadline() -> None:
    async def run() -> None:
        clock = FakeClock()
        sent: list[bytes] = []
        reset_reasons: list[str] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=clock,
        )
        await engine.session_started()
        complete_snapshot(engine)
        clock.value = 60
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == ["log_timeout"]

        await engine.session_stopped()
        await engine.session_started()
        complete_snapshot(engine)
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        engine.handle_protocol_notification(None, response_frame("1300", bytes([0x50]) + bytes(39)))
        sent.clear()
        clock.value = 120
        await engine.process_deadlines()
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300"
        ]
        assert engine.availability[SensorKey.PV_VOLTAGE]
        assert engine.values[SensorKey.PV_VOLTAGE] is None
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        engine.handle_protocol_notification(None, response_frame("1300", bytes([0x50]) + bytes(39)))

        sent.clear()
        clock.value = 180
        await engine.process_deadlines()
        assert [frame[8:10].hex() for frame in sent] == [
            "0d00", "0701", "1300"
        ]
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        engine.handle_protocol_notification(None, response_frame("1300", bytes([0x50]) + bytes(39)))
        engine.handle_protocol_notification(
            None,
            response_frame(
                "1300",
                bytes.fromhex(
                    "5008534b494d4d493031000000000000000000000000"
                    "1500140001004a0100a4002a0065000b0000"
                ),
            ),
        )
        engine.handle_debug_notification(None, battery_record(80))
        await asyncio.sleep(0)
        sent.clear()
        clock.value = 239
        await engine.process_deadlines()
        assert sent == []
        clock.value = 240
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == ["log_timeout", "log_timeout"]
        await engine.session_stopped()

    asyncio.run(run())


def test_late_polled_battery_acknowledges_request_without_overwriting_debug() -> None:
    async def run() -> None:
        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        engine.handle_debug_notification(None, battery_record(81, 11000))
        await asyncio.sleep(0)
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        assert engine.values[SensorKey.BATTERY_SOC] == 81
        assert engine.values[SensorKey.PV_VOLTAGE] == 11.0
        assert engine._pending["0d00"] == []
        await engine.session_stopped()

    asyncio.run(run())


def test_stale_poll_marks_each_affected_family_unavailable_and_resets_once() -> None:
    async def run() -> None:
        clock = FakeClock()
        reset_reasons: list[str] = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=clock,
        )
        engine._log_recovery_attempted = True
        await engine.session_started()
        clock.value = 120
        await engine.process_deadlines()
        await asyncio.sleep(0)

        assert reset_reasons == ["poll_timeout"]
        for key in (
            SensorKey.BATTERY_VOLTAGE,
            SensorKey.CONSUMPTION_CURRENT,
            SensorKey.BATTERY_TEMPERATURE,
            SensorKey.BATTERY_SOC,
            SensorKey.OPERATING_STATE,
            SensorKey.OPERATING_MODE,
            SensorKey.CHARGE_SOURCE,
            SensorKey.CYCLE_DURATION,
            SensorKey.CLEANING_PROGRAM,
            SensorKey.ERROR_CODE,
        ):
            assert not engine.availability[key]
        assert engine.availability[SensorKey.PV_VOLTAGE]
        assert engine.availability[SensorKey.CHARGE_CURRENT]

        clock.value = 240
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == ["poll_timeout"]
        await engine.session_stopped()

    asyncio.run(run())


def test_successful_responses_clear_pending_stale_conditions() -> None:
    async def run() -> None:
        clock = FakeClock()
        reset_reasons: list[str] = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            monotonic=clock,
        )
        await engine.session_started()
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        engine.handle_protocol_notification(
            None,
            response_frame(
                "1300",
                bytes.fromhex(
                    "5008534b494d4d493031000000000000000000000000"
                    "1500140001004a0100a4002a0065000b0000"
                ),
            ),
        )
        clock.value = 120
        engine._last_battery_log_at = clock.value
        await engine.process_deadlines()
        await asyncio.sleep(0)
        assert reset_reasons == []
        await engine.session_stopped()

    asyncio.run(run())


def test_session_stop_cancels_scheduler_and_publishes_every_sensor_unavailable() -> None:
    async def run() -> None:
        updates = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send,
            reset_connection=reset,
            on_sensor_update=updates.append,
        )
        await engine.session_started()
        engine.handle_debug_notification(None, battery_record(82))
        await asyncio.sleep(0)
        updates.clear()
        await engine.session_stopped()

        assert engine._scheduler_task is None
        assert len(updates) == 21
        assert all(not update.available for update in updates)
        assert all(value is None for value in engine.values.values())
        assert not any(engine.availability.values())

    asyncio.run(run())


def test_failed_write_is_removed_from_pending_and_resets_transport() -> None:
    async def run() -> None:
        reset_reasons: list[str] = []

        async def send(_frame: bytes) -> None:
            raise RuntimeError("write failed")

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        await asyncio.sleep(0)

        assert engine._pending == {
            "0d00": [], "0701": [], "1300": []
        }
        assert reset_reasons == ["poll_timeout"]
        await engine.session_stopped()

    asyncio.run(run())


def test_stopping_session_cancels_pending_reset_callback() -> None:
    async def run() -> None:
        reset_reasons: list[str] = []

        async def send(_frame: bytes) -> None:
            return

        async def reset(reason: str) -> None:
            reset_reasons.append(reason)

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        engine._schedule_reset("poll_timeout")
        await engine.session_stopped()
        await engine.session_started()
        await asyncio.sleep(0)

        assert reset_reasons == []
        await engine.session_stopped()

    asyncio.run(run())


def test_public_request_tracks_status_response() -> None:
    async def run() -> None:
        sent: list[bytes] = []

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset)
        await engine.session_started()
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        sent.clear()

        await engine.request("0701")
        engine.handle_protocol_notification(None, status_response(main_state=7))
        await asyncio.sleep(0)

        assert [frame[8:10].hex() for frame in sent] == ["0701", "0d00"]
        assert engine.values[SensorKey.OPERATING_STATE] == "idle"
        await engine.session_stopped()

    asyncio.run(run())


def test_status_updates_record_last_quick_update_and_battery_snapshot() -> None:
    async def run() -> None:
        sent: list[bytes] = []
        now = datetime(2026, 9, 4, 12, 0, tzinfo=UTC)

        async def send(frame: bytes) -> None:
            sent.append(frame)

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(
            send_frame=send, reset_connection=reset, wall_clock=lambda: now
        )
        await engine.session_started()
        engine.handle_protocol_notification(
            None,
            response_frame(
                "0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000")
            ),
        )
        engine.handle_protocol_notification(None, status_response())
        sent.clear()
        now = datetime(2026, 9, 4, 12, 1, tzinfo=UTC)
        await engine.request("0701")
        engine.handle_protocol_notification(None, status_response(main_state=2))
        await asyncio.sleep(0)
        assert engine.values[SensorKey.LAST_QUICK_UPDATE] == now
        assert [frame[8:10].hex() for frame in sent] == ["0701", "0d00"]
        await engine.session_stopped()

    asyncio.run(run())


def complete_snapshot(engine: TelemetryEngine) -> None:
    """Acknowledge the complete snapshot before testing the next cadence."""
    engine.handle_protocol_notification(None, response_frame("0d00", bytes.fromhex("5000af2d2400f10063000000")))
    engine.handle_protocol_notification(None, status_response())
    engine.handle_protocol_notification(None, response_frame("1300", bytes([0x50]) + bytes(39)))


def test_battery_log_publishes_without_followup_reads_when_teardown_starts() -> None:
    async def run() -> None:
        sent = []
        settling = False

        async def send(frame):
            sent.append(frame)

        async def reset(_reason):
            raise AssertionError("unexpected reset")

        def on_log():
            nonlocal settling
            settling = True

        engine = TelemetryEngine(
            send_frame=send, reset_connection=reset,
            on_battery_log=on_log,
            should_refresh_after_battery_log=lambda: not settling,
        )
        await engine.session_started()
        complete_snapshot(engine)
        sent.clear()
        engine.handle_debug_notification(None, battery_record(81, 11000))
        await asyncio.sleep(0)
        assert sent == []
        assert engine.values[SensorKey.BATTERY_SOC] == 81
        assert engine.values[SensorKey.PV_VOLTAGE] == 11.0
        assert engine.values[SensorKey.LAST_FULL_UPDATE] is not None
        assert all(not requests for requests in engine._pending.values())
        await engine.session_stopped()

    asyncio.run(run())


@pytest.mark.parametrize("log_only", [False, True])
def test_motor_fault_count_initializes_expires_and_resets(log_only: bool) -> None:
    async def run() -> None:
        clock = FakeClock()

        async def send(_frame: bytes) -> None:
            return

        async def reset(_reason: str) -> None:
            raise AssertionError("unexpected reset")

        engine = TelemetryEngine(send_frame=send, reset_connection=reset, monotonic=clock)
        await engine.session_started(log_only=log_only)
        assert engine.values[SensorKey.MOTOR_FAULT_RATE] == 0
        assert engine.availability[SensorKey.MOTOR_FAULT_RATE]
        for message in [
            "[Scan] Motors Fault - detectionBitMap = 100000000",
            "[Motion] Motors Rescue Motion Completed 0 Step",
        ]:
            engine.handle_debug_notification(None, encode_debug_record(f"[W] 1: {message}\r\n".encode()))
        assert engine.values[SensorKey.MOTOR_FAULT_RATE] == 0
        fault = "[Detection] Motor fault motor index 0 with fault 7"
        engine.handle_debug_notification(None, encode_debug_record(f"[W] 2: {fault}\r\n".encode()))
        clock.value = 2
        engine.handle_debug_notification(None, encode_debug_record(f"[W] 2002: {fault}\r\n".encode()))
        assert engine.values[SensorKey.MOTOR_FAULT_RATE] == 2
        clock.value = 10
        await engine.process_deadlines()
        assert engine.values[SensorKey.MOTOR_FAULT_RATE] == 1
        clock.value = 12
        await engine.process_deadlines()
        assert engine.values[SensorKey.MOTOR_FAULT_RATE] == 0
        await engine.session_stopped()
        assert not engine.availability[SensorKey.MOTOR_FAULT_RATE]
        await engine.session_started(log_only=log_only)
        assert engine.values[SensorKey.MOTOR_FAULT_RATE] == 0
        await engine.session_stopped()

    asyncio.run(run())
