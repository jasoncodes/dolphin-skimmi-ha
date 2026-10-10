import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak import BleakError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.dolphin_skimmi.connection_manager import ConnectionReason
from custom_components.dolphin_skimmi.const import (
    ADAPTIVE_PROBE_TIMEOUT_SECONDS,
    CONNECTION_MODE_ADAPTIVE,
    CONNECTION_MODE_ON_DEMAND,
    CONNECTION_MODE_POLLING,
    CONNECTION_MODE_STAY_CONNECTED,
    LOG_NOTIFY_CHAR,
    PROTOCOL_NOTIFY_CHAR,
)
from custom_components.dolphin_skimmi.coordinator import (
    DolphinSkimmiCoordinator,
)
from custom_components.dolphin_skimmi.protocol import (
    build_frame,
    crc_trailer,
    encode_debug_record,
)
from custom_components.dolphin_skimmi.telemetry import SensorKey

ADDRESS = "02:11:22:33:44:77"
TITLE = "SKIMMI01"
class FakeClient:
    """Minimal connected client used by the coordinator presentation tests."""

    def __init__(self) -> None:
        self.is_connected = True
        self.writes: list[bytes] = []
        self.notify_callbacks: dict[str, object] = {}
        self.disconnect_calls = 0

    async def start_notify(self, uuid: str, callback: object) -> None:
        self.notify_callbacks[uuid] = callback

    async def write_gatt_char(
        self, _uuid: str, frame: bytes, *, response: bool
    ) -> None:
        assert response is False
        self.writes.append(frame)

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.is_connected = False


def response_frame(opcode: str, body: bytes) -> bytes:
    """Build a valid response-direction protocol frame."""
    request = build_frame(opcode, body)
    without_crc = request[:-4][:4] + bytes((0x6E, 0x64)) + request[:-4][6:]
    return without_crc + crc_trailer(without_crc)


async def complete_auxiliary_snapshot(coordinator) -> None:
    """Reply to info/config requests before testing ordinary poll completion."""
    for _ in range(4):
        await asyncio.sleep(0)
    coordinator._handle_protocol_notification(
        None,
        response_frame(
            "1300",
            bytes.fromhex(
                "5008534b494d4d493031000000000000000000000000"
                "1500140001004a0100a4002a0065000b0000"
            ),
        ),
    )
    for group, parameter in ((0x15, 0x01), (0x15, 0x02), (0x13, 0x02)):
        coordinator._handle_protocol_notification(
            None,
            response_frame("0202", bytes((0x50, group, parameter, 2, 0xB0, 4, 0, 0))),
        )
    await asyncio.sleep(0)


async def complete_followup_snapshot(coordinator) -> None:
    """Reply to snapshots queued by debug telemetry while preserving sample values."""
    for _ in range(16):
        await asyncio.sleep(0)
        if coordinator.telemetry._pending["0d00"]:
            values = coordinator.telemetry.values
            voltage = round((values.get("battery_voltage") or 12.083) * 1000)
            current = round((values.get("consumption_current") or 0) * 1000)
            temperature = round((values.get("battery_temperature") or 26.3) * 10)
            soc = int(values.get("battery_soc") or 99)
            body = (
                b"\x50\x00" + voltage.to_bytes(2, "little")
                + current.to_bytes(2, "little", signed=True)
                + temperature.to_bytes(2, "little") + bytes((soc, 0, 0, 0))
            )
            coordinator._handle_protocol_notification(None, response_frame("0d00", body))
        if coordinator.telemetry._pending["0701"]:
            status = coordinator.last_system_status
            coordinator._handle_protocol_notification(
                None,
                status_response(
                    main_state=status.main_state if status else 7,
                    charge_flags=status.charge_flags if status else 0,
                ),
            )
        if coordinator.telemetry._pending["1300"]:
            coordinator._handle_protocol_notification(
                None,
                response_frame("1300", bytes.fromhex(
                    "5008534b494d4d493031000000000000000000000000"
                    "1500140001004a0100a4002a0065000b0000"
                )),
            )
        for group, parameter in ((0x15, 0x01), (0x15, 0x02), (0x13, 0x02)):
            coordinator._handle_protocol_notification(
                None,
                response_frame("0202", bytes((0x50, group, parameter, 2, 0xB0, 4, 0, 0))),
            )


def make_coordinator(
    hass: HomeAssistant,
    *,
    mode: str,
    poll_interval: int = 1,
    full_update_interval: int = 30,
) -> DolphinSkimmiCoordinator:
    """Construct a coordinator without requiring a host Bluetooth manager."""
    with patch(
        "homeassistant.components.bluetooth.update_coordinator.async_address_present",
        return_value=False,
    ):
        return DolphinSkimmiCoordinator(
            hass,
            address=ADDRESS,
            title=TITLE,
            mode=mode,
            poll_interval_minutes=poll_interval,
            full_update_interval_minutes=full_update_interval,
        )


def battery_response() -> bytes:
    """Build one representative fast battery response."""
    return response_frame("0d00", bytes.fromhex("5000af2d 2400 f100 63 00 0000"))


def status_response(
    *,
    main_state: int = 7,
    charge_flags: int = 0,
    cycle_type: int = 0,
    error_code: int = 0,
) -> bytes:
    """Build one representative system-status response."""
    return response_frame(
        "0701",
        bytes(
            [
                0x50,
                main_state,
                1,
                charge_flags,
                0,
                82,
                0,
                45,
                0,
                0,
                0,
                0,
                error_code,
                cycle_type,
                0x11,
                0,
            ]
        ),
    )


@pytest.mark.parametrize(
    "mode",
    [
        CONNECTION_MODE_ON_DEMAND,
        CONNECTION_MODE_POLLING,
        CONNECTION_MODE_ADAPTIVE,
        CONNECTION_MODE_STAY_CONNECTED,
    ],
)
async def test_connection_modes_subscribe_and_request_fast_snapshot(
    hass: HomeAssistant,
    mode: str,
) -> None:
    coordinator = make_coordinator(hass, mode=mode)
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    expected = {PROTOCOL_NOTIFY_CHAR, LOG_NOTIFY_CHAR}
    assert set(client.notify_callbacks) == expected
    assert [frame[8:10].hex() for frame in client.writes[:3]] == [
        "0d00",
        "0701",
        "1300",
    ]
    assert {parse_write(frame)[1] for frame in client.writes[3:]} == {
        "15010400",
        "15020400",
        "13020400",
    }
    assert coordinator.controls_available
    await coordinator.async_shutdown()


async def test_disconnected_connection_setup_is_shared(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    client = FakeClient()
    service_info = SimpleNamespace(device=object(), time=hass.loop.time())
    establish = AsyncMock(return_value=client)

    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.establish_connection",
            new=establish,
        ),
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
    ):
        await asyncio.gather(
            *(coordinator._async_ensure_connected(service_info) for _ in range(4))
        )

    assert establish.await_count == 1
    assert [frame[8:10].hex() for frame in client.writes[:3]] == [
        "0d00",
        "0701",
        "1300",
    ]
    assert {parse_write(frame)[1] for frame in client.writes[3:]} == {
        "15010400",
        "15020400",
        "13020400",
    }
    assert ADAPTIVE_PROBE_TIMEOUT_SECONDS == 10.0
    await coordinator.async_shutdown()


async def test_pending_control_lease_blocks_snapshot_teardown(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    client = FakeClient()
    coordinator._client = client
    lease = coordinator._connection_manager.acquire(ConnectionReason.CONTROL_PENDING)

    await coordinator._async_disconnect_snapshot(reason="timeout")

    assert client.disconnect_calls == 0
    lease.release()
    await coordinator.async_shutdown()


async def test_disconnect_callback_during_connection_attempt_is_safe(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ON_DEMAND)
    client = FakeClient()

    async def establish_with_early_disconnect(
        *args: object, **kwargs: object
    ) -> FakeClient:
        callback = kwargs["disconnected_callback"]
        assert callable(callback)
        callback(client)
        return client

    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=establish_with_early_disconnect,
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    assert coordinator.connected
    await coordinator.async_shutdown()


async def test_failed_periodic_full_update_returns_to_polling(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._next_full_update_at = hass.loop.time() - 1
    assert coordinator.connection_reason != "full_update"

    async def fail_connection(_info):
        coordinator._full_update_pending = True
        raise BleakError("connect failed")

    with (
        patch.object(coordinator, "_async_ensure_connected", side_effect=fail_connection),
        pytest.raises(BleakError, match="connect failed"),
    ):
        await coordinator._async_poll_device(SimpleNamespace())

    assert not coordinator._full_update_pending
    assert coordinator._full_update_sample_is_due()
    assert coordinator.connection_reason == "none"
    assert coordinator._poll_interval_cancel is not None
    await coordinator.async_shutdown()


async def test_failed_connection_attempt_disconnects_created_client(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ON_DEMAND)
    created_clients: list[FakeClient] = []

    async def establish_and_fail(
        client_class: type[FakeClient],
        *_args: object,
        **kwargs: object,
    ) -> FakeClient:
        client = client_class()
        created_clients.append(client)
        raise BleakError("connect failed")

    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.establish_connection",
            new=establish_and_fail,
        ),
        patch(
            "custom_components.dolphin_skimmi.coordinator.BleakClient",
            new=FakeClient,
        ),
        pytest.raises(BleakError, match="connect failed"),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    assert len(created_clients) == 1
    assert created_clients[0].disconnect_calls == 1
    assert not coordinator.connected
    await coordinator.async_shutdown()


async def test_shutdown_cancels_and_cleans_up_inflight_connection(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ON_DEMAND)
    started = asyncio.Event()
    created_clients: list[FakeClient] = []

    async def establish_until_cancelled(
        client_class: type[FakeClient],
        *_args: object,
        **_kwargs: object,
    ) -> FakeClient:
        client = client_class()
        created_clients.append(client)
        started.set()
        await asyncio.Future()
        return client

    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.establish_connection",
            new=establish_until_cancelled,
        ),
        patch(
            "custom_components.dolphin_skimmi.coordinator.BleakClient",
            new=FakeClient,
        ),
    ):
        connect_task = asyncio.create_task(
            coordinator._async_ensure_connected(SimpleNamespace(device=object()))
        )
        await started.wait()
        await coordinator.async_shutdown()
        await asyncio.gather(connect_task, return_exceptions=True)

    assert len(created_clients) == 1
    assert created_clients[0].disconnect_calls == 1


async def test_snapshot_probe_retries_with_stale_service_info(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    service_info = SimpleNamespace(
        device=object(),
        time=hass.loop.time() - 31,
        rssi=-70,
    )
    coordinator._last_service_info = service_info

    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
        patch.object(coordinator._debounced_poll, "async_schedule_call") as schedule,
    ):
        await coordinator._async_begin_probe()

    assert coordinator._probe_ready
    schedule.assert_called_once_with()
    await coordinator.async_shutdown()


async def test_connection_reason_reports_prioritized_pending_assertions(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ON_DEMAND, full_update_interval=0
    )
    assert coordinator.connection_reason == "none"

    coordinator._quick_update_pending = True
    assert coordinator.connection_reason == "quick_update"
    coordinator._full_update_pending = True
    assert coordinator.connection_reason == "full_update"
    coordinator._stay_connected_override_pending = True
    assert coordinator.connection_reason == "temporary"
    coordinator._control_hold = True
    assert coordinator.connection_reason == "manual"
    coordinator._pickup_pending = True
    assert coordinator.connection_reason == "manual"
    await coordinator.async_shutdown()

    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ADAPTIVE, full_update_interval=0
    )
    coordinator._client = FakeClient()
    coordinator._snapshot_status_received = True
    coordinator._poll_pending = False
    coordinator.last_system_status = SimpleNamespace(
        operating_state="active",
        operating_mode="cleaning",
        charge_source="not_charging",
        cleaning_program="eco",
    )
    assert coordinator.connection_reason == "cleaning"

    coordinator.last_system_status = SimpleNamespace(
        operating_state="idle",
        operating_mode="idle",
        charge_source="ac_adapter",
        cleaning_program="eco",
    )
    assert coordinator.connection_reason == "charging_full_update"
    coordinator._adaptive_charge_log_received = True
    coordinator.telemetry._values[SensorKey.BATTERY_SOC] = 100
    assert coordinator.connection_reason == "charged"
    coordinator.telemetry._values[SensorKey.BATTERY_SOC] = 99
    coordinator.telemetry._values[SensorKey.CHARGE_CURRENT] = 0.2
    assert coordinator.connection_reason == "charging"

    coordinator.last_system_status = SimpleNamespace(
        operating_state="unknown_9",
        operating_mode=None,
        charge_source="not_charging",
        cleaning_program="eco",
        error_code=0xCC,
    )
    assert coordinator.connection_reason == "none"
    await coordinator.async_shutdown()

    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_POLLING, full_update_interval=0
    )
    assert coordinator.connection_reason == "poll"
    await coordinator.async_shutdown()

    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_STAY_CONNECTED)
    assert coordinator.connection_reason == "stay_connected"
    await coordinator.async_shutdown()


@pytest.mark.parametrize("fail", [False, True])
async def test_start_program_reports_cleaning_during_preparation_and_command(
    hass: HomeAssistant, fail: bool,
) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ON_DEMAND, full_update_interval=0
    )
    coordinator._client = FakeClient()
    observed = []

    async def initial_status():
        observed.append(coordinator.connection_reason)

    async def send_start(*_args):
        observed.append(coordinator.connection_reason)
        assert not coordinator._connection_manager.manual_held
        if fail:
            raise RuntimeError("start failed")

    with (
        patch.object(coordinator, "_async_wait_for_system_status", initial_status),
        patch.object(coordinator.control, "_send_control_command", send_start),
        patch.object(coordinator.control, "_request_fresh_status", AsyncMock()),
    ):
        if fail:
            with pytest.raises(HomeAssistantError, match="start failed"):
                await coordinator.async_start_program("eco")
        else:
            await coordinator.async_start_program("eco")

    assert observed == ["cleaning", "cleaning"]
    assert ConnectionReason.CLEANING not in coordinator._connection_manager.reasons
    assert coordinator.connection_reason == "none"
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("mode", "main_state", "error_code", "remains_connected"),
    [
        (CONNECTION_MODE_POLLING, 7, 0, False),
        (CONNECTION_MODE_POLLING, 2, 0, False),
        (CONNECTION_MODE_ADAPTIVE, 7, 0, False),
        (CONNECTION_MODE_ADAPTIVE, 2, 0, True),
        (CONNECTION_MODE_ADAPTIVE, 9, 0, False),
        (CONNECTION_MODE_ADAPTIVE, 7, 0xCC, False),
    ],
)
async def test_short_connection_modes_apply_activity_policy(
    hass: HomeAssistant,
    mode: str,
    main_state: int,
    error_code: int,
    remains_connected: bool,
) -> None:
    coordinator = make_coordinator(hass, mode=mode, full_update_interval=0)
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    await complete_auxiliary_snapshot(coordinator)
    coordinator._handle_protocol_notification(None, battery_response())
    assert not coordinator.telemetry_available("consumption_current")
    coordinator._handle_protocol_notification(
        None, status_response(main_state=main_state, error_code=error_code)
    )
    await hass.async_block_till_done()

    assert coordinator.connected is remains_connected
    if remains_connected:
        assert LOG_NOTIFY_CHAR in client.notify_callbacks
        assert coordinator.telemetry_available("consumption_current")
        assert coordinator.telemetry_value("consumption_current") is not None
    else:
        assert client.disconnect_calls == 1
        assert coordinator.telemetry_available("battery_soc")
        assert coordinator.telemetry_available("operating_state")
        assert coordinator.telemetry_available("consumption_current")
        assert coordinator.telemetry_value("consumption_current") is None
        assert coordinator._poll_interval_cancel is not None
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("mode", "scheduler_name"),
    [
        (CONNECTION_MODE_POLLING, "_schedule_poll_interval"),
        (CONNECTION_MODE_STAY_CONNECTED, "_schedule_reconnect_retry"),
    ],
)
async def test_stale_telemetry_reset_retries_after_disconnect_timeout(
    hass: HomeAssistant,
    mode: str,
    scheduler_name: str,
) -> None:
    coordinator = make_coordinator(hass, mode=mode)
    client = Mock()
    client.disconnect = AsyncMock(side_effect=TimeoutError)
    coordinator._client = client

    with (
        patch.object(coordinator, "async_update_listeners") as update_listeners,
        patch.object(coordinator, scheduler_name) as schedule_retry,
    ):
        await coordinator._async_reset_from_telemetry("log_timeout")

    client.disconnect.assert_awaited_once()
    assert update_listeners.call_count >= 1
    schedule_retry.assert_called_once_with()
    assert coordinator._client is None

    await coordinator.async_shutdown()


async def test_periodic_poll_reconnect_keeps_last_vacuum_activity_visible(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    previous_status = SimpleNamespace(
        operating_state="idle",
        operating_mode="idle",
        cleaning_program="eco",
    )
    coordinator.last_system_status = previous_status
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    assert coordinator.last_system_status is previous_status
    await coordinator.async_shutdown()


async def test_status_refresh_rearms_derived_stale_deadline(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        mode=CONNECTION_MODE_POLLING,
        poll_interval=2,
    )
    first_cancel = Mock()
    second_cancel = Mock()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.async_call_later",
        side_effect=[first_cancel, second_cancel],
    ) as call_later:
        coordinator._record_scheduled_state_freshness()
        coordinator._record_scheduled_state_freshness()

    assert [call.args[1] for call in call_later.call_args_list] == [270.0, 270.0]
    first_cancel.assert_called_once_with()
    await coordinator.async_shutdown()


async def test_adaptive_charging_uses_current_to_hold_and_release(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    await complete_auxiliary_snapshot(coordinator)
    coordinator._handle_protocol_notification(None, battery_response())
    coordinator._handle_protocol_notification(None, status_response(charge_flags=0x04))
    await complete_followup_snapshot(coordinator)
    await hass.async_block_till_done()
    assert coordinator.connected
    assert LOG_NOTIFY_CHAR in client.notify_callbacks

    for current_ma in (500, 50, 50):
        coordinator.telemetry.handle_debug_notification(
            None,
            encode_debug_record(
                b"[I] 41251: [Manager] Bat: v 12083, curr -43, temp 263, "
                + f"soc 99, pv 13000, chgCur {current_ma}\r\n".encode()
            ),
        )
        await complete_followup_snapshot(coordinator)
        await hass.async_block_till_done()
        if current_ma != 50 or coordinator._adaptive_low_charge_samples < 2:
            assert coordinator.connected
        if current_ma == 500:
            assert coordinator.telemetry_available("consumption_current")
            assert coordinator.telemetry_available("charge_current")
            assert coordinator.connection_reason == "charging"

    assert not coordinator.connected
    assert client.disconnect_calls == 1
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("release_charge_flags", "release_soc"),
    [(0, 100), (0x03, 99)],
)
async def test_adaptive_holds_full_battery_while_charge_mode_is_set(
    hass: HomeAssistant,
    release_charge_flags: int,
    release_soc: int,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    await complete_auxiliary_snapshot(coordinator)
    coordinator._handle_protocol_notification(None, battery_response())
    coordinator._handle_protocol_notification(None, status_response(charge_flags=0x03))
    coordinator.telemetry.handle_debug_notification(
        None,
        encode_debug_record(
            b"[I] 41251: [Manager] Bat: v 12083, curr -43, temp 263, "
            b"soc 100, pv 13000, chgCur 50\r\n"
        ),
    )
    await complete_followup_snapshot(coordinator)
    await hass.async_block_till_done()

    assert coordinator.connected
    assert coordinator._adaptive_holding
    assert coordinator.temporary_disconnect_available

    coordinator._handle_protocol_notification(
        None, status_response(charge_flags=release_charge_flags)
    )
    for index in range(2):
        coordinator.telemetry.handle_debug_notification(
            None,
            encode_debug_record(
                b"[I] 41251: [Manager] Bat: v 12083, curr -43, temp 263, "
                + f"soc {release_soc}, pv 13000, chgCur 50\r\n".encode()
            ),
        )
        await complete_followup_snapshot(coordinator)
        await hass.async_block_till_done()
        assert coordinator.connected is (index == 0)

    assert client.disconnect_calls == 1
    await coordinator.async_shutdown()


async def test_due_full_update_waits_for_battery_telemetry_then_disconnects(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        mode=CONNECTION_MODE_POLLING,
        full_update_interval=30,
    )
    started_at = hass.loop.time()
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    assert LOG_NOTIFY_CHAR in client.notify_callbacks
    assert coordinator._probe_timeout_seconds == 30.0
    next_full_update_at = coordinator._next_full_update_at
    assert next_full_update_at is not None
    assert next_full_update_at >= started_at + 30 * 60
    await complete_auxiliary_snapshot(coordinator)
    coordinator._handle_protocol_notification(None, battery_response())
    coordinator._handle_protocol_notification(None, status_response(main_state=7))
    await complete_followup_snapshot(coordinator)
    await hass.async_block_till_done()
    assert coordinator.connected

    coordinator.telemetry.handle_debug_notification(
        None,
        encode_debug_record(
            b"[I] 41251: [Manager] Bat: v 12083, curr -43, temp 263, "
            b"soc 99, pv 13000, chgCur 50\r\n"
        ),
    )
    assert coordinator.telemetry_available("consumption_current")
    assert coordinator.telemetry.values["consumption_current"] == -0.043
    assert coordinator.telemetry_available("charge_current")
    assert coordinator.telemetry.values["charge_current"] == 0.05
    assert coordinator.telemetry_value("consumption_current") is None
    assert coordinator.telemetry_value("charge_current") is None
    await complete_followup_snapshot(coordinator)
    await hass.async_block_till_done()

    assert not coordinator.connected
    assert coordinator._next_full_update_at > next_full_update_at
    assert coordinator.telemetry_available("last_full_update")
    assert coordinator.telemetry_available("consumption_current")
    assert coordinator.telemetry_available("pv_voltage")
    assert coordinator.telemetry.values["pv_voltage"] == 13.0
    assert coordinator.telemetry_available("charge_current")
    assert coordinator.telemetry_available("device_uptime")
    await coordinator.async_shutdown()


async def test_completed_disconnect_task_does_not_block_later_disconnect(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)

    coordinator._schedule_snapshot_disconnect("empty disconnect")
    await hass.async_block_till_done()

    assert coordinator._snapshot_disconnect_task is None

    client = FakeClient()
    coordinator._client = client
    coordinator._schedule_snapshot_disconnect("later disconnect")
    await hass.async_block_till_done()

    assert client.disconnect_calls == 1
    assert coordinator._snapshot_disconnect_task is None
    await coordinator.async_shutdown()


async def test_failed_full_update_invalidates_retained_values(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        mode=CONNECTION_MODE_POLLING,
        full_update_interval=30,
    )
    coordinator._client = FakeClient()
    coordinator._snapshot_waiting_for_full_update = True
    received_at = coordinator.telemetry._wall_clock()
    coordinator.telemetry._publish(
        "device_uptime",
        41.251,
        available=True,
        source="log",
        received_at=received_at,
    )
    coordinator.telemetry._publish(
        "pv_voltage",
        13.0,
        available=True,
        source="log",
        received_at=received_at,
    )
    coordinator.telemetry._publish(
        "battery_soc",
        80,
        available=True,
        source="poll",
        received_at=received_at,
    )
    coordinator._record_scheduled_state_freshness()

    await coordinator._async_disconnect_snapshot(reason="timeout")

    assert not coordinator.telemetry_available("device_uptime")
    assert not coordinator.telemetry_available("pv_voltage")
    assert coordinator.telemetry_available("battery_soc")
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("mode", "full_update_interval"),
    [
        (CONNECTION_MODE_POLLING, 0),
        (CONNECTION_MODE_ON_DEMAND, 30),
    ],
)
async def test_without_scheduled_full_update_does_not_preserve_uptime(
    hass: HomeAssistant,
    mode: str,
    full_update_interval: int,
) -> None:
    coordinator = make_coordinator(
        hass,
        mode=mode,
        full_update_interval=full_update_interval,
    )
    coordinator._client = FakeClient()
    await coordinator.telemetry.session_started()
    coordinator.telemetry._publish(
        "device_uptime",
        41.251,
        available=True,
        source="log",
        received_at=coordinator.telemetry._wall_clock(),
    )

    await complete_followup_snapshot(coordinator)
    await coordinator._async_disconnect_snapshot(reason="test")

    assert not coordinator.connected
    assert not coordinator.telemetry.availability["device_uptime"]
    assert not coordinator.telemetry_available("device_uptime")
    await coordinator.async_shutdown()


async def test_failed_startup_full_update_retries_on_full_update_interval(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        mode=CONNECTION_MODE_ADAPTIVE,
        poll_interval=1,
        full_update_interval=30,
    )
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    next_full_update_at = coordinator._next_full_update_at
    assert next_full_update_at is not None
    coordinator._cancel_probe_timeout()
    await coordinator._async_probe_timed_out(coordinator.telemetry._wall_clock())

    assert not coordinator.connected
    assert coordinator._next_full_update_at == next_full_update_at
    assert not coordinator._full_update_sample_is_due()
    assert coordinator._poll_interval_cancel is not None
    await coordinator.async_shutdown()


async def test_manual_status_holds_connection_in_polling_mode(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))

    coordinator._handle_protocol_notification(None, battery_response())
    coordinator._handle_protocol_notification(
        None, status_response(main_state=2, cycle_type=8)
    )
    await hass.async_block_till_done()

    assert coordinator.connected
    assert LOG_NOTIFY_CHAR in client.notify_callbacks
    await coordinator.async_shutdown()


async def test_stay_connected_override_clears_on_natural_disconnect(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    client = FakeClient()
    coordinator._client = client

    timer_cancel = Mock()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.async_call_later",
        return_value=timer_cancel,
    ):
        coordinator._activate_stay_connected_override()

    coordinator._async_connection_lost()
    await hass.async_block_till_done()

    assert not coordinator.stay_connected_override_active
    assert coordinator._stay_connected_override_until is None
    timer_cancel.assert_called_once_with()
    await coordinator.async_shutdown()


async def test_temporary_disconnect_clears_stay_connected_override(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    client = FakeClient()
    coordinator._client = client

    timer_cancel = Mock()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.async_call_later",
        return_value=timer_cancel,
    ):
        coordinator._activate_stay_connected_override()
    assert coordinator.temporary_disconnect_available

    await coordinator.async_disconnect_temporarily()

    assert not coordinator.stay_connected_override_active
    assert coordinator._stay_connected_override_until is None
    timer_cancel.assert_called_once_with()
    assert client.disconnect_calls == 1
    assert coordinator._temporary_disconnect_until is not None
    await coordinator.async_shutdown()


async def test_full_update_button_requests_telemetry_on_connected_session(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_STAY_CONNECTED)
    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))
    coordinator.telemetry.request = AsyncMock()

    await coordinator.async_full_update()

    assert LOG_NOTIFY_CHAR in client.notify_callbacks
    assert coordinator._snapshot_waiting_for_full_update
    coordinator.telemetry.request.assert_awaited_once_with("0701")
    await coordinator.async_shutdown()


async def test_poll_interval_is_always_at_least_one_minute(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE, poll_interval=1)
    coordinator._schedule_poll_interval()
    assert coordinator._poll_interval_cancel is not None
    assert not coordinator._probe_ready

    service_info = SimpleNamespace(device=object(), time=hass.loop.time(), rssi=None)
    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
        patch.object(coordinator._debounced_poll, "async_schedule_call") as schedule,
    ):
        await coordinator.async_quick_update()
    assert coordinator._probe_ready
    schedule.assert_called_once_with()
    await coordinator.async_shutdown()


async def test_lost_manual_session_reconnects_even_in_on_demand_mode(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ON_DEMAND, poll_interval=0
    )
    coordinator._client = FakeClient()
    coordinator._manual_status_observed = True
    timer_cancel = Mock()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.async_call_later",
        return_value=timer_cancel,
    ) as schedule:
        coordinator._async_connection_lost()

    schedule.assert_called_once_with(hass, 30.0, coordinator._async_begin_probe)
    assert coordinator._reconnect_manual_cleanup
    await hass.async_block_till_done()
    await coordinator.async_shutdown()
    timer_cancel.assert_called_once_with()


async def test_polling_version_survives_snapshot_disconnect(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    coordinator._client = FakeClient()
    await coordinator.telemetry.session_started()
    coordinator.telemetry._publish(
        SensorKey.SOFTWARE_VERSION,
        "21.20",
        available=True,
        source="poll",
        received_at=coordinator.telemetry._wall_clock(),
    )
    coordinator._record_scheduled_state_freshness()

    await coordinator._async_disconnect_snapshot(reason="test")

    assert coordinator.telemetry.values[SensorKey.SOFTWARE_VERSION] == "21.20"
    assert coordinator.telemetry_available(SensorKey.SOFTWARE_VERSION)
    await coordinator.async_shutdown()


async def wait_for_writes(client: FakeClient, count: int) -> None:
    """Yield until an asynchronous entity action has written enough frames."""
    for _ in range(100):
        if len(client.writes) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"expected {count} writes, got {len(client.writes)}")


def parse_write(frame: bytes) -> tuple[str, str]:
    """Return opcode and body hex from one request frame."""
    opcode = frame[8:10].hex()
    body_length = int.from_bytes(frame[10:12], "little")
    return opcode, frame[12 : 12 + body_length].hex()


async def test_snapshot_settle_waits_for_reads_and_protocol_quiet(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._client = FakeClient()
    started = hass.loop.time()
    coordinator._snapshot_connected_at = started
    coordinator._last_protocol_activity_at = started

    async def finish_reads() -> None:
        await asyncio.sleep(0.03)
        coordinator._last_protocol_activity_at = hass.loop.time()

    reads = asyncio.create_task(finish_reads())
    coordinator._configuration_refresh_tasks.add(reads)
    with (
        patch("custom_components.dolphin_skimmi.coordinator.SNAPSHOT_MIN_DWELL_SECONDS", 0.02),
        patch("custom_components.dolphin_skimmi.coordinator.SNAPSHOT_PROTOCOL_QUIET_SECONDS", 0.03),
    ):
        assert await coordinator._async_wait_for_snapshot_settle()
    assert reads.done()
    assert hass.loop.time() - started >= 0.06
    coordinator._configuration_refresh_tasks.clear()
    await coordinator.async_shutdown()


async def test_snapshot_settle_aborts_when_control_acquires_connection(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._client = FakeClient()
    coordinator._snapshot_connected_at = hass.loop.time()
    task = asyncio.create_task(coordinator._async_wait_for_snapshot_settle())
    await asyncio.sleep(0)
    lease = coordinator._connection_manager.acquire(ConnectionReason.CONTROL_PENDING)
    assert not await task
    assert coordinator.connected
    lease.release()
    await coordinator.async_shutdown()


async def test_snapshot_settle_is_bounded_with_unfinished_reads(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._client = FakeClient()
    coordinator._snapshot_connected_at = hass.loop.time() - 10
    reads = asyncio.create_task(asyncio.Event().wait())
    coordinator._configuration_refresh_tasks.add(reads)
    started = hass.loop.time()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.SNAPSHOT_SETTLE_TIMEOUT_SECONDS",
        0.03,
    ):
        assert await coordinator._async_wait_for_snapshot_settle()
    assert hass.loop.time() - started >= 0.03
    assert not reads.done()
    reads.cancel()
    await asyncio.gather(reads, return_exceptions=True)
    coordinator._configuration_refresh_tasks.clear()
    await coordinator.async_shutdown()


async def test_snapshot_settle_aborts_when_transport_is_replaced(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._client = FakeClient()
    coordinator._snapshot_connected_at = hass.loop.time()
    task = asyncio.create_task(coordinator._async_wait_for_snapshot_settle())
    await asyncio.sleep(0)
    coordinator._client = FakeClient()
    assert not await task
    await coordinator.async_shutdown()


async def test_snapshot_teardown_preserves_in_flight_configuration_read(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._client = FakeClient()
    coordinator._snapshot_connected_at = hass.loop.time()
    read_completed = False

    async def finish_read() -> None:
        nonlocal read_completed
        await asyncio.sleep(0.03)
        assert coordinator.connected
        read_completed = True

    read = asyncio.create_task(finish_read())
    coordinator._configuration_refresh_tasks.add(read)
    with patch(
        "custom_components.dolphin_skimmi.coordinator.SNAPSHOT_MIN_DWELL_SECONDS",
        0.02,
    ):
        await coordinator._async_disconnect_snapshot(reason="idle snapshot complete")
    assert read_completed
    assert not coordinator.connected
    await coordinator.async_shutdown()


async def test_foreground_operations_release_their_private_handles_out_of_order(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    coordinator._client = FakeClient()
    coordinator._system_status_updated.set()
    first = await coordinator._async_prepare_control_connection()
    second = await coordinator._async_prepare_control_connection(ConnectionReason.CONFIG)
    coordinator._release_control_hold(first)
    assert first._released
    assert not second._released
    assert coordinator._control_hold
    assert coordinator._connection_manager.reasons == (ConnectionReason.CONFIG,)
    coordinator._release_control_hold(second)
    assert coordinator._connection_manager.can_disconnect()
    assert not coordinator._control_hold
    await coordinator.async_shutdown()


async def test_new_control_waits_for_graceful_close_and_uses_new_transport(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    old_client = FakeClient()
    coordinator._client = old_client
    closing = asyncio.Event()
    finish_close = asyncio.Event()
    stop_session = coordinator.telemetry.session_stopped
    new_client = FakeClient()

    async def delayed_stop(**kwargs):
        closing.set()
        await finish_close.wait()
        await stop_session(**kwargs)

    async def reconnect(_service_info):
        assert old_client.disconnect_calls == 1
        coordinator._client = new_client
        coordinator._system_status_updated.set()

    with (
        patch.object(coordinator.telemetry, "session_stopped", side_effect=delayed_stop),
        patch.object(coordinator, "_async_poll_device", side_effect=reconnect),
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=SimpleNamespace(device=object(), time=hass.loop.time()),
        ),
    ):
        teardown = asyncio.create_task(
            coordinator._async_disconnect_settled_snapshot(reason="test")
        )
        await closing.wait()
        operation = asyncio.create_task(coordinator._async_prepare_control_connection())
        await asyncio.sleep(0)
        assert not operation.done()
        assert not coordinator._connection_manager.held
        finish_close.set()
        await teardown
        lease = await operation
        assert coordinator._client is new_client
        assert not lease._released
        coordinator._release_control_hold(lease)
    await coordinator.async_shutdown()


async def test_scheduled_configuration_refresh_owns_connection_before_task_runs(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING, full_update_interval=0)
    coordinator._client = FakeClient()
    await coordinator._configuration_lock.acquire()
    coordinator._schedule_configuration_refresh()
    assert coordinator._connection_manager.reasons == (ConnectionReason.SNAPSHOT,)
    assert coordinator.connection_reason == "poll"
    assert not coordinator._connection_manager.can_disconnect()
    await asyncio.sleep(0)
    await coordinator._async_disconnect_settled_snapshot(reason="test")
    assert coordinator.connected
    tasks = tuple(coordinator._configuration_refresh_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)
    assert coordinator._connection_manager.can_disconnect()
    coordinator._configuration_lock.release()
    await coordinator.async_shutdown()


@pytest.mark.parametrize("operation_name", ["async_quick_update", "async_full_update"])
async def test_refresh_waits_for_closing_transport_before_sending(
    hass: HomeAssistant, operation_name: str,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    old_client = FakeClient()
    coordinator._client = old_client
    assert coordinator._connection_manager.begin_close()
    new_client = FakeClient()

    async def reconnect():
        assert old_client.disconnect_calls == 1
        coordinator._client = new_client
        await coordinator.telemetry.session_started()

    with (
        patch.object(coordinator, "_async_begin_probe", side_effect=reconnect),
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=None,
        ),
    ):
        operation = asyncio.create_task(getattr(coordinator, operation_name)())
        await asyncio.sleep(0)
        assert not operation.done()
        assert old_client.writes == []
        await old_client.disconnect()
        coordinator._client = None
        coordinator._connection_manager.finish_close()
        await operation
        assert new_client.writes
        assert old_client.writes == []
    await coordinator.async_shutdown()


async def test_final_config_lease_release_republishes_connection_reason(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_POLLING, full_update_interval=0
    )
    coordinator._poll_pending = False
    published = []
    with patch.object(
        coordinator, "async_update_listeners",
        side_effect=lambda: published.append(coordinator.connection_reason),
    ):
        first = coordinator._connection_manager.acquire(ConnectionReason.CONFIG)
        second = coordinator._connection_manager.acquire(ConnectionReason.CONFIG)
        coordinator.async_update_listeners()
        assert published[-1] == "config"
        first.release()
        await asyncio.sleep(0)
        assert published[-1] == "config"
        second.release()
        await asyncio.sleep(0)
        assert published[-1] != "config"
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("pending_flag", "expected_reason"),
    [
        ("_quick_update_pending", "quick_update"),
        ("_full_update_pending", "full_update"),
        ("_poll_pending", "poll"),
    ],
)
async def test_poll_reason_takes_priority_over_configuration_reads(
    hass: HomeAssistant, pending_flag: str, expected_reason: str,
) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ON_DEMAND, full_update_interval=0
    )
    with coordinator._connection_manager.acquire(ConnectionReason.CONFIG):
        assert coordinator.connection_reason == "config"
        setattr(coordinator, pending_flag, True)
        assert coordinator.connection_reason == expected_reason
        setattr(coordinator, pending_flag, False)
        assert coordinator.connection_reason == "config"
    await coordinator.async_shutdown()


@pytest.mark.parametrize("reason", [ConnectionReason.SNAPSHOT, ConnectionReason.TELEMETRY])
async def test_background_reads_report_poll_reason(hass: HomeAssistant, reason: ConnectionReason) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING, full_update_interval=0)
    coordinator._poll_pending = False
    with coordinator._connection_manager.acquire(reason):
        assert coordinator.connection_reason == "poll"
        coordinator._quick_update_pending = True
        assert coordinator.connection_reason == "quick_update"
        coordinator._full_update_pending = True
        assert coordinator.connection_reason == "full_update"
    await coordinator.async_shutdown()


async def test_periodic_lease_logging_stops_when_disconnected(hass: HomeAssistant, caplog) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING, full_update_interval=0)
    coordinator._client = FakeClient()
    with coordinator._connection_manager.acquire(ConnectionReason.TELEMETRY):
        with caplog.at_level("DEBUG"):
            coordinator._log_connection_leases()
        assert "connection leases reason=poll" in caplog.text
        assert "reason=telemetry age=" in caplog.text
        timer = coordinator._lease_log_timer
        assert timer is not None
        coordinator._client = None
        coordinator._log_connection_leases()
        assert timer.cancelled()
        assert coordinator._lease_log_timer is None
    await coordinator.async_shutdown()


async def test_battery_log_refresh_is_suppressed_only_during_idle_teardown(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    assert coordinator._should_refresh_after_battery_log()
    task = asyncio.create_task(asyncio.sleep(60))
    coordinator._snapshot_disconnect_task = task
    assert not coordinator._should_refresh_after_battery_log()
    with coordinator._connection_manager.acquire(ConnectionReason.MANUAL):
        assert coordinator._should_refresh_after_battery_log()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert coordinator._should_refresh_after_battery_log()
    await coordinator.async_shutdown()
    assert not coordinator._should_refresh_after_battery_log()


async def test_reconnect_waits_after_disconnect_and_shares_setup(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    old = FakeClient()
    await coordinator._disconnect_client(old)
    disconnected_at = coordinator._last_disconnected_at
    client = FakeClient()
    service_info = SimpleNamespace(device=object(), time=hass.loop.time())
    establish = AsyncMock(return_value=client)
    with (
        patch("custom_components.dolphin_skimmi.coordinator.MIN_DISCONNECTED_SECONDS", 0.04),
        patch("custom_components.dolphin_skimmi.coordinator.establish_connection", new=establish),
    ):
        tasks = [asyncio.create_task(coordinator._async_ensure_connected(service_info)) for _ in range(2)]
        await asyncio.sleep(0.01)
        establish.assert_not_awaited()
        await asyncio.gather(*tasks)
    assert hass.loop.time() - disconnected_at >= 0.04
    establish.assert_awaited_once()
    await coordinator.async_shutdown()


async def test_natural_transport_loss_starts_reconnect_gap(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    coordinator._client = FakeClient()
    started = hass.loop.time()
    coordinator._async_connection_lost()
    assert coordinator._last_disconnected_at >= started
    with patch("custom_components.dolphin_skimmi.coordinator.MIN_DISCONNECTED_SECONDS", 0.03):
        await coordinator._async_wait_for_disconnected_gap()
    assert hass.loop.time() - started >= 0.03
    await coordinator.async_shutdown()


async def test_settle_deadline_does_not_shorten_protocol_quiet(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_POLLING)
    coordinator._client = FakeClient()
    started = hass.loop.time()
    coordinator._last_protocol_activity_at = started
    with (
        patch("custom_components.dolphin_skimmi.coordinator.SNAPSHOT_PROTOCOL_QUIET_SECONDS", 0.04),
        patch("custom_components.dolphin_skimmi.coordinator.SNAPSHOT_SETTLE_TIMEOUT_SECONDS", 0.01),
    ):
        assert await coordinator._async_wait_for_snapshot_settle()
    assert hass.loop.time() - started >= 0.04
    await coordinator.async_shutdown()
