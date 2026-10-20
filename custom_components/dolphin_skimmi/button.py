"""Buttons for the Dolphin Skimmi integration."""

from typing import Any, ClassVar, override

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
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
    """Set up Dolphin Skimmi buttons."""
    async_add_entities(
        [
            DolphinSkimmiTemporaryConnectButton(entry.runtime_data, entry),
            DolphinSkimmiTemporaryDisconnectButton(entry.runtime_data, entry),
            DolphinSkimmiQuickUpdateButton(entry.runtime_data, entry),
            DolphinSkimmiFullUpdateButton(entry.runtime_data, entry),
            DolphinSkimmiRebootButton(entry.runtime_data, entry),
            DolphinSkimmiStartButton(entry.runtime_data, entry, "eco"),
            DolphinSkimmiStartButton(entry.runtime_data, entry, "edge_free"),
            DolphinSkimmiStartButton(entry.runtime_data, entry, "edge"),
            DolphinSkimmiStartButton(entry.runtime_data, entry, "leaves"),
            DolphinSkimmiStopButton(entry.runtime_data, entry),
            DolphinSkimmiPickupButton(entry.runtime_data, entry, "stop"),
            DolphinSkimmiPickupButton(entry.runtime_data, entry, "come_over"),
            DolphinSkimmiPickupButton(entry.runtime_data, entry, "spin"),
        ]
    )


class DolphinSkimmiRebootButton(DolphinSkimmiEntity, ButtonEntity):
    """Restart the robot over BLE."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_icon = "mdi:restart"
    _attr_translation_key = "reboot"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        super().__init__(coordinator, entry, "reboot")

    @property
    @override
    def available(self) -> bool:
        return self.coordinator.controls_available

    @override
    async def async_press(self) -> None:
        await self.coordinator.async_reboot()


class DolphinSkimmiPickupButton(DolphinSkimmiEntity, ButtonEntity):
    """Run one semantic pickup action."""

    _attr_icons: ClassVar[dict[str, str]] = {
        "spin": "mdi:rotate-right",
        "come_over": "mdi:home-import-outline",
        "stop": "mdi:stop-circle-outline",
    }

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
        action: str,
    ) -> None:
        """Initialize a pickup action button."""
        super().__init__(coordinator, entry, f"pickup_{action}")
        self._action = action
        self._attr_translation_key = f"pickup_{action}"
        self._attr_icon = self._attr_icons[action]

    @property
    @override
    def available(self) -> bool:
        """Offer pickup controls whenever robot controls are enabled."""
        return self.coordinator.controls_available

    @override
    async def async_press(self) -> None:
        """Run the selected pickup action through the shared safety logic."""
        await self.coordinator.async_pickup_control(action=self._action)


class DolphinSkimmiStartButton(DolphinSkimmiEntity, ButtonEntity):
    """Start one automatic cleaning mode immediately."""

    _attr_icon = "mdi:play-circle-outline"

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
        program: str,
    ) -> None:
        """Initialize a start-mode button."""
        super().__init__(coordinator, entry, f"start_{program}")
        self._program = program
        self._attr_translation_key = f"start_{program}"

    @property
    @override
    def available(self) -> bool:
        """Offer start controls whenever robot controls are enabled."""
        return self.coordinator.controls_available

    @override
    async def async_press(self) -> None:
        """Start this automatic cleaning mode."""
        await self.coordinator.async_start_program(self._program)


class DolphinSkimmiStopButton(DolphinSkimmiEntity, ButtonEntity):
    """Stop the current cleaning cycle or control activity."""

    _attr_icon = "mdi:stop-circle-outline"
    _attr_translation_key = "stop"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        """Initialize the stop button."""
        super().__init__(coordinator, entry, "stop")

    @property
    @override
    def available(self) -> bool:
        """Offer the stop control whenever robot controls are enabled."""
        return self.coordinator.controls_available

    @override
    async def async_press(self) -> None:
        """Stop the current cleaning cycle or control activity."""
        await self.coordinator.async_stop_cleaning()


class DolphinSkimmiTemporaryConnectButton(DolphinSkimmiEntity, ButtonEntity):
    """Hold a short connection open for ten minutes."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:bluetooth-connect"
    _attr_translation_key = "stay_connected_override"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        """Initialize the stay-connected override button."""
        super().__init__(coordinator, entry, "stay_connected_override")

    @property
    @override
    def available(self) -> bool:
        """Offer the override in every short connection mode."""
        return self.coordinator.stay_connected_override_available

    @override
    async def async_press(self) -> None:
        """Connect if needed, then hold the BLE session for ten minutes."""
        await self.coordinator.async_stay_connected_override()


class DolphinSkimmiTemporaryDisconnectButton(DolphinSkimmiEntity, ButtonEntity):
    """Release BLE for thirty seconds."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:bluetooth-off"
    _attr_translation_key = "temporary_disconnect"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        """Initialize the temporary disconnect button."""
        super().__init__(coordinator, entry, "temporary_disconnect")

    @property
    @override
    def available(self) -> bool:
        """Offer a transport release while the connection is being held."""
        return self.coordinator.temporary_disconnect_available

    @override
    async def async_press(self) -> None:
        """Release BLE for thirty seconds."""
        await self.coordinator.async_disconnect_temporarily()


class DolphinSkimmiQuickUpdateButton(DolphinSkimmiEntity, ButtonEntity):
    """Request an immediate battery and status snapshot."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:refresh"
    _attr_translation_key = "quick_update"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        # Keep the unique ID suffix stable for existing Home Assistant entries.
        super().__init__(coordinator, entry, "refresh")

    @property
    @override
    def available(self) -> bool:
        return self.coordinator.quick_update_available

    @override
    async def async_press(self) -> None:
        await self.coordinator.async_quick_update()


class DolphinSkimmiFullUpdateButton(DolphinSkimmiEntity, ButtonEntity):
    """Request an immediate full telemetry update."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:format-list-bulleted"
    _attr_translation_key = "full_update"

    def __init__(
        self, coordinator: DolphinSkimmiCoordinator, entry: ConfigEntry[Any]
    ) -> None:
        # Keep the unique ID suffix stable for existing Home Assistant entries.
        super().__init__(coordinator, entry, "log_update")

    @property
    @override
    def available(self) -> bool:
        return self.coordinator.full_update_available

    @override
    async def async_press(self) -> None:
        await self.coordinator.async_full_update()
