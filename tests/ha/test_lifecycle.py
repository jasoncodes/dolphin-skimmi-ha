import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak import BleakError
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.components.vacuum.const import VacuumEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dolphin_skimmi.connection_manager import ConnectionReason
from custom_components.dolphin_skimmi.const import (
    ADAPTIVE_PROBE_TIMEOUT_SECONDS,
    CONF_ADDRESS,
    CONF_CONNECTION_MODE,
    CONF_FULL_UPDATE_INTERVAL_MINUTES,
    CONF_POLL_INTERVAL_MINUTES,
    CONNECTION_MODE_ADAPTIVE,
    CONNECTION_MODE_ON_DEMAND,
    CONNECTION_MODE_POLLING,
    CONNECTION_MODE_STAY_CONNECTED,
    DOMAIN,
    EVENT_DEBUG_MESSAGE,
    LOG_NOTIFY_CHAR,
    MANUFACTURER_ID,
    NUS_SERVICE_UUID,
    PROTOCOL_NOTIFY_CHAR,
    STAY_CONNECTED_OVERRIDE_SECONDS,
)
from custom_components.dolphin_skimmi.coordinator import (
    ControlAckTimeout,
    ControlCommandRejected,
    DolphinSkimmiCoordinator,
)
from custom_components.dolphin_skimmi.protocol import (
    build_frame,
    build_manual_body,
    crc_trailer,
    encode_debug_record,
)
from custom_components.dolphin_skimmi.telemetry import (
    DeviceInfoTelemetry,
    SensorKey,
    SystemStatus,
)

ADDRESS = "02:11:22:33:44:77"
TITLE = "SKIMMI01"


async def test_firmware_debug_events(hass: HomeAssistant) -> None:
    """Publish complete valid messages, including repeats, without filtering."""
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    vacuum = er.async_get(hass).async_get("vacuum.skimmi01")
    assert vacuum is not None
    assert vacuum.device_id is not None
    events = []
    remove_listener = hass.bus.async_listen(EVENT_DEBUG_MESSAGE, events.append)
    warning = b"[W] 123: [Scan] Left or Right IR Sensor Stuck Below Object Detection\r\n"
    coordinator.telemetry.handle_debug_notification(None, encode_debug_record(warning))
    await coordinator.telemetry.session_started(log_only=True)
    records = [
        warning,
        warning,
        b"[I] 124: [Manager] Bat: v 11464, curr 681, temp 263, soc 82, pv 11634, chgCur 5\r\n",
        b"[W] 125: [Detection] Detections = 1536\r\n",
        b"[E] 126: [Motion] Example error\r\n",
    ]
    for payload in records:
        wire = encode_debug_record(payload)
        coordinator.telemetry.handle_debug_notification(None, wire[:7])
        coordinator.telemetry.handle_debug_notification(None, wire[7:])
    corrupt = bytearray(encode_debug_record(warning))
    corrupt[-1] ^= 1
    coordinator.telemetry.handle_debug_notification(None, corrupt)
    coordinator.telemetry.handle_debug_notification(None, encode_debug_record(b"unstructured\r\n"))
    await coordinator.telemetry.session_stopped()
    coordinator.telemetry.handle_debug_notification(None, encode_debug_record(warning))
    await hass.async_block_till_done()
    remove_listener()

    assert len(events) == len(records)
    assert events[0].data == {
        "device_id": vacuum.device_id,
        "address": ADDRESS,
        "severity": "warning",
        "firmware_timestamp_ms": 123,
        "facility": "Scan",
        "message": "Left or Right IR Sensor Stuck Below Object Detection",
    }
    assert events[1].data == events[0].data
    assert [event.data["severity"] for event in events] == [
        "warning", "warning", "info", "warning", "error"
    ]
    assert [event.data["facility"] for event in events[2:]] == [
        "Manager", "Detection", "Motion"
    ]


SENSOR_ENTITY_IDS = (
    "sensor.skimmi01_connection_reason",
    "sensor.skimmi01_battery_voltage",
    "sensor.skimmi01_consumption_current",
    "sensor.skimmi01_battery_temperature",
    "sensor.skimmi01_battery_soc",
    "sensor.skimmi01_pv_voltage",
    "sensor.skimmi01_charge_current",
    "sensor.skimmi01_charge_current_diagnostic",
    "sensor.skimmi01_device_uptime",
    "sensor.skimmi01_operating_state",
    "sensor.skimmi01_operating_mode",
    "sensor.skimmi01_charge_source",
    "sensor.skimmi01_cycle_duration",
    "sensor.skimmi01_cycle_completion_time",
    "sensor.skimmi01_last_quick_update",
    "sensor.skimmi01_last_full_update",
    "sensor.skimmi01_cleaning_program",
    "sensor.skimmi01_error_code",
    "sensor.skimmi01_advertisement_rssi",
    "sensor.skimmi01_drive_command",
    "sensor.skimmi01_front_paddle_command",
    "sensor.skimmi01_pcb_operating_hours",
    "sensor.skimmi01_cleaning_cycle_counter",
    "sensor.skimmi01_charging_counter",
)
NUMBER_ENTITY_IDS = (
    "number.skimmi01_clean_duration",
    "number.skimmi01_daytime_delay",
    "number.skimmi01_nighttime_delay",
)
START_MODE_BUTTON_ENTITY_IDS = (
    "button.skimmi01_start_eco",
    "button.skimmi01_start_edge_free",
    "button.skimmi01_start_edge_only",
    "button.skimmi01_start_leaves_capture",
)
STOP_BUTTON_ENTITY_ID = "button.skimmi01_stop"
DIAGNOSTIC_BUTTON_ENTITY_IDS = (
    "button.skimmi01_temporary_connect",
    "button.skimmi01_temporary_disconnect",
    "button.skimmi01_update_quick",
    "button.skimmi01_update_full",
)
PICKUP_BUTTON_ENTITY_IDS = (
    "button.skimmi01_pickup_cancel",
    "button.skimmi01_pickup_come_over",
    "button.skimmi01_pickup_spin",
)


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


def make_entry(
    *,
    mode: str = CONNECTION_MODE_STAY_CONNECTED,
    poll_interval: int = 1,
    full_update_interval: int = 30,
) -> MockConfigEntry:
    """Create one stable Skimmi config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=TITLE,
        data={CONF_ADDRESS: ADDRESS},
        unique_id=TITLE,
        options={
            CONF_CONNECTION_MODE: mode,
            CONF_POLL_INTERVAL_MINUTES: poll_interval,
            CONF_FULL_UPDATE_INTERVAL_MINUTES: full_update_interval,
        },
    )


def make_coordinator(
    hass: HomeAssistant,
    *,
    mode: str,
    poll_interval: int = 1,
    full_update_interval: int = 30,
    post_activity_hold_minutes: int = 5,
) -> DolphinSkimmiCoordinator:
    """Construct a coordinator without requiring a host Bluetooth manager."""
    with patch(
        "homeassistant.components.bluetooth.update_coordinator.async_address_present",
        return_value=False,
    ):
        coordinator = DolphinSkimmiCoordinator(
            hass,
            config_entry_id=make_entry().entry_id,
            address=ADDRESS,
            title=TITLE,
            mode=mode,
            poll_interval_minutes=poll_interval,
            full_update_interval_minutes=full_update_interval,
            post_activity_hold_minutes=post_activity_hold_minutes,
        )
        # Presentation fixtures inject replies directly, without a live device
        # responding to each write. Transport sequencing has its own tests.
        coordinator._frame_writer._serialize_reads = False
        return coordinator


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up an entry without starting a real Bluetooth listener."""
    # The coordinator's listener is patched below. Mark transport dependencies
    # loaded so these lifecycle tests exercise this integration rather than a
    # host Bluetooth adapter.
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})
    entry.add_to_hass(hass)
    with patch(
        "homeassistant.components.bluetooth.update_coordinator.async_address_present",
        return_value=False,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    entry.runtime_data._frame_writer._serialize_reads = False
    # Most lifecycle tests drive status notifications directly and do not
    # model config read responses. Dedicated configuration tests re-enable it.
    entry.runtime_data.telemetry._on_status_request = None


async def test_setup_creates_all_entities_with_stable_metadata(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)

    assert hass.states.get("binary_sensor.skimmi01_connection_status").state == "off"
    assert hass.states.get("sensor.skimmi01_connection_reason").state == (
        "stay_connected"
    )
    assert (
        hass.states.get("button.skimmi01_temporary_disconnect").state == "unavailable"
    )
    assert hass.states.get("button.skimmi01_temporary_connect").state == ("unavailable")
    assert hass.states.get("button.skimmi01_update_quick").state != "unavailable"
    assert hass.states.get("button.skimmi01_update_full").state != "unavailable"
    assert {
        entity_id: hass.states.get(entity_id).state
        for entity_id in PICKUP_BUTTON_ENTITY_IDS
    } == {entity_id: "unknown" for entity_id in PICKUP_BUTTON_ENTITY_IDS}
    assert {
        entity_id: hass.states.get(entity_id).state
        for entity_id in START_MODE_BUTTON_ENTITY_IDS
    } == {entity_id: "unknown" for entity_id in START_MODE_BUTTON_ENTITY_IDS}
    assert hass.states.get(STOP_BUTTON_ENTITY_ID).state == "unknown"
    assert hass.states.get("vacuum.skimmi01").state == "unknown"
    assert hass.states.get("vacuum.skimmi01").attributes["supported_features"] == int(
        VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
    )
    assert {
        entity_id: hass.states.get(entity_id).state for entity_id in NUMBER_ENTITY_IDS
    } == {entity_id: "unknown" for entity_id in NUMBER_ENTITY_IDS}
    for entity_id in SENSOR_ENTITY_IDS:
        if entity_id in {
            "sensor.skimmi01_drive_command",
            "sensor.skimmi01_front_paddle_command",
            "sensor.skimmi01_connection_reason",
        }:
            continue
        assert hass.states.get(entity_id).state == "unavailable"
    assert hass.states.get("sensor.skimmi01_drive_command").state == "stopped"
    assert hass.states.get("sensor.skimmi01_front_paddle_command").state == "stopped"

    registry = er.async_get(hass)
    entities = [registry.async_get(entity_id) for entity_id in SENSOR_ENTITY_IDS]
    assert all(entity is not None for entity in entities)
    assert len({entity.unique_id for entity in entities if entity is not None}) == 24
    assert registry.async_get("sensor.skimmi01_battery_voltage").unique_id == (
        f"{entry.entry_id}_battery_voltage"
    )
    uptime = registry.async_get("sensor.skimmi01_device_uptime")
    assert uptime is not None
    assert uptime.entity_category is EntityCategory.DIAGNOSTIC
    uptime_state = hass.states.get("sensor.skimmi01_device_uptime")
    assert uptime_state.attributes["device_class"] == "duration"
    assert uptime_state.attributes["unit_of_measurement"] == "s"
    completion = registry.async_get("sensor.skimmi01_cycle_completion_time")
    assert completion is not None
    assert (
        hass.states.get("sensor.skimmi01_cycle_completion_time").attributes[
            "device_class"
        ]
        == "timestamp"
    )
    assert (
        "state_class"
        not in hass.states.get("sensor.skimmi01_cycle_completion_time").attributes
    )
    last_full_update = registry.async_get("sensor.skimmi01_last_full_update")
    assert last_full_update is not None
    assert last_full_update.entity_category is EntityCategory.DIAGNOSTIC
    for entity_id in (
        "sensor.skimmi01_device_uptime",
        "sensor.skimmi01_error_code",
        "sensor.skimmi01_pcb_operating_hours",
        "sensor.skimmi01_cleaning_cycle_counter",
        "sensor.skimmi01_charging_counter",
        "sensor.skimmi01_charge_current_diagnostic",
    ):
        entity = registry.async_get(entity_id)
        assert entity is not None
        assert entity.entity_category is EntityCategory.DIAGNOSTIC
    for entity_id in (
        "sensor.skimmi01_battery_voltage",
        "sensor.skimmi01_battery_temperature",
        "sensor.skimmi01_consumption_current",
        "sensor.skimmi01_charge_current",
        "sensor.skimmi01_pv_voltage",
        "sensor.skimmi01_battery_soc",
        "sensor.skimmi01_operating_state",
        "sensor.skimmi01_operating_mode",
        "sensor.skimmi01_charge_source",
        "sensor.skimmi01_cleaning_program",
        "sensor.skimmi01_cycle_duration",
        "sensor.skimmi01_cycle_completion_time",
    ):
        entity = registry.async_get(entity_id)
        assert entity is not None
        assert entity.entity_category is None
    for entity_id in DIAGNOSTIC_BUTTON_ENTITY_IDS:
        entity = registry.async_get(entity_id)
        assert entity is not None
        assert entity.entity_category is EntityCategory.DIAGNOSTIC
    for entity_id in (
        START_MODE_BUTTON_ENTITY_IDS
        + PICKUP_BUTTON_ENTITY_IDS
        + (STOP_BUTTON_ENTITY_ID,)
    ):
        entity = registry.async_get(entity_id)
        assert entity is not None
        assert entity.entity_category is None
    for entity_id in NUMBER_ENTITY_IDS:
        number = registry.async_get(entity_id)
        assert number is not None
        assert number.entity_category is EntityCategory.CONFIG
        assert hass.states.get(entity_id).attributes["unit_of_measurement"] == "min"
    assert {
        registry.async_get(entity_id).original_name for entity_id in NUMBER_ENTITY_IDS
    } == {"Clean duration", "Daytime delay", "Nighttime delay"}
    assert {
        entity_id: hass.states.get(entity_id).attributes["icon"]
        for entity_id in NUMBER_ENTITY_IDS
    } == {
        "number.skimmi01_clean_duration": "mdi:timer",
        "number.skimmi01_daytime_delay": "mdi:weather-sunny",
        "number.skimmi01_nighttime_delay": "mdi:weather-night",
    }
    assert registry.async_get("button.skimmi01_update_quick").original_name == (
        "Update quick"
    )
    assert registry.async_get("button.skimmi01_update_full").original_name == (
        "Update full"
    )

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("connected,recover", [(False, False), (True, False), (True, True)])
async def test_advertisement_rssi_expires_after_one_minute(
    hass: HomeAssistant,
    connected: bool,
    recover: bool,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ON_DEMAND)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)

    coordinator = entry.runtime_data
    coordinator._client = SimpleNamespace(is_connected=True) if connected else None
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == (
        "unknown" if connected else "unavailable"
    )
    stale_callbacks: list[object] = []

    def capture_stale_callback(
        _hass: HomeAssistant,
        delay: float,
        action: object,
    ) -> Mock:
        assert delay == pytest.approx(60.0, abs=0.01)
        stale_callbacks.append(action)
        return Mock()

    with patch(
        "custom_components.dolphin_skimmi.coordinator.async_call_later",
        side_effect=capture_stale_callback,
    ):
        coordinator._async_handle_bluetooth_event(
            SimpleNamespace(rssi=-73, time=hass.loop.time()),
            Mock(),
        )
    await hass.async_block_till_done()

    state = hass.states.get("sensor.skimmi01_advertisement_rssi")
    assert state.state == "-73"
    assert state.attributes["device_class"] == "signal_strength"
    assert state.attributes["unit_of_measurement"] == "dBm"
    assert len(stale_callbacks) == 1

    # Short polling connections must not hide a still-fresh advertisement.
    grace_callbacks: list[object] = []

    def capture_grace_callback(
        _hass: HomeAssistant, delay: float, action: object
    ) -> Mock:
        assert delay == 10.0
        grace_callbacks.append(action)
        return Mock()

    for polling_connected in (True, False, connected):
        coordinator._client = (
            SimpleNamespace(is_connected=True) if polling_connected else None
        )
        with patch(
            "custom_components.dolphin_skimmi.sensor.async_call_later",
            side_effect=capture_grace_callback,
        ):
            coordinator.async_update_listeners()
        await hass.async_block_till_done()
        assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == "-73"

    if not connected:
        grace_callbacks[-1](coordinator.telemetry._wall_clock())

    stale_callback = stale_callbacks[0]
    assert callable(stale_callback)
    stale_callback(coordinator.telemetry._wall_clock())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == (
        "unknown" if connected else "unavailable"
    )

    coordinator._client = None
    with patch(
        "custom_components.dolphin_skimmi.sensor.async_call_later",
        side_effect=capture_grace_callback,
    ):
        coordinator.async_update_listeners()
    await hass.async_block_till_done()
    if connected:
        assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == "unknown"
        # Other coordinator updates must not restart the grace period.
        count = len(grace_callbacks)
        coordinator.async_update_listeners()
        assert len(grace_callbacks) == count
        if recover:
            with patch(
                "custom_components.dolphin_skimmi.coordinator.async_call_later",
                return_value=Mock(),
            ):
                coordinator._record_advertisement_rssi(
                    SimpleNamespace(rssi=-70, time=hass.loop.time() + 1),
                    source="advertisement",
                )
            assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == "-70"
        grace_callbacks[-1](coordinator.telemetry._wall_clock())
    assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == (
        "-70" if recover else "unavailable"
    )

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_scanner_history_sampling_is_independent_of_poll_interval(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_POLLING, poll_interval=2)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)

    coordinator = entry.runtime_data
    service_info = SimpleNamespace(rssi=-73, time=hass.loop.time())
    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
        patch(
            "custom_components.dolphin_skimmi.coordinator.async_call_later",
            return_value=Mock(),
        ) as call_later,
    ):
        coordinator._async_sample_advertisement_history()

    assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == "-73"
    delays = [call.args[1] for call in call_later.call_args_list]
    assert 30.0 in delays
    assert any(delay == pytest.approx(60.0, abs=0.01) for delay in delays)
    assert len(delays) == 2

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_scanner_history_recovers_rotated_address(
    hass: HomeAssistant, ambiguous: bool
) -> None:
    entry = make_entry()
    manager_path = "homeassistant.components.bluetooth.update_coordinator."
    bluetooth_path = "custom_components.dolphin_skimmi.coordinator.bluetooth."
    new_address = "02:11:22:33:44:88"
    info = SimpleNamespace(
        address=new_address,
        name=TITLE,
        time=hass.loop.time(),
        rssi=-71,
        manufacturer_data={MANUFACTURER_ID: b"\x64\x14"},
        service_uuids=[NUS_SERVICE_UUID],
    )
    advertisements = [info]
    if ambiguous:
        advertisements.append(
            SimpleNamespace(**(vars(info) | {"address": "02:11:22:33:44:99"}))
        )
    original_cancel = Mock()
    new_cancel = Mock()

    def register_callback(_hass, callback, matcher, *_args, **_kwargs):
        if matcher["address"] == new_address:
            callback(info, None)
            return new_cancel
        return original_cancel

    with (
        patch(manager_path + "async_address_present", return_value=False),
        patch(
            manager_path + "async_register_callback",
            side_effect=register_callback,
        ) as register,
        patch(manager_path + "async_track_unavailable", side_effect=lambda *_: Mock()),
        patch(bluetooth_path + "async_last_service_info", return_value=None),
        patch(
            bluetooth_path + "async_discovered_service_info", return_value=[]
        ) as discovered,
    ):
        await setup_entry(hass, entry)
        coordinator = entry.runtime_data
        discovered.return_value = advertisements
        coordinator._advertisement_history_sample_cancel()
        with patch.object(coordinator._debounced_poll, "async_schedule_call") as poll:
            coordinator._async_sample_advertisement_history()
            if ambiguous:
                assert coordinator.address == ADDRESS
                assert register.call_count == 1
                original_cancel.assert_not_called()
            else:
                assert coordinator.address == new_address
                assert coordinator.configured_address == ADDRESS
                assert coordinator._last_service_info is info
                assert register.call_args.args[2]["address"] == new_address
                original_cancel.assert_called_once_with()
                poll.assert_called_once_with()
                assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == "-71"

        assert all(
            call.args[3] is BluetoothScanningMode.PASSIVE
            for call in register.call_args_list
        )
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    (original_cancel if ambiguous else new_cancel).assert_called_once_with()


async def test_missing_address_requests_bounded_scan_and_recovers(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._advertised_name = TITLE
    bluetooth_path = "custom_components.dolphin_skimmi.coordinator.bluetooth."
    scan_started = asyncio.Event()
    scan_finished = asyncio.Event()

    async def scan(_hass):
        scan_started.set()
        await scan_finished.wait()

    with (
        patch(bluetooth_path + "async_last_service_info", return_value=None),
        patch.object(coordinator, "_async_follow_advertised_name") as recover,
        patch(bluetooth_path + "async_request_active_scan", side_effect=scan) as request,
        patch(
            "custom_components.dolphin_skimmi.coordinator.async_call_later",
            return_value=Mock(),
        ),
    ):
        recover.return_value = None
        coordinator._async_sample_advertisement_history()
        request.assert_not_called()  # Allow the initial passive discovery window.
        coordinator._address_recovery_scan_after = hass.loop.time()
        coordinator._snapshot_connecting = True
        coordinator._async_sample_advertisement_history()
        await scan_started.wait()
        coordinator._async_sample_advertisement_history()
        assert request.call_count == 1  # A running sweep cannot overlap another.
        recover.reset_mock()
        scan_finished.set()
        await coordinator._address_recovery_scan_task
        recover.assert_called_once_with()
        coordinator._snapshot_connecting = False
        coordinator._async_sample_advertisement_history()
        assert request.call_count == 1  # Failed discovery respects the cooldown.
        coordinator._address_recovery_scan_after = hass.loop.time()
        coordinator._async_sample_advertisement_history()
        await coordinator._address_recovery_scan_task
        assert request.call_count == 2
        await coordinator.async_shutdown()


@pytest.mark.parametrize("reason", ["fresh", "connected", "unnamed"])
async def test_address_recovery_scan_skips_fresh_connected_or_unnamed_device(
    hass: HomeAssistant, reason: str
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._advertised_name = None if reason == "unnamed" else TITLE
    coordinator._address_recovery_scan_after = hass.loop.time()
    if reason == "connected":
        coordinator._client = SimpleNamespace(is_connected=True)
    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=SimpleNamespace(rssi=-70, time=hass.loop.time())
            if reason == "fresh" else None,
        ),
        patch.object(coordinator, "_async_follow_advertised_name", return_value=None),
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_request_active_scan",
        ) as request,
    ):
        coordinator._async_sample_advertisement_history()
        assert coordinator._address_recovery_scan_task is None
        request.assert_not_called()
        coordinator._client = None
        await coordinator.async_shutdown()


async def test_address_recovery_scan_cancelled_on_shutdown(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._advertised_name = TITLE
    coordinator._address_recovery_scan_after = hass.loop.time()
    started = asyncio.Event()

    async def scan(_hass):
        started.set()
        await asyncio.Event().wait()

    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_request_active_scan",
            side_effect=scan,
        ),
        patch.object(coordinator, "_async_follow_advertised_name") as recover,
    ):
        coordinator._async_schedule_address_recovery_scan()
        await started.wait()
        task = coordinator._address_recovery_scan_task
        await coordinator.async_shutdown()
        assert task.cancelled()
        assert coordinator._address_recovery_scan_task is None
        recover.assert_not_called()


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
        "1300",
        "0701",
        "0d00",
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
        "1300",
        "0701",
        "0d00",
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


async def test_connection_reason_sensor_keeps_disconnected_requests_visible(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ON_DEMAND)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)

    coordinator = entry.runtime_data
    assert hass.states.get("sensor.skimmi01_connection_reason").state == "none"
    with patch(
        "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
        return_value=None,
    ):
        await coordinator.async_quick_update()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_connection_reason").state == "quick_update"

    with patch(
        "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
        return_value=None,
    ):
        await coordinator.async_full_update()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_connection_reason").state == "full_update"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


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


async def test_scheduled_state_expires_and_recovers_incrementally(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="dolphin_skimmi")
    entry = make_entry(mode=CONNECTION_MODE_ADAPTIVE, poll_interval=1)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    assert hass.states.get("vacuum.skimmi01").state == "unavailable"
    assert hass.states.get("sensor.skimmi01_drive_command").state == "unavailable"
    received_at = coordinator.telemetry._wall_clock()
    for key, value in {
        SensorKey.BATTERY_SOC: 80,
        SensorKey.CONSUMPTION_CURRENT: 0.043,
        SensorKey.CHARGE_CURRENT: 0.005,
        SensorKey.SOFTWARE_VERSION: "21.20",
        SensorKey.LAST_FULL_UPDATE: received_at,
    }.items():
        coordinator.telemetry._publish(
            key,
            value,
            available=True,
            source="poll",
            received_at=received_at,
        )
    status = SystemStatus(7, 0, 45, 0, 0x11, 0, 80)
    coordinator.telemetry._accept_system_status(status)
    await hass.async_block_till_done()

    assert hass.states.get("vacuum.skimmi01").state == "idle"
    assert hass.states.get("sensor.skimmi01_battery_soc").state == "80"
    assert hass.states.get("sensor.skimmi01_consumption_current").state == "unknown"
    assert hass.states.get("sensor.skimmi01_charge_current").state == "unknown"
    assert hass.states.get("sensor.skimmi01_charge_current_diagnostic").state == "0.005"
    assert hass.states.get("sensor.skimmi01_drive_command").state == "stopped"

    stale_cancel = coordinator._scheduled_state_stale_cancel
    assert stale_cancel is not None
    stale_cancel()
    coordinator._scheduled_state_stale_cancel = None
    coordinator._async_expire_scheduled_state(received_at)
    await hass.async_block_till_done()
    assert (
        sum("scheduled telemetry unavailable" in message for message in caplog.messages)
        == 1
    )

    assert hass.states.get("vacuum.skimmi01").state == "unavailable"
    for entity_id in (
        "sensor.skimmi01_battery_soc",
        "sensor.skimmi01_consumption_current",
        "sensor.skimmi01_charge_current",
        "sensor.skimmi01_drive_command",
    ):
        assert hass.states.get(entity_id).state == "unavailable"
    assert hass.states.get("sensor.skimmi01_last_quick_update").state != "unavailable"
    assert hass.states.get("sensor.skimmi01_last_full_update").state != "unavailable"
    assert hass.states.get("binary_sensor.skimmi01_connection_status").state == "off"
    assert hass.states.get("button.skimmi01_update_quick").state != "unavailable"
    assert hass.states.get("button.skimmi01_update_full").state != "unavailable"
    assert (
        hass.states.get("button.skimmi01_temporary_disconnect").state == "unavailable"
    )
    assert all(
        hass.states.get(entity_id).state == "unavailable"
        for entity_id in NUMBER_ENTITY_IDS
    )

    coordinator.telemetry._publish(
        SensorKey.BATTERY_SOC,
        79,
        available=True,
        source="poll",
        received_at=received_at,
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_battery_soc").state == "unavailable"
    coordinator.telemetry._accept_system_status(status)
    await hass.async_block_till_done()
    assert (
        sum("scheduled telemetry recovered" in message for message in caplog.messages)
        == 1
    )
    assert hass.states.get("vacuum.skimmi01").state == "idle"
    assert hass.states.get("sensor.skimmi01_battery_soc").state == "79"
    assert hass.states.get("sensor.skimmi01_consumption_current").state == "unknown"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_scheduled_currents_show_only_fresh_held_values(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ADAPTIVE)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    coordinator._client = FakeClient()
    coordinator._record_scheduled_state_freshness()
    received_at = coordinator.telemetry._wall_clock()
    for key, value in {
        SensorKey.CONSUMPTION_CURRENT: 0.043,
        SensorKey.CHARGE_CURRENT: 0.5,
    }.items():
        coordinator.telemetry._publish(
            key,
            value,
            available=True,
            source="log",
            received_at=received_at,
        )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_consumption_current").state == "unknown"
    assert hass.states.get("sensor.skimmi01_charge_current").state == "unknown"

    coordinator._adaptive_holding = True
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_consumption_current").state == "0.043"
    assert hass.states.get("sensor.skimmi01_charge_current").state == "0.5"
    assert hass.states.get("sensor.skimmi01_charge_current_diagnostic").state == "0.5"

    coordinator._adaptive_holding = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_consumption_current").state == "unknown"
    assert hass.states.get("sensor.skimmi01_charge_current").state == "unknown"
    assert hass.states.get("sensor.skimmi01_charge_current_diagnostic").state == "0.5"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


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


@pytest.mark.parametrize("hold_minutes", [0, 2])
async def test_adaptive_charging_uses_current_to_hold_and_release(
    hass: HomeAssistant, hold_minutes: int,
) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ADAPTIVE, post_activity_hold_minutes=hold_minutes
    )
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

    for index, current_ma in enumerate((500, 50, 50, 500, 50, 50, 50)):
        if index == 6:
            assert coordinator._post_charge_hold_until is not None
            coordinator._post_charge_hold_until = hass.loop.time() - 1
        coordinator.telemetry.handle_debug_notification(
            None,
            encode_debug_record(
                b"[I] 41251: [Manager] Bat: v 12083, curr -43, temp 263, "
                + f"soc 99, pv 13000, chgCur {current_ma}\r\n".encode()
            ),
        )
        await complete_followup_snapshot(coordinator)
        await hass.async_block_till_done()
        if index == 2 and hold_minutes == 0:
            assert coordinator._post_charge_hold_until is None
            break
        if index < 6:
            assert coordinator.connected
        if index in (2, 5):
            assert coordinator.connection_reason == "post_charge"
            assert coordinator._post_charge_hold_until == pytest.approx(
                hass.loop.time() + hold_minutes * 60, abs=1
            )
        if current_ma == 500:
            assert coordinator._post_charge_hold_until is None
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
    for index in range(3):
        if index == 2:
            assert coordinator._post_charge_hold_until is not None
            coordinator._post_charge_hold_until = hass.loop.time() - 1
        coordinator.telemetry.handle_debug_notification(
            None,
            encode_debug_record(
                b"[I] 41251: [Manager] Bat: v 12083, curr -43, temp 263, "
                + f"soc {release_soc}, pv 13000, chgCur 50\r\n".encode()
            ),
        )
        await complete_followup_snapshot(coordinator)
        await hass.async_block_till_done()
        assert coordinator.connected is (index < 2)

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


async def test_failed_startup_full_update_holds_connection_for_recovery(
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

    assert coordinator.connected
    assert coordinator.telemetry.recovering
    assert coordinator.connection_reason == "recovery"
    with coordinator._connection_manager.acquire(ConnectionReason.CONFIG):
        assert coordinator.connection_reason == "recovery"
    with coordinator._connection_manager.acquire(ConnectionReason.CONTROL_PENDING):
        assert coordinator.connection_reason == "manual"
    assert coordinator._next_full_update_at == next_full_update_at
    assert not coordinator._full_update_sample_is_due()
    assert not coordinator._connection_manager.can_disconnect()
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


async def test_temporary_connect_is_enabled_while_disconnected(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_POLLING)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    assert hass.states.get("button.skimmi01_temporary_connect").state != ("unavailable")

    service_info = SimpleNamespace(device=object(), time=hass.loop.time(), rssi=-70)
    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
        patch.object(coordinator._debounced_poll, "async_schedule_call") as schedule,
    ):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.skimmi01_temporary_connect"},
            blocking=True,
        )

    assert coordinator._stay_connected_override_pending
    schedule.assert_called_once_with()

    client = FakeClient()
    with patch(
        "custom_components.dolphin_skimmi.coordinator.establish_connection",
        new=AsyncMock(return_value=client),
    ):
        await coordinator._async_poll_device(service_info)
    await hass.async_block_till_done()

    assert coordinator.connected
    assert not coordinator._stay_connected_override_pending
    assert coordinator.stay_connected_override_active
    assert coordinator._probe_timeout_cancel is None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_refresh_and_temporary_disconnect_are_separate_buttons(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ADAPTIVE)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    assert hass.states.get("button.skimmi01_update_quick").state != "unavailable"
    assert (
        hass.states.get("button.skimmi01_temporary_disconnect").state == "unavailable"
    )

    service_info = SimpleNamespace(device=object(), time=hass.loop.time(), rssi=-70)
    with (
        patch(
            "custom_components.dolphin_skimmi.coordinator.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
        patch.object(coordinator._debounced_poll, "async_schedule_call") as schedule,
    ):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.skimmi01_update_quick"},
            blocking=True,
        )
    schedule.assert_called_once_with()

    client = FakeClient()
    coordinator._client = client
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("button.skimmi01_temporary_disconnect").state == (
        "unavailable"
    )

    coordinator.last_system_status = SimpleNamespace(
        operating_state="idle",
        operating_mode="idle",
        charge_source="ac_adapter",
        cleaning_program="eco",
    )
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("button.skimmi01_temporary_disconnect").state == (
        "unavailable"
    )

    coordinator.last_system_status = SimpleNamespace(
        operating_state="active",
        operating_mode="cleaning",
        charge_source="not_charging",
        cleaning_program="eco",
    )
    coordinator._adaptive_holding = True
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert (
        hass.states.get("button.skimmi01_temporary_disconnect").state != "unavailable"
    )
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.skimmi01_temporary_disconnect"},
        blocking=True,
    )
    assert client.disconnect_calls == 1
    assert coordinator._temporary_disconnect_until is not None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_stay_connected_override_holds_low_charge_session_until_expiry(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ADAPTIVE)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    coordinator._snapshot_status_received = True
    coordinator._snapshot_battery_received = True
    coordinator.last_system_status = SimpleNamespace(
        operating_state="idle",
        operating_mode="idle",
        charge_source="ac_adapter",
        cleaning_program="eco",
        error_code=0,
    )
    coordinator.telemetry._publish(
        SensorKey.CHARGE_CURRENT,
        0.05,
        available=True,
        source="log",
        received_at=coordinator.telemetry._wall_clock(),
    )
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert hass.states.get("button.skimmi01_temporary_connect").state != "unavailable"
    coordinator._activate_stay_connected_override()
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert coordinator.stay_connected_override_active
    assert coordinator._stay_connected_override_until is not None
    assert coordinator._stay_connected_override_until >= (
        hass.loop.time() + STAY_CONNECTED_OVERRIDE_SECONDS - 1
    )
    assert coordinator.temporary_disconnect_available
    assert coordinator._stay_connected_override_cancel is not None
    coordinator._handle_battery_log()
    await hass.async_block_till_done()
    assert coordinator.connected
    assert client.disconnect_calls == 0

    timer_cancel = coordinator._stay_connected_override_cancel
    assert timer_cancel is not None
    timer_cancel()
    coordinator._stay_connected_override_until = hass.loop.time() - 1
    await coordinator._async_expire_stay_connected_override(
        coordinator.telemetry._wall_clock()
    )
    await hass.async_block_till_done()

    assert not coordinator.stay_connected_override_active
    assert client.disconnect_calls == 1
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "reason",
    [ConnectionReason.MANUAL, ConnectionReason.CLEANING, ConnectionReason.CONFIG],
)
async def test_temporary_connect_takes_lease_on_existing_connection(
    hass: HomeAssistant, reason: ConnectionReason
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ADAPTIVE)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    # Model completed setup, which clears the initial pending poll.
    coordinator._poll_pending = False
    lease = coordinator._connection_manager.acquire(reason)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    previous_reason = coordinator.connection_reason

    with patch.object(coordinator, "async_quick_update") as quick_update:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.skimmi01_temporary_connect"},
            blocking=True,
        )
        await hass.async_block_till_done()
    quick_update.assert_not_called()
    assert coordinator._client is client
    assert coordinator.stay_connected_override_active
    assert (
        ConnectionReason.TEMPORARY_OVERRIDE in coordinator._connection_manager.reasons
    )
    assert reason in coordinator._connection_manager.reasons
    assert hass.states.get("sensor.skimmi01_connection_reason").state == (
        "manual" if reason == ConnectionReason.MANUAL else "temporary"
    )
    assert hass.states.get("button.skimmi01_temporary_connect").state == "unavailable"
    with pytest.raises(HomeAssistantError):
        await coordinator.async_stay_connected_override()

    coordinator._stay_connected_override_cancel()
    coordinator._stay_connected_override_until = hass.loop.time() - 1
    with patch.object(coordinator, "_evaluate_snapshot_connection"):
        await coordinator._async_expire_stay_connected_override(
            coordinator.telemetry._wall_clock()
        )
    assert coordinator.connection_reason == previous_reason
    assert coordinator.stay_connected_override_available
    lease.release()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_temporary_connect_button_is_unavailable_while_busy(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ADAPTIVE)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)

    coordinator = entry.runtime_data
    entity_id = "button.skimmi01_temporary_connect"
    assert hass.states.get(entity_id).state != "unavailable"

    coordinator._snapshot_connecting = True
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"

    coordinator._snapshot_connecting = False
    coordinator._client = FakeClient()
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state != "unavailable"

    coordinator._activate_stay_connected_override()
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"

    coordinator._clear_stay_connected_override()
    coordinator._client = None
    coordinator._stay_connected_override_pending = True
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"

    coordinator._stay_connected_override_pending = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state != "unavailable"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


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


async def test_sensor_values_unknowns_and_disconnect_availability(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)

    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    coordinator.telemetry.handle_debug_notification(
        None,
        encode_debug_record(
            b"[I] 41251: [Manager] Bat: v 11464, curr -681, temp 263, "
            b"soc 82, pv 11634, chgCur 5\r\n"
        ),
    )
    status_body = bytes([0x50, 2, 1, 3, 0, 12, 0, 45, 0, 0, 0, 0, 0xCC, 0, 0x11, 0])
    coordinator.telemetry.handle_protocol_notification(
        None, response_frame("0701", status_body)
    )
    device_info_body = bytes.fromhex(
        "5008534b494d4d493031000000000000000000000000"
        "1500140001004a0100a4002a0065000b0000"
    )
    coordinator.telemetry.handle_protocol_notification(
        None, response_frame("1300", device_info_body)
    )
    await hass.async_block_till_done()

    expected = {
        "sensor.skimmi01_battery_voltage": "11.464",
        "sensor.skimmi01_consumption_current": "-0.681",
        "sensor.skimmi01_battery_temperature": "26.3",
        "sensor.skimmi01_battery_soc": "82",
        "sensor.skimmi01_pv_voltage": "11.634",
        "sensor.skimmi01_charge_current": "0.005",
        "sensor.skimmi01_charge_current_diagnostic": "0.005",
        "sensor.skimmi01_device_uptime": "41.251",
        "sensor.skimmi01_operating_state": "active",
        "sensor.skimmi01_operating_mode": "cleaning",
        "sensor.skimmi01_charge_source": "ac_adapter",
        "sensor.skimmi01_cycle_duration": "45",
        "sensor.skimmi01_cycle_completion_time": "unknown",
        "sensor.skimmi01_cleaning_program": "eco",
        "sensor.skimmi01_error_code": "0xcc",
        "sensor.skimmi01_connection_reason": "stay_connected",
        "sensor.skimmi01_advertisement_rssi": "unknown",
        "sensor.skimmi01_drive_command": "stopped",
        "sensor.skimmi01_front_paddle_command": "stopped",
        "sensor.skimmi01_pcb_operating_hours": "164.7",
        "sensor.skimmi01_cleaning_cycle_counter": "101",
        "sensor.skimmi01_charging_counter": "11",
    }
    assert {
        entity_id: hass.states.get(entity_id).state
        for entity_id in SENSOR_ENTITY_IDS
        if entity_id
        not in {
            "sensor.skimmi01_last_quick_update",
            "sensor.skimmi01_last_full_update",
        }
    } == expected
    assert hass.states.get("sensor.skimmi01_last_quick_update").state != "unknown"
    assert hass.states.get("sensor.skimmi01_last_full_update").state != "unknown"
    assert hass.states.get("sensor.skimmi01_battery_soc").state != "12"
    assert hass.states.get("vacuum.skimmi01").state == "cleaning"
    assert all(
        hass.states.get(entity_id).state == "unknown" for entity_id in NUMBER_ENTITY_IDS
    )

    coordinator.telemetry._publish(
        "pv_voltage",
        None,
        available=True,
        source="poll",
        received_at=coordinator.telemetry._wall_clock(),
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.skimmi01_pv_voltage").state == "unknown"

    coordinator._async_connection_lost()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.skimmi01_connection_status").state == "off"
    assert (
        hass.states.get("button.skimmi01_temporary_disconnect").state == "unavailable"
    )
    assert all(
        hass.states.get(entity_id).state == "unavailable"
        for entity_id in SENSOR_ENTITY_IDS
        if entity_id
        not in {
            "sensor.skimmi01_drive_command",
            "sensor.skimmi01_front_paddle_command",
            "sensor.skimmi01_connection_reason",
            "sensor.skimmi01_advertisement_rssi",
        }
    )
    assert hass.states.get("sensor.skimmi01_advertisement_rssi").state == "unknown"
    assert hass.states.get("sensor.skimmi01_drive_command").state == "stopped"
    assert hass.states.get("sensor.skimmi01_front_paddle_command").state == "stopped"
    assert hass.states.get("vacuum.skimmi01").state == "unknown"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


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


async def test_reload_preserves_entities_and_replaces_coordinator(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    shutdown = AsyncMock()
    with (
        patch(
            "homeassistant.components.bluetooth.update_coordinator.async_address_present",
            return_value=False,
        ),
        patch.object(
            DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
        ),
        patch.object(DolphinSkimmiCoordinator, "async_shutdown", shutdown),
    ):
        await setup_entry(hass, entry)
        original = entry.runtime_data
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not original
    assert shutdown.await_count == 1
    assert all(
        hass.states.get(entity_id) is not None for entity_id in SENSOR_ENTITY_IDS
    )

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unload_removes_entities_and_stops_coordinator(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    shutdown = AsyncMock()
    with (
        patch.object(
            DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
        ),
        patch.object(DolphinSkimmiCoordinator, "async_shutdown", shutdown),
    ):
        await setup_entry(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    shutdown.assert_awaited_once()
    assert hass.states.get("binary_sensor.skimmi01_connection_status").state == (
        "unavailable"
    )
    assert hass.states.get("button.skimmi01_temporary_disconnect").state == (
        "unavailable"
    )
    assert all(
        hass.states.get(entity_id).state == "unavailable"
        for entity_id in SENSOR_ENTITY_IDS
    )


async def wait_for_writes(client: FakeClient, count: int) -> None:
    """Yield until an asynchronous entity action has written enough frames."""
    for _ in range(100):
        if len(client.writes) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"expected {count} writes, got {len(client.writes)}")


async def test_vacuum_start_always_starts_eco_without_config_writes(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    client.writes.clear()

    status = bytes([0x50, 7, 0, 1, 0, 80, 0, 45, 0, 0, 0, 0, 0, 0, 0x11, 0])
    coordinator.telemetry.handle_protocol_notification(
        None, response_frame("0701", status)
    )
    await hass.async_block_till_done()
    client.writes.clear()

    action = asyncio.create_task(
        hass.services.async_call(
            "vacuum",
            "start",
            {"entity_id": "vacuum.skimmi01"},
            blocking=True,
        )
    )
    await wait_for_writes(client, 1)
    coordinator._handle_protocol_notification(
        None, response_frame("0003", bytes.fromhex("50000000"))
    )
    await wait_for_writes(client, 2)
    assert [parse_write(frame)[0] for frame in client.writes] == ["0003", "0701"]
    assert parse_write(client.writes[0]) == ("0003", "0011007800000000")
    coordinator._handle_protocol_notification(None, status_response(main_state=2))
    await action

    await hass.config_entries.async_unload(entry.entry_id)


def parse_write(frame: bytes) -> tuple[str, str]:
    """Return opcode and body hex from one request frame."""
    opcode = frame[8:10].hex()
    body_length = int.from_bytes(frame[10:12], "little")
    return opcode, frame[12 : 12 + body_length].hex()


async def test_manual_actions_publish_commands_and_vacuum_stop_exits_manual(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(None, status_response())
    client.writes.clear()

    manual = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "manual_control",
            {
                "entity_id": "vacuum.skimmi01",
                "channel": "drive",
                "direction": "forward",
                "latch": True,
            },
            blocking=True,
        )
    )
    await wait_for_writes(client, 1)
    assert parse_write(client.writes[0]) == ("0901", "9c9c0000")
    coordinator._handle_protocol_notification(
        None, response_frame("0901", bytes.fromhex("50000000"))
    )
    await manual
    await hass.async_block_till_done()
    assert [parse_write(frame) for frame in client.writes] == [("0901", "9c9c0000")]
    assert hass.states.get("sensor.skimmi01_drive_command").state == "forward"
    assert (
        hass.states.get("sensor.skimmi01_drive_command").attributes["latched_direction"]
        == "forward"
    )
    assert hass.states.get("vacuum.skimmi01").state == "idle"

    client.writes.clear()
    stop = asyncio.create_task(
        hass.services.async_call(
            "vacuum",
            "stop",
            {"entity_id": "vacuum.skimmi01"},
            blocking=True,
        )
    )
    await wait_for_writes(client, 1)
    assert parse_write(client.writes[0]) == ("0a01", "")
    coordinator._handle_protocol_notification(
        None, response_frame("0a01", bytes.fromhex("50000000"))
    )
    await wait_for_writes(client, 2)
    assert parse_write(client.writes[1]) == ("0701", "")
    coordinator._handle_protocol_notification(None, status_response())
    await stop
    assert not coordinator.manual.snapshot.active

    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("domain", "service", "service_data"),
    [
        (DOMAIN, "pickup_control", {"action": "come_over"}),
        ("vacuum", "return_to_base", {}),
    ],
)
async def test_pickup_service_enters_pickup_and_sends_one_movement_frame(
    hass: HomeAssistant,
    monkeypatch,
    domain: str,
    service: str,
    service_data: dict[str, str],
) -> None:
    monkeypatch.setattr(
        "custom_components.dolphin_skimmi.control.PICKUP_MODE_SETTLE_SECONDS",
        0,
    )
    entry = make_entry(mode=CONNECTION_MODE_ON_DEMAND)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(None, status_response())
    client.writes.clear()

    pickup = asyncio.create_task(
        hass.services.async_call(
            domain,
            service,
            {"entity_id": "vacuum.skimmi01", **service_data},
            blocking=True,
        )
    )
    await wait_for_writes(client, 1)
    assert parse_write(client.writes[0]) == ("0901", "00000000")
    coordinator._handle_protocol_notification(
        None, response_frame("0901", bytes.fromhex("50000000"))
    )
    await wait_for_writes(client, 2)
    assert parse_write(client.writes[1]) == ("0c01", "")
    coordinator._handle_protocol_notification(
        None, response_frame("0c01", bytes.fromhex("50000000"))
    )
    await wait_for_writes(client, 3)
    assert parse_write(client.writes[2]) == ("0901", "a6a60000")
    coordinator._handle_protocol_notification(
        None, response_frame("0901", bytes.fromhex("50000000"))
    )
    await pickup

    pickup_status = bytes([0x50, 2, 0, 1, 0, 70, 0, 45, 0, 0, 0, 0, 0, 5, 0x11, 0])
    coordinator.telemetry.handle_protocol_notification(
        None, response_frame("0701", pickup_status)
    )
    await hass.async_block_till_done()
    assert hass.states.get("vacuum.skimmi01").state == "idle"
    assert hass.states.get("sensor.skimmi01_operating_mode").state == "pickup"
    assert hass.states.get("sensor.skimmi01_cleaning_program").state == "eco"
    assert hass.states.get("sensor.skimmi01_cycle_completion_time").state == "unavailable"

    assert hass.services.has_service(DOMAIN, "pickup_control")
    assert coordinator.control.pickup_action == "come_over"
    assert coordinator._connection_is_held
    assert coordinator.temporary_disconnect_available
    await hass.config_entries.async_unload(entry.entry_id)


async def test_confirmed_manual_mode_skips_entry_command(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    manual_status = bytes([0x50, 7, 0, 1, 0, 80, 0, 45, 0, 0, 0, 0, 0, 8, 0x11, 0])
    coordinator.telemetry.handle_protocol_notification(
        None, response_frame("0701", manual_status)
    )
    await hass.async_block_till_done()
    assert hass.states.get("vacuum.skimmi01").state == "idle"
    assert hass.states.get("sensor.skimmi01_operating_mode").state == "manual"
    client.writes.clear()

    action = asyncio.create_task(
        coordinator.async_manual_control_raw(
            right_speed=1,
            left_speed=2,
            front_speed=3,
            timeout=5,
        )
    )
    await wait_for_writes(client, 1)
    assert parse_write(client.writes[0]) == ("0901", "01020300")
    coordinator._handle_protocol_notification(
        None, response_frame("0901", bytes.fromhex("50000000"))
    )
    await action
    coordinator.manual.clear()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_vacuum_start_exits_manual_mode_before_starting_cycle(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    coordinator._client = FakeClient()
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(
        None, status_response(cycle_type=8)
    )

    async def accept_idle_status() -> None:
        coordinator.telemetry.handle_protocol_notification(None, status_response())

    with (
        patch.object(coordinator.control, "_all_off_once", new=AsyncMock()) as all_off,
        patch.object(
            coordinator.control, "_send_control_command", new=AsyncMock()
        ) as command,
        patch.object(coordinator.telemetry, "request", new=AsyncMock()) as request,
        patch.object(
            coordinator.control, "_request_fresh_status", side_effect=accept_idle_status
        ),
    ):
        await coordinator.async_start_cleaning()

    all_off.assert_not_awaited()
    assert [call.args for call in command.await_args_list] == [
        (0x010A,),
        (0x0300, bytes.fromhex("0011007800000000")),
    ]
    assert not request.await_args_list
    assert not coordinator._manual_status_observed
    await coordinator.async_shutdown()


async def test_concurrent_manual_actions_send_direct_motor_frames(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(None, status_response())
    client.writes.clear()

    first = asyncio.create_task(
        coordinator.async_manual_control_raw(
            right_speed=1,
            left_speed=2,
            front_speed=3,
            timeout=5,
        )
    )
    second = asyncio.create_task(
        coordinator.async_manual_control_raw(
            right_speed=4,
            left_speed=5,
            front_speed=6,
            timeout=5,
        )
    )
    await asyncio.gather(first, second)
    assert [parse_write(frame) for frame in client.writes] == [
        ("0901", "01020300"),
        ("0901", "04050600"),
    ]
    assert coordinator.manual.snapshot.raw_speeds == (4, 5, 6)
    assert coordinator.control._manual_stream_task is not None
    coordinator.manual.clear()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_status_request_pipelines_all_configuration_reads(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    coordinator.telemetry._on_status_request = (
        coordinator._schedule_configuration_refresh
    )
    await coordinator.telemetry.session_started()

    for _ in range(100):
        config_writes = [
            frame for frame in client.writes if parse_write(frame)[0] == "0202"
        ]
        if len(config_writes) >= 3:
            break
        await asyncio.sleep(0)
    assert len(config_writes) == 3
    assert {parse_write(frame)[1] for frame in config_writes} == {
        "15010400",
        "15020400",
        "13020400",
    }

    for group, parameter, seconds in (
        (0x15, 0x01, 3600),
        (0x15, 0x02, 601),
        (0x13, 0x02, 7200),
    ):
        body = bytes((0x50, group, parameter, 2))
        body += seconds.to_bytes(2, "little") + b"\x00\x00"
        coordinator._handle_protocol_notification(None, response_frame("0202", body))
    await hass.async_block_till_done()

    assert coordinator.configuration_value("eco_cleaning_duration") == 60
    assert coordinator.configuration_value("eco_daytime_delay") == 601 / 60
    assert coordinator.configuration_value("eco_nighttime_delay") == 120
    assert (
        hass.states.get("number.skimmi01_daytime_delay").attributes[
            "device_value_seconds"
        ]
        == 601
    )
    await hass.config_entries.async_unload(entry.entry_id)


async def test_mode_start_button_delegates_its_mode(hass: HomeAssistant) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    with patch.object(
        coordinator, "async_start_program", new=AsyncMock()
    ) as start_program:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.skimmi01_start_edge_only"},
            blocking=True,
        )

    start_program.assert_awaited_once_with("edge")
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("entity_id", "method"),
    [(STOP_BUTTON_ENTITY_ID, "async_stop_cleaning"), ("button.skimmi01_reboot", "async_reboot")],
)
async def test_control_button_delegates_to_coordinator(
    hass: HomeAssistant, entity_id: str, method: str
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    with patch.object(
        coordinator, method, new=AsyncMock()
    ) as stop_cleaning:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": entity_id},
            blocking=True,
        )

    stop_cleaning.assert_awaited_once_with()
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("entity_id", "minutes", "write_body", "read_body", "readback", "state"),
    [
        (
            "number.skimmi01_clean_duration",
            90,
            "1501021815",
            "15010400",
            "5015010218150000",
            "90.0",
        ),
        (
            "number.skimmi01_daytime_delay",
            20,
            "150202b004",
            "15020400",
            "50150202b0040000",
            "20.0",
        ),
        (
            "number.skimmi01_nighttime_delay",
            120,
            "130202201c",
            "13020400",
            "50130202201c0000",
            "120.0",
        ),
    ],
)
async def test_number_write_is_verified_by_readback(
    hass: HomeAssistant,
    entity_id: str,
    minutes: int,
    write_body: str,
    read_body: str,
    readback: str,
    state: str,
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_ON_DEMAND)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(None, status_response())
    await complete_followup_snapshot(coordinator)
    client.writes.clear()

    action = asyncio.create_task(
        hass.services.async_call(
            "number",
            "set_value",
            {
                "entity_id": entity_id,
                "value": minutes,
            },
            blocking=True,
        )
    )
    await wait_for_writes(client, 1)
    assert coordinator.connection_reason == "config"
    assert hass.states.get("sensor.skimmi01_connection_reason").state == "config"
    assert parse_write(client.writes[0]) == ("0102", write_body)
    coordinator._handle_protocol_notification(
        None, response_frame("0102", bytes.fromhex("50000000"))
    )
    await wait_for_writes(client, 2)
    assert parse_write(client.writes[1]) == ("0202", read_body)
    assert coordinator.connection_reason == "config"
    coordinator._handle_protocol_notification(
        None, response_frame("0202", bytes.fromhex(readback))
    )
    await action

    assert coordinator.connection_reason == "none"
    assert hass.states.get(entity_id).state == state
    assert [parse_write(frame)[0] for frame in client.writes] == ["0102", "0202"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_number_write_does_not_send_motor_commands(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(None, status_response())
    client.writes.clear()

    action = asyncio.create_task(
        hass.services.async_call(
            "number",
            "set_value",
            {
                "entity_id": "number.skimmi01_clean_duration",
                "value": 45,
            },
            blocking=True,
        )
    )
    await wait_for_writes(client, 1)
    coordinator._handle_protocol_notification(
        None, response_frame("0102", bytes.fromhex("86000000"))
    )
    with pytest.raises(HomeAssistantError):
        await action

    assert [parse_write(frame)[0] for frame in client.writes] == ["0102"]
    assert hass.states.get("number.skimmi01_clean_duration").state == "unavailable"
    assert hass.states.get("number.skimmi01_daytime_delay").state == "unknown"
    assert hass.states.get("number.skimmi01_nighttime_delay").state == "unknown"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_same_opcode_ack_waiters_follow_serialized_write_order(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client

    first = asyncio.create_task(
        coordinator.control._send_tracked(0x0109, build_manual_body(-100, -100, 0))
    )
    second = asyncio.create_task(
        coordinator.control._send_tracked(0x0109, build_manual_body(100, 100, 0))
    )
    await wait_for_writes(client, 2)
    assert [parse_write(frame) for frame in client.writes] == [
        ("0901", "9c9c0000"),
        ("0901", "64640000"),
    ]

    coordinator._handle_protocol_notification(
        None, response_frame("0901", bytes.fromhex("51000000"))
    )
    coordinator._handle_protocol_notification(
        None, response_frame("0901", bytes.fromhex("50000000"))
    )
    with pytest.raises(ControlCommandRejected):
        await first
    await second
    await hass.config_entries.async_unload(entry.entry_id)


async def test_control_ack_timeout_resets_ambiguous_session(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    coordinator._client = client

    with (
        patch(
            "custom_components.dolphin_skimmi.control.ACK_TIMEOUT_SECONDS",
            0.01,
        ),
        pytest.raises(ControlAckTimeout),
    ):
        await coordinator.control._send_control_command(0x0103)

    assert coordinator._client is None
    assert client.disconnect_calls == 1
    assert not coordinator.control._responses._order
    await hass.config_entries.async_unload(entry.entry_id)


async def test_manual_action_rejects_irrelevant_stop_fields(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    coordinator._client = FakeClient()
    await coordinator.telemetry.session_started()
    coordinator.telemetry.handle_protocol_notification(None, status_response())

    with pytest.raises(ServiceValidationError, match="do not accept"):
        await hass.services.async_call(
            DOMAIN,
            "manual_control",
            {
                "entity_id": "vacuum.skimmi01",
                "channel": "drive",
                "direction": "stop",
                "timeout": 5,
            },
            blocking=True,
        )
    await hass.config_entries.async_unload(entry.entry_id)


async def test_reconnect_that_still_reports_manual_exits_and_clears(
    hass: HomeAssistant,
) -> None:
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    old_client = FakeClient()
    coordinator._client = old_client
    coordinator.manual._drive_latch = "forward"

    coordinator._async_connection_lost()
    await hass.async_block_till_done()
    assert coordinator._reconnect_manual_cleanup
    assert not coordinator.manual.snapshot.active

    client = FakeClient()
    coordinator._client = client
    await coordinator.telemetry.session_started()
    client.writes.clear()
    manual_status = bytes([0x50, 7, 0, 1, 0, 80, 0, 45, 0, 0, 0, 0, 0, 8, 0x11, 0])
    coordinator.telemetry.handle_protocol_notification(
        None, response_frame("0701", manual_status)
    )

    await wait_for_writes(client, 1)
    assert parse_write(client.writes[0]) == ("0a01", "")
    coordinator._handle_protocol_notification(
        None, response_frame("0a01", bytes.fromhex("50000000"))
    )
    await wait_for_writes(client, 2)
    assert parse_write(client.writes[1]) == ("0701", "")
    coordinator._handle_protocol_notification(None, status_response())
    await hass.async_block_till_done()

    assert not coordinator.manual.snapshot.active
    assert not coordinator._reconnect_manual_cleanup
    assert hass.states.get("vacuum.skimmi01").state == "idle"
    await hass.config_entries.async_unload(entry.entry_id)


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


async def test_hass_stop_runs_graceful_ble_cleanup(hass: HomeAssistant) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    entry = make_entry()
    with patch.object(DolphinSkimmiCoordinator, "async_start", return_value=lambda: None):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    client = FakeClient()
    client.stop_notify = AsyncMock()
    coordinator._client = client
    coordinator._notify_subscriptions[id(client)] = {PROTOCOL_NOTIFY_CHAR, LOG_NOTIFY_CHAR}
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert coordinator._shutdown_started
    assert not coordinator.connected
    assert client.disconnect_calls == 1
    assert [call.args[0] for call in client.stop_notify.await_args_list] == [PROTOCOL_NOTIFY_CHAR, LOG_NOTIFY_CHAR]
    await coordinator.async_shutdown()
    assert client.disconnect_calls == 1


async def test_unload_removes_hass_stop_listener(hass: HomeAssistant) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    entry = make_entry()
    shutdown = AsyncMock()
    with (
        patch.object(DolphinSkimmiCoordinator, "async_start", return_value=lambda: None),
        patch.object(DolphinSkimmiCoordinator, "async_shutdown", shutdown),
    ):
        await setup_entry(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        shutdown.assert_awaited_once()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        shutdown.assert_awaited_once()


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


@pytest.mark.parametrize(
    "first_full,second_full",
    [(False, False), (False, True), (True, False), (True, True)],
)
@pytest.mark.parametrize("counter_first", [False, True])
async def test_poll_cycle_midpoint_accepts_quick_and_full_polls(
    hass: HomeAssistant, first_full: bool, second_full: bool, counter_first: bool
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_POLLING)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    start = datetime(2026, 10, 23, tzinfo=UTC)
    # Full sessions can take much longer than a quick poll. Success and attempt
    # adjacency, rather than elapsed time or LAST_QUICK_UPDATE, qualify the pair.
    for index, full in enumerate((first_full, second_full)):
        coordinator._begin_cycle_poll()
        coordinator._snapshot_waiting_for_full_update = full
        current = start + timedelta(minutes=index * 4)
        status = SystemStatus(7 if index == 0 else 2, 0, 45, 0, 0x11, 0, 70)
        info = DeviceInfoTelemetry(1, 0, 100 + index, 4)
        with (
            patch.object(coordinator.telemetry, "_wall_clock", return_value=current),
            patch.object(coordinator, "_evaluate_snapshot_connection"),
        ):
            if counter_first:
                coordinator.telemetry._accept_device_info(info)
            coordinator._handle_system_status(status)
            if not counter_first:
                coordinator.telemetry._accept_device_info(info)
            assert coordinator._completed_cycle_poll is None
            coordinator._snapshot_battery_received = True
            coordinator._complete_cycle_poll()
            if full:
                assert coordinator._completed_cycle_poll is None
                coordinator._snapshot_waiting_for_full_update = False
                coordinator._complete_cycle_poll()
        assert coordinator._completed_cycle_poll is not None
    assert coordinator.telemetry.values[SensorKey.CYCLE_COMPLETION_TIME] == (
        start + timedelta(minutes=47)
    )
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "counter,failed,program",
    [(100, False, 0x11), (102, False, 0x11), (101, True, 0x11), (101, False, 0x20)],
)
async def test_poll_cycle_midpoint_rejects_unqualified_pair(
    hass: HomeAssistant, counter: int, failed: bool, program: int
) -> None:
    entry = make_entry(mode=CONNECTION_MODE_POLLING)
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    start = datetime(2026, 10, 23, tzinfo=UTC)
    for index in range(2):
        if index == 1 and failed:
            coordinator._probe_ready = True
            with (
                patch.object(
                    coordinator,
                    "_async_ensure_connected",
                    side_effect=BleakError("failed poll"),
                ),
                patch.object(coordinator, "_schedule_poll_interval"),
                pytest.raises(BleakError, match="failed poll"),
            ):
                await coordinator._async_poll_device(Mock())
        coordinator._begin_cycle_poll()
        coordinator._snapshot_battery_received = True
        coordinator._snapshot_waiting_for_full_update = False
        with (
            patch.object(
                coordinator.telemetry,
                "_wall_clock",
                return_value=start + timedelta(minutes=index),
            ),
            patch.object(coordinator, "_evaluate_snapshot_connection"),
        ):
            coordinator._handle_system_status(
                SystemStatus(7 if index == 0 else 2, 0, 45, 0, program, 0, 70)
            )
            coordinator.telemetry._accept_device_info(
                DeviceInfoTelemetry(1, 0, 100 if index == 0 else counter, 4)
            )
    assert coordinator.telemetry.values[SensorKey.CYCLE_COMPLETION_TIME] is None
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("already_sampling", [False, True])
@pytest.mark.parametrize("mode", [CONNECTION_MODE_ADAPTIVE, CONNECTION_MODE_POLLING])
async def test_recovered_status_requests_one_full_update_before_periodic_deadline(
    hass: HomeAssistant, already_sampling: bool, mode: str,
) -> None:
    coordinator = make_coordinator(
        hass, mode=mode, full_update_interval=30,
    )
    coordinator._client = FakeClient()
    coordinator._scheduled_state_seen = True
    coordinator._scheduled_state_fresh = False
    coordinator._next_full_update_at = hass.loop.time() + 1800
    # An older log in the same connection does not excuse stale uptime.
    coordinator._adaptive_charge_log_received = True
    coordinator._snapshot_waiting_for_full_update = already_sampling
    with patch.object(coordinator, "_schedule_probe_timeout") as schedule:
        coordinator._record_scheduled_state_freshness()
        coordinator._record_scheduled_state_freshness()
        assert coordinator._snapshot_waiting_for_full_update
        if already_sampling:
            schedule.assert_not_called()
        else:
            schedule.assert_called_once_with(30.0)
            assert coordinator._full_update_pending
    await coordinator.async_shutdown()


async def test_recovered_status_reuses_full_log_already_received(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE)
    coordinator._client = FakeClient()
    coordinator._scheduled_state_seen = True
    coordinator._scheduled_state_fresh = False
    coordinator._adaptive_charge_log_received = True
    coordinator.telemetry._publish(
        SensorKey.DEVICE_UPTIME, 123.0, available=True, source="log",
        received_at=coordinator.telemetry._wall_clock(),
    )
    with patch.object(coordinator, "_schedule_probe_timeout") as schedule:
        coordinator._record_scheduled_state_freshness()
        schedule.assert_not_called()
        assert not coordinator._full_update_pending
    await coordinator.async_shutdown()


async def test_real_poll_writer_serializes_all_six_reads(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ON_DEMAND, full_update_interval=0)
    coordinator._frame_writer._serialize_reads = True
    client = FakeClient()
    events = []

    async def write(_uuid, raw, *, response):
        from custom_components.dolphin_skimmi.protocol import parse_frames
        frame = parse_frames(raw)[0][0]
        client.writes.append(raw)
        events.append(("write", frame.opcode))
        if frame.opcode == "0d00":
            reply = battery_response()
        elif frame.opcode == "0701":
            reply = status_response()
        elif frame.opcode == "1300":
            reply = response_frame("1300", bytes.fromhex(
                "5008534b494d4d493031000000000000000000000000"
                "1500140001004a0100a4002a0065000b0000"))
        elif frame.opcode == "0202":
            reply = response_frame("0202", bytes((0x50, frame.body[0], frame.body[1], 2, 0xB0, 4, 0, 0)))
        else:
            return
        events.append(("reply", frame.opcode))
        coordinator._handle_protocol_notification(None, reply)

    client.write_gatt_char = write
    with patch("custom_components.dolphin_skimmi.coordinator.establish_connection", new=AsyncMock(return_value=client)):
        await coordinator._async_ensure_connected(SimpleNamespace(device=object()))
    await hass.async_block_till_done()
    assert [kind for kind, _ in events] == ["write", "reply"] * 6
    assert [opcode for kind, opcode in events if kind == "write"] == [
        "1300", "0701", "0d00", "0202", "0202", "0202",
    ]
    await coordinator.async_shutdown()


@pytest.mark.parametrize("cycle_type", [0, 5, 8], ids=["cleaning", "pickup", "manual"])
async def test_post_activity_hold_tracks_idle_transition(
    hass: HomeAssistant, cycle_type: int,
) -> None:
    coordinator = make_coordinator(hass, mode=CONNECTION_MODE_ADAPTIVE, full_update_interval=0)
    client = FakeClient()
    coordinator._client = client
    idle = SystemStatus(7, 1, 45, 0, 0x11, 0, 80)
    active = SystemStatus(2, 1, 45, cycle_type, 0x11, 0, 80)

    coordinator._handle_system_status(idle)
    assert coordinator._post_activity_lease is None

    coordinator._handle_system_status(active)
    coordinator._handle_system_status(idle)
    first_timer = coordinator._post_activity_cancel
    assert first_timer is not None
    coordinator._handle_system_status(idle)
    assert coordinator._post_activity_cancel is first_timer
    assert coordinator.connection_reason == "post_activity"
    await coordinator._async_disconnect_snapshot(reason="test")
    assert client.is_connected

    coordinator._handle_system_status(active)
    assert coordinator._post_activity_lease is None
    coordinator._handle_system_status(idle)
    assert coordinator._post_activity_cancel is not first_timer

    coordinator._post_activity_cancel()
    coordinator._expire_post_activity_hold(coordinator.telemetry._wall_clock())
    assert coordinator._post_activity_lease is None
    coordinator._handle_system_status(idle)
    assert coordinator._post_activity_cancel is None

    coordinator._handle_system_status(active)
    coordinator._handle_system_status(idle)
    await coordinator.async_disconnect_temporarily()
    assert not client.is_connected
    assert coordinator._post_activity_lease is None
    assert coordinator._post_activity_cancel is None
    await coordinator.async_shutdown()


async def test_zero_post_activity_hold_skips_lease(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(
        hass, mode=CONNECTION_MODE_ADAPTIVE, post_activity_hold_minutes=0
    )
    coordinator._client = FakeClient()

    coordinator._handle_system_status(SystemStatus(2, 1, 45, 0, 0x11, 0, 80))
    coordinator._handle_system_status(SystemStatus(7, 1, 45, 0, 0x11, 0, 80))

    assert coordinator._post_activity_lease is None
    assert coordinator._post_activity_cancel is None
    await coordinator.async_shutdown()


@pytest.mark.parametrize("counter", [1785, 1786])
async def test_restore_cycle_completion(hass, counter):
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    entity_id = "sensor.skimmi01_cycle_completion_time"
    timestamp = "2026-12-29T08:11:19+00:00"
    mock_restore_cache(
        hass, [State(entity_id, timestamp, {"cleaning_cycle_counter": 1785})]
    )
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    engine = entry.runtime_data.telemetry
    assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] is None
    engine._accept_device_info(DeviceInfoTelemetry(1, 0, counter, 4))
    restored = engine.values[SensorKey.CYCLE_COMPLETION_TIME]
    assert (restored.isoformat() if restored else None) == (
        timestamp if counter == 1785 else None
    )
    engine._accept_device_info(DeviceInfoTelemetry(1, 0, 1787, 4))
    assert engine.cycle_completion_counter == (1785 if counter == 1785 else None)
    assert engine.values[SensorKey.CYCLE_COMPLETION_TIME] == restored
    await hass.config_entries.async_unload(entry.entry_id)
