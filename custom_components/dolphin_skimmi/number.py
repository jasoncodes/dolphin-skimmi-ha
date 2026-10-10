"""Immediately writable configuration numbers for the Dolphin Skimmi."""

from typing import Any, ClassVar, override

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .configuration import (
    CONFIGURATION_SETTINGS,
    ECO_CLEANING_DURATION,
    ECO_DAYTIME_DELAY,
    ECO_NIGHTTIME_DELAY,
    MAX_WHOLE_MINUTES,
)
from .coordinator import DolphinSkimmiCoordinator
from .entity import DolphinSkimmiEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the three robot configuration number entities."""
    coordinator: DolphinSkimmiCoordinator = entry.runtime_data
    async_add_entities(
        [
            DolphinSkimmiConfigurationNumber(
                coordinator, entry, setting.key, setting.minimum_minutes
            )
            for setting in CONFIGURATION_SETTINGS
        ]
    )


class DolphinSkimmiConfigurationNumber(DolphinSkimmiEntity, NumberEntity):
    """Represent one immediately writable unsigned-second setting."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_step = 1

    _ICONS_BY_KEY: ClassVar[dict[str, str]] = {
        ECO_CLEANING_DURATION: "mdi:timer",
        ECO_DAYTIME_DELAY: "mdi:weather-sunny",
        ECO_NIGHTTIME_DELAY: "mdi:weather-night",
    }

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
        key: str,
        minimum_minutes: int,
    ) -> None:
        """Initialize a configuration number entity."""
        super().__init__(coordinator, entry, key)
        self._key = key
        self._attr_translation_key = key
        self._attr_icon = self._ICONS_BY_KEY[key]
        self._attr_native_min_value = minimum_minutes
        # A device readback can contain seconds that are not a whole minute.
        self._attr_native_max_value = MAX_WHOLE_MINUTES + (15 / 60)

    @property
    @override
    def available(self) -> bool:
        """Allow initial writes and require valid readbacks after one exists."""
        return self.coordinator.configuration_available(self._key)

    @property
    @override
    def native_value(self) -> float | None:
        """Return the exact seconds readback converted to minutes."""
        return self.coordinator.configuration_value(self._key)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Expose the exact wire value alongside its minute representation."""
        seconds = self.coordinator.configuration_seconds(self._key)
        return None if seconds is None else {"device_value_seconds": seconds}

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Write the requested whole-minute value and verify its readback."""
        await self.coordinator.async_set_configuration(self._key, value)
