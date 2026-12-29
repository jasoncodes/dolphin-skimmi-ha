"""Vacuum entity and typed manual actions for Dolphin Skimmi."""

from typing import Any, override

import voluptuous as vol
from homeassistant.components.vacuum import StateVacuumEntity
from homeassistant.components.vacuum.const import VacuumActivity, VacuumEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import DolphinSkimmiCoordinator
from .entity import DolphinSkimmiEntity
from .manual_control import MAX_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS

TIMEOUT_SCHEMA = vol.All(
    vol.Coerce(float),
    vol.Range(min=MIN_TIMEOUT_SECONDS, max=MAX_TIMEOUT_SECONDS),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Skimmi vacuum and its entity-targeted control actions."""
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "manual_control",
        {
            vol.Required("channel"): vol.In(["drive", "front"]),
            vol.Required("direction"): cv.string,
            vol.Optional("latch", default=False): cv.boolean,
            vol.Optional("timeout"): TIMEOUT_SCHEMA,
        },
        "async_manual_control",
    )
    platform.async_register_entity_service(
        "manual_control_raw",
        {
            vol.Required("right_speed"): vol.All(
                vol.Coerce(int), vol.Range(min=-128, max=127)
            ),
            vol.Required("left_speed"): vol.All(
                vol.Coerce(int), vol.Range(min=-128, max=127)
            ),
            vol.Required("front_speed"): vol.All(
                vol.Coerce(int), vol.Range(min=-128, max=127)
            ),
            vol.Required("timeout"): TIMEOUT_SCHEMA,
        },
        "async_manual_control_raw",
    )
    platform.async_register_entity_service(
        "pickup_control",
        {vol.Required("action"): vol.In(["spin", "come_over", "stop"])},
        "async_pickup_control",
    )
    async_add_entities([DolphinSkimmiVacuum(entry.runtime_data, entry)])


class DolphinSkimmiVacuum(DolphinSkimmiEntity, StateVacuumEntity):
    """Represent the Skimmi's observed activity and supported controls."""

    _attr_name = None
    _attr_icon = "mdi:robot-vacuum"
    _attr_supported_features = (
        VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
    )

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        super().__init__(coordinator, entry, "vacuum")

    @property
    @override
    def available(self) -> bool:
        return (
            self.coordinator.controls_available
            and self.coordinator.live_state_available
        )

    @property
    @override
    def activity(self) -> VacuumActivity | None:
        status = self.coordinator.last_system_status
        if status is None:
            return None
        if status.operating_mode in {"idle", "manual", "pickup"}:
            # Manual drive and pickup are control contexts, not automatic
            # cleaning cycles. Reporting them as idle keeps the standard Start
            # action available so it can transition to an automatic cycle.
            return VacuumActivity.IDLE
        if status.operating_mode == "cleaning":
            return VacuumActivity.CLEANING
        return None

    @override
    async def async_start(self) -> None:
        await self.coordinator.async_start_cleaning()

    @override
    async def async_stop(self, **kwargs: Any) -> None:
        await self.coordinator.async_stop_cleaning()

    @override
    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Run the Come Over pickup action."""
        await self.async_pickup_control(action="come_over")

    async def async_manual_control(
        self,
        channel: str,
        direction: str,
        latch: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Handle the typed high-level manual entity action."""
        await self.coordinator.async_manual_control(
            channel=channel,
            direction=direction,
            latch=latch,
            timeout=timeout,
        )

    async def async_manual_control_raw(
        self,
        right_speed: int,
        left_speed: int,
        front_speed: int,
        timeout: float,
    ) -> None:
        """Handle the exact bounded raw motor entity action."""
        await self.coordinator.async_manual_control_raw(
            right_speed=right_speed,
            left_speed=left_speed,
            front_speed=front_speed,
            timeout=timeout,
        )

    async def async_pickup_control(self, action: str) -> None:
        """Handle one semantic pickup entity action."""
        await self.coordinator.async_pickup_control(action=action)
