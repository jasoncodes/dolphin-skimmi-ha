"""Individual motor fault events reported by the robot firmware."""

import re
from typing import Any, ClassVar

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import EVENT_DEBUG_MESSAGE
from .entity import DolphinSkimmiEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the motor fault event entity."""
    async_add_entities([DolphinSkimmiMotorFaultEvent(entry)])


class DolphinSkimmiMotorFaultEvent(DolphinSkimmiEntity, EventEntity):
    """Record each detailed fault, independently of the rolling count."""

    _attr_translation_key = "motor_fault"
    _attr_event_types: ClassVar[list[str]] = ["motor_fault"]

    def __init__(self, entry: ConfigEntry[Any]) -> None:
        super().__init__(entry.runtime_data, entry, "motor_fault")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_DEBUG_MESSAGE, self._handle_message)
        )

    @callback
    def _handle_message(self, event: Event) -> None:
        if event.data.get("address") != self.coordinator.configured_address:
            return
        if event.data.get("facility") != "Detection":
            return
        match = re.fullmatch(
            r"Motor fault motor index (\d+) with fault (\d+)",
            event.data.get("message", ""),
        )
        if match is None:
            return
        self._trigger_event("motor_fault", {
            "motor_index": int(match[1]),
            "fault_code": int(match[2]),
            "firmware_timestamp_ms": event.data["firmware_timestamp_ms"],
        })
        self.async_write_ha_state()
