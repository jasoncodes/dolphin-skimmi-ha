"""Motor fault events preserve repeated occurrences and device isolation."""

from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.dolphin_skimmi.event import DolphinSkimmiMotorFaultEvent


def test_motor_fault_event_filters_and_preserves_repeated_faults() -> None:
    coordinator = SimpleNamespace(
        configured_address="AA:BB:CC:DD:EE:FF",
        address="AA:BB:CC:DD:EE:01",
    )
    entry = SimpleNamespace(runtime_data=coordinator, entry_id="test", title="Skimmi")
    entity = DolphinSkimmiMotorFaultEvent(entry)
    entity._trigger_event = Mock()
    entity.async_write_ha_state = Mock()
    data = {
        "address": coordinator.configured_address,
        "facility": "Detection",
        "message": "Motor fault motor index 0 with fault 7",
        "firmware_timestamp_ms": 1234,
    }
    for change in [{"address": "other"}, {"facility": "Scan"}, {"message": "Motors Rescue Motion Completed 0 Step"}]:
        entity._handle_message(SimpleNamespace(data={**data, **change}))
    entity._trigger_event.assert_not_called()
    for timestamp in [1234, 1235]:
        entity._handle_message(SimpleNamespace(data={**data, "firmware_timestamp_ms": timestamp}))
    assert entity._trigger_event.call_count == 2
    entity._trigger_event.assert_called_with("motor_fault", {
        "motor_index": 0, "fault_code": 7, "firmware_timestamp_ms": 1235,
    })
    assert entity.async_write_ha_state.call_count == 2
