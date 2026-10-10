"""Binary sensors for the Dolphin Skimmi integration."""

from typing import Any, override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import DolphinSkimmiCoordinator
from .entity import DolphinSkimmiEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Dolphin Skimmi binary sensors."""
    async_add_entities([DolphinSkimmiConnectionBinarySensor(entry.runtime_data, entry)])


class DolphinSkimmiConnectionBinarySensor(DolphinSkimmiEntity, BinarySensorEntity):
    """Indicate whether the integration currently owns a BLE connection."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "connection_status"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        """Initialize the connection status sensor."""
        super().__init__(coordinator, entry, "connection_status")

    @property
    @override
    def is_on(self) -> bool:
        """Return whether the Skimmi BLE client is connected."""
        return self.coordinator.connected
