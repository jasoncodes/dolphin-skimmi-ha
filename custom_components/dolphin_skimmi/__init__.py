"""Dolphin Skimmi Home Assistant integration."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import DolphinSkimmiCoordinator

    DolphinSkimmiConfigEntry = ConfigEntry[DolphinSkimmiCoordinator]
else:
    DolphinSkimmiConfigEntry = Any


async def async_setup(hass: Any, config: dict[str, object]) -> bool:
    """Set up the Dolphin Skimmi integration."""
    return True


async def async_setup_entry(
    hass: Any, entry: DolphinSkimmiConfigEntry
) -> bool:
    """Set up a Dolphin Skimmi device from a config entry."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
    from homeassistant.core import Event

    from .const import (
        CONF_ADDRESS,
        CONF_CONNECTION_MODE,
        CONF_FULL_UPDATE_INTERVAL_MINUTES,
        CONF_LOG_SAMPLE_INTERVAL_MINUTES,
        CONF_POLL_INTERVAL_MINUTES,
        CONF_POST_ACTIVITY_HOLD_MINUTES,
        CONNECTION_MODE_ADAPTIVE,
        DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
        DEFAULT_POLL_INTERVAL_MINUTES,
        DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
    )
    from .coordinator import DolphinSkimmiCoordinator

    coordinator = DolphinSkimmiCoordinator(
        hass,
        config_entry_id=entry.entry_id,
        address=entry.data[CONF_ADDRESS],
        title=entry.title,
        advertised_name=entry.unique_id,
        mode=entry.options.get(
            CONF_CONNECTION_MODE, CONNECTION_MODE_ADAPTIVE
        ),
        poll_interval_minutes=entry.options.get(
            CONF_POLL_INTERVAL_MINUTES, DEFAULT_POLL_INTERVAL_MINUTES
        ),
        post_activity_hold_minutes=entry.options.get(
            CONF_POST_ACTIVITY_HOLD_MINUTES, DEFAULT_POST_ACTIVITY_HOLD_MINUTES
        ),
        full_update_interval_minutes=entry.options.get(
            CONF_FULL_UPDATE_INTERVAL_MINUTES,
            entry.options.get(
                CONF_LOG_SAMPLE_INTERVAL_MINUTES,
                DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
            ),
        ),
    )
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(
        entry,
        [
            Platform.BINARY_SENSOR,
            Platform.BUTTON,
            Platform.EVENT,
            Platform.NUMBER,
            Platform.SENSOR,
            Platform.UPDATE,
            Platform.VACUUM,
        ],
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(coordinator.async_start())
    entry.async_on_unload(coordinator.async_shutdown)

    async def async_stop(_event: Event) -> None:
        """Release the BLE session while Home Assistant is stopping."""
        nonlocal cancel_stop
        cancel_stop = None
        await coordinator.async_shutdown()

    def cancel_stop_listener() -> None:
        """Remove the stop listener only if its one-shot event has not fired."""
        nonlocal cancel_stop
        if cancel_stop is not None:
            cancel_stop()
            cancel_stop = None

    cancel_stop = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, async_stop)
    entry.async_on_unload(cancel_stop_listener)
    return True


async def _async_update_listener(
    hass: Any, entry: DolphinSkimmiConfigEntry
) -> None:
    """Reload the entry after its connection options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: Any, entry: DolphinSkimmiConfigEntry
) -> bool:
    """Unload a Dolphin Skimmi device."""
    from homeassistant.const import Platform

    return await hass.config_entries.async_unload_platforms(
        entry,
        [
            Platform.BINARY_SENSOR,
            Platform.BUTTON,
            Platform.EVENT,
            Platform.NUMBER,
            Platform.SENSOR,
            Platform.UPDATE,
            Platform.VACUUM,
        ],
    )
