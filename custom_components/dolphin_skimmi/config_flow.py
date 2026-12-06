"""Config flow for Dolphin Skimmi."""

from typing import Any, override

import voluptuous as vol
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CONNECTION_MODE,
    CONF_FULL_UPDATE_INTERVAL_MINUTES,
    CONF_LOG_SAMPLE_INTERVAL_MINUTES,
    CONF_POLL_INTERVAL_MINUTES,
    CONF_POST_ACTIVITY_HOLD_MINUTES,
    CONNECTION_MODE_ADAPTIVE,
    CONNECTION_MODES,
    DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
    DISPLAY_NAME,
    DOMAIN,
    NUS_SERVICE_UUID,
)
from .protocol import is_skimmi_manufacturer_data


class DolphinSkimmiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle provisioning of a Dolphin Skimmi over Bluetooth."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> "DolphinSkimmiOptionsFlow":
        """Return the connection-mode options flow."""
        return DolphinSkimmiOptionsFlow(config_entry)

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manually started provisioning from discovered devices."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            discovery_info = self._discovered_devices[address]
            await self.async_set_unique_id(
                _unique_id(discovery_info), raise_on_progress=False
            )
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=discovery_info.name or DISPLAY_NAME,
                data={CONF_ADDRESS: address},
            )

        await bluetooth.async_request_active_scan(self.hass)
        current_ids = self._async_current_ids(include_ignore=False)
        for discovery_info in async_discovered_service_info(self.hass):
            address = discovery_info.address
            if (
                address in current_ids
                or _unique_id(discovery_info) in current_ids
                or address in self._discovered_devices
                or not _is_skimmi(discovery_info)
            ):
                continue
            self._discovered_devices[address] = discovery_info

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {
                            address: f"{info.name or DISPLAY_NAME} ({address})"
                            for address, info in self._discovered_devices.items()
                        }
                    )
                }
            ),
        )


class DolphinSkimmiOptionsFlow(OptionsFlow):
    """Configure the Bluetooth connection policy."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry

    @override
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure connection ownership and idle polling."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CONNECTION_MODE,
                        default=self._config_entry.options.get(
                            CONF_CONNECTION_MODE,
                            CONNECTION_MODE_ADAPTIVE,
                        )
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(CONNECTION_MODES),
                            translation_key="connection_mode",
                        )
                    ),
                    vol.Required(
                        CONF_POLL_INTERVAL_MINUTES,
                        default=self._config_entry.options.get(
                            CONF_POLL_INTERVAL_MINUTES,
                            DEFAULT_POLL_INTERVAL_MINUTES,
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
                    vol.Required(
                        CONF_POST_ACTIVITY_HOLD_MINUTES,
                        default=self._config_entry.options.get(
                            CONF_POST_ACTIVITY_HOLD_MINUTES,
                            DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
                    vol.Required(
                        CONF_FULL_UPDATE_INTERVAL_MINUTES,
                        default=self._config_entry.options.get(
                            CONF_FULL_UPDATE_INTERVAL_MINUTES,
                            self._config_entry.options.get(
                                CONF_LOG_SAMPLE_INTERVAL_MINUTES,
                                DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
                            ),
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
                }
            ),
        )


def _is_skimmi(discovery_info: BluetoothServiceInfoBleak) -> bool:
    """Return whether a discovery record looks like a Skimmi."""
    return is_skimmi_manufacturer_data(discovery_info.manufacturer_data) and (
        NUS_SERVICE_UUID in {uuid.lower() for uuid in discovery_info.service_uuids}
    )


def _unique_id(discovery_info: BluetoothServiceInfoBleak) -> str:
    """Return the stable device identity advertised by the Skimmi."""
    return discovery_info.name or discovery_info.address
