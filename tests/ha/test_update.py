"""Firmware catalogue validation and update entity lifecycle."""

import asyncio
from unittest.mock import patch

import pytest
from test_lifecycle import make_entry, setup_entry

from custom_components.dolphin_skimmi.coordinator import DolphinSkimmiCoordinator
from custom_components.dolphin_skimmi.telemetry import SensorKey
from custom_components.dolphin_skimmi.update import (
    CATALOGUE_URL,
    DolphinSkimmiFirmwareUpdate,
    catalogue_version,
)


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"fw_type": 2},
        {"fw_type": True},
        {"fw_type": 1, "version_major": "21", "version_minor": 33},
        {"fw_type": 1, "version_major": 21, "version_minor": -1},
        {"fw_type": 1, "version_major": 21, "version_minor": True},
    ],
)
def test_invalid_catalogue(data):
    with pytest.raises(ValueError):
        catalogue_version(data)


async def test_update_entity(hass, aioclient_mock):
    entry = make_entry()
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    entity_id = "update.skimmi01_firmware"
    state = hass.states.get(entity_id)
    assert state.state == "unknown"
    assert state.attributes["latest_version"] == "21.33"
    assert state.attributes["supported_features"] == 0
    assert hass.states.get("sensor.skimmi01_software_version") is None
    coordinator = entry.runtime_data
    coordinator.telemetry._publish(
        SensorKey.SOFTWARE_VERSION,
        "21.20",
        available=True,
        source="poll",
        received_at=coordinator.telemetry._wall_clock(),
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "on"
    coordinator.telemetry._publish(
        SensorKey.SOFTWARE_VERSION,
        None,
        available=False,
        source="poll",
        received_at=coordinator.telemetry._wall_clock(),
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["installed_version"] == "21.20"
    coordinator.telemetry._publish(
        SensorKey.SOFTWARE_VERSION,
        "21.33",
        available=True,
        source="poll",
        received_at=coordinator.telemetry._wall_clock(),
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"
    aioclient_mock.clear_requests()
    aioclient_mock.get(CATALOGUE_URL, status=503)
    await (
        hass.data["update"]
        .get_entity(entity_id)
        .async_update_ha_state(force_refresh=True)
    )
    assert hass.states.get(entity_id).state == "unavailable"
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        CATALOGUE_URL, json={"fw_type": 1, "version_major": 21, "version_minor": 100}
    )
    await (
        hass.data["update"]
        .get_entity(entity_id)
        .async_update_ha_state(force_refresh=True)
    )
    assert hass.states.get(entity_id).state == "on"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_restores_installed_version_and_removes_old_sensor(hass):
    from homeassistant.core import State
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    entry = make_entry()
    mock_restore_cache(
        hass, [State("update.skimmi01_firmware", "off", {"installed_version": "21.33"})]
    )
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", "dolphin_skimmi", f"{entry.entry_id}_software_version"
    )
    with patch.object(
        DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
    ):
        await setup_entry(hass, entry)
    assert registry.async_get(old.entity_id) is None
    state = hass.states.get("update.skimmi01_firmware")
    assert state.state == "off"
    assert state.attributes["installed_version"] == "21.33"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_catalogue_does_not_block_bluetooth_and_stops_on_unload(hass):
    entry = make_entry()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_update(self):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with (
        patch.object(DolphinSkimmiFirmwareUpdate, "async_update", slow_update),
        patch.object(
            DolphinSkimmiCoordinator, "async_start", return_value=lambda: None
        ) as start,
    ):
        async with asyncio.timeout(5):
            await setup_entry(hass, entry)
            await started.wait()
            start.assert_called_once()
            assert not cancelled.is_set()
            assert await hass.config_entries.async_unload(entry.entry_id)
            await cancelled.wait()
