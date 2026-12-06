"""Shared entities for the Dolphin Skimmi integration."""

from typing import Any, override

from homeassistant.components.bluetooth.passive_update_coordinator import (
    PassiveBluetoothCoordinatorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .coordinator import DolphinSkimmiCoordinator


class DolphinSkimmiEntity(PassiveBluetoothCoordinatorEntity[DolphinSkimmiCoordinator]):
    """Base entity for Dolphin Skimmi devices."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
        unique_id_suffix: str,
    ) -> None:
        """Initialize a Dolphin Skimmi entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{unique_id_suffix}"
        self._attr_device_info = DeviceInfo(
            name=entry.title,
            manufacturer="Maytronics",
            model="Dolphin Skimmi",
            connections={(dr.CONNECTION_BLUETOOTH, coordinator.configured_address)},
        )

    @property
    @override
    def available(self) -> bool:
        """Keep status and control entities available while the robot is offline."""
        return True
