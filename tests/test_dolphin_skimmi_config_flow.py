import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dolphin_skimmi.config_flow import (
    DolphinSkimmiConfigFlow,
    DolphinSkimmiOptionsFlow,
    _is_skimmi,
    _unique_id,
)
from custom_components.dolphin_skimmi.const import (
    CONF_ADDRESS,
    CONF_CONNECTION_MODE,
    CONF_FULL_UPDATE_INTERVAL_MINUTES,
    CONF_LOG_SAMPLE_INTERVAL_MINUTES,
    CONF_POLL_INTERVAL_MINUTES,
    CONF_POST_ACTIVITY_HOLD_MINUTES,
    CONNECTION_MODE_ADAPTIVE,
    CONNECTION_MODE_STAY_CONNECTED,
    DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
    DOMAIN,
    MANUFACTURER_ID,
    NUS_SERVICE_UUID,
)


def _discovery_info(**kwargs: object) -> SimpleNamespace:
    values = {
        "address": "02:11:22:33:44:55",
        "name": "SKIMMI01",
        "manufacturer_data": {MANUFACTURER_ID: bytes.fromhex("641400123456")},
        "service_uuids": [NUS_SERVICE_UUID],
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def test_is_skimmi_requires_company_and_advertisement_type() -> None:
    assert _is_skimmi(_discovery_info())
    assert not _is_skimmi(
        _discovery_info(manufacturer_data={MANUFACTURER_ID: bytes.fromhex("651400")})
    )
    assert not _is_skimmi(
        _discovery_info(manufacturer_data={0x004C: bytes.fromhex("641400")})
    )


def test_is_skimmi_does_not_require_advertised_name() -> None:
    assert _is_skimmi(_discovery_info(name=None))


def test_unique_id_uses_advertised_name_over_rotating_address() -> None:
    first = _discovery_info(address="02:11:22:33:44:66")
    second = _discovery_info(address="02:11:22:33:44:55")

    assert _unique_id(first) == "SKIMMI01"
    assert _unique_id(first) == _unique_id(second)


@pytest.mark.parametrize("configured_id", ["SKIMMI01", "02:11:22:33:44:55"])
async def test_discovery_excludes_configured_name_or_address(configured_id):
    flow = DolphinSkimmiConfigFlow()
    flow.hass = SimpleNamespace()
    module = "custom_components.dolphin_skimmi.config_flow"
    with (
        patch.object(flow, "_async_current_ids", return_value={configured_id}),
        patch(f"{module}.bluetooth.async_request_active_scan", new=AsyncMock()),
        patch(f"{module}.async_discovered_service_info", return_value=[_discovery_info()]),
    ):
        result = await flow.async_step_user()
    assert result["type"] == "abort"
    assert result["reason"] == "no_devices_found"


def test_options_flow_defaults_to_adaptive_and_saves_options() -> None:
    async def run() -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="SKIMMI01",
            data={CONF_ADDRESS: "02:11:22:33:44:55"},
        )
        flow = DolphinSkimmiOptionsFlow(entry)

        form = await flow.async_step_init()
        assert form["type"] == "form"
        assert form["data_schema"]({}) == {
            CONF_CONNECTION_MODE: CONNECTION_MODE_ADAPTIVE,
            CONF_POLL_INTERVAL_MINUTES: DEFAULT_POLL_INTERVAL_MINUTES,
            CONF_FULL_UPDATE_INTERVAL_MINUTES: DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
            CONF_POST_ACTIVITY_HOLD_MINUTES: DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
        }

        result = await flow.async_step_init(
            {
                CONF_CONNECTION_MODE: CONNECTION_MODE_STAY_CONNECTED,
                CONF_POLL_INTERVAL_MINUTES: 5,
                CONF_FULL_UPDATE_INTERVAL_MINUTES: 0,
                CONF_POST_ACTIVITY_HOLD_MINUTES: 0,
            }
        )
        assert result["type"] == "create_entry"
        assert result["data"] == {
            CONF_CONNECTION_MODE: CONNECTION_MODE_STAY_CONNECTED,
            CONF_POLL_INTERVAL_MINUTES: 5,
            CONF_FULL_UPDATE_INTERVAL_MINUTES: 0,
            CONF_POST_ACTIVITY_HOLD_MINUTES: 0,
        }

    asyncio.run(run())


def test_options_flow_uses_existing_options_as_defaults() -> None:
    async def run() -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="SKIMMI01",
            data={CONF_ADDRESS: "02:11:22:33:44:55"},
            options={
                CONF_CONNECTION_MODE: CONNECTION_MODE_STAY_CONNECTED,
                CONF_POLL_INTERVAL_MINUTES: 1,
                CONF_LOG_SAMPLE_INTERVAL_MINUTES: 60,
                CONF_POST_ACTIVITY_HOLD_MINUTES: 2,
            },
        )
        form = await DolphinSkimmiOptionsFlow(entry).async_step_init()
        assert form["data_schema"]({}) == {
            CONF_CONNECTION_MODE: CONNECTION_MODE_STAY_CONNECTED,
            CONF_POLL_INTERVAL_MINUTES: 1,
            CONF_FULL_UPDATE_INTERVAL_MINUTES: 60,
            CONF_POST_ACTIVITY_HOLD_MINUTES: 2,
        }

    asyncio.run(run())


def test_options_flow_requires_poll_interval_of_at_least_one_minute() -> None:
    async def run() -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="SKIMMI01",
            data={CONF_ADDRESS: "02:11:22:33:44:55"},
        )
        form = await DolphinSkimmiOptionsFlow(entry).async_step_init()
        with pytest.raises(vol.Invalid):
            form["data_schema"](
                {
                    CONF_CONNECTION_MODE: CONNECTION_MODE_ADAPTIVE,
                    CONF_POLL_INTERVAL_MINUTES: 0,
                    CONF_FULL_UPDATE_INTERVAL_MINUTES: 30,
                }
            )

    asyncio.run(run())


def test_options_flow_allows_disabling_full_updates() -> None:
    async def run() -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="SKIMMI01",
            data={CONF_ADDRESS: "02:11:22:33:44:55"},
        )
        form = await DolphinSkimmiOptionsFlow(entry).async_step_init()
        assert form["data_schema"](
            {
                CONF_CONNECTION_MODE: CONNECTION_MODE_ADAPTIVE,
                CONF_POLL_INTERVAL_MINUTES: 1,
                CONF_FULL_UPDATE_INTERVAL_MINUTES: 0,
            }
        )[CONF_FULL_UPDATE_INTERVAL_MINUTES] == 0

    asyncio.run(run())
