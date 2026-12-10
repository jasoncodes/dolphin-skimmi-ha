"""Firmware availability from the shared Skimmi catalogue."""

import asyncio
import logging
from datetime import timedelta
from typing import Any, override

from aiohttp import ClientError
from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import DolphinSkimmiCoordinator
from .entity import DolphinSkimmiEntity
from .telemetry import SensorKey

CATALOGUE_URL = "https://updatefw.s3.eu-west-1.amazonaws.com/POP/64/SM/ota.json"
SCAN_INTERVAL = timedelta(hours=6)
PARALLEL_UPDATES = 1
_LOGGER = logging.getLogger(__name__)


def catalogue_version(data: Any) -> str:
    """Validate the component and integer version fields before comparison."""
    if (
        not isinstance(data, dict)
        or type(data.get("fw_type")) is not int
        or data["fw_type"] != 1
    ):
        raise ValueError("Unexpected firmware component")
    major, minor = data.get("version_major"), data.get("version_minor")
    if any(
        type(value) is not int or not 0 <= value <= 65535 for value in (major, minor)
    ):
        raise ValueError("Invalid firmware version")
    return f"{major}.{minor:02d}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up firmware availability without delaying Bluetooth setup."""
    async_add_entities([DolphinSkimmiFirmwareUpdate(entry.runtime_data, entry)])


class DolphinSkimmiFirmwareUpdate(DolphinSkimmiEntity, UpdateEntity):
    """Report firmware availability; installation uses the Maytronics app."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_icon = "mdi:chip"
    _attr_translation_key = "firmware"
    _attr_release_summary = "Install firmware updates using the Maytronics app."

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        super().__init__(coordinator, entry, "software_version")
        self._catalogue_available = False

    @property
    @override
    def entity_picture(self) -> str | None:
        """Use the firmware icon instead of an unavailable integration brand."""
        return None

    @property
    @override
    def should_poll(self) -> bool:
        return True

    @property
    @override
    def available(self) -> bool:
        return self._catalogue_available

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (state := await self.async_get_last_state()) is not None:
            self._attr_installed_version = state.attributes.get("installed_version")
        self._read_installed_version()
        refresh = self.hass.async_create_background_task(
            self.async_update_ha_state(force_refresh=True),
            f"Check firmware for {self.entity_id}",
        )
        self.async_on_remove(refresh.cancel)

    @callback
    def _read_installed_version(self) -> None:
        if (
            version := self.coordinator.telemetry.values.get(SensorKey.SOFTWARE_VERSION)
        ) is not None:
            self._attr_installed_version = version

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        self._read_installed_version()
        super()._handle_coordinator_update()

    @override
    async def async_update(self) -> None:
        try:
            async with asyncio.timeout(15):
                async with async_get_clientsession(self.hass).get(
                    CATALOGUE_URL
                ) as response:
                    response.raise_for_status()
                    version = catalogue_version(await response.json())
        except (ClientError, TimeoutError, ValueError) as err:
            if self._catalogue_available:
                _LOGGER.warning("Unable to check Skimmi firmware: %s", err)
            self._catalogue_available = False
            return
        self._attr_latest_version = version
        self._catalogue_available = True

    @override
    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Compare numeric components, including versions such as 21.100."""
        return tuple(map(int, latest_version.split("."))) > tuple(
            map(int, installed_version.split("."))
        )
