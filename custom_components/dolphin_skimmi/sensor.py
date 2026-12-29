"""Telemetry sensors for the Dolphin Skimmi integration."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .coordinator import DolphinSkimmiCoordinator
from .entity import DolphinSkimmiEntity
from .sensor_metadata import SENSOR_TRANSLATION_KEYS
from .telemetry import SensorKey

_SENSOR_DEFINITIONS: tuple[tuple[str, str, SensorDeviceClass | None, str | None], ...] = (
    (SensorKey.BATTERY_VOLTAGE, SENSOR_TRANSLATION_KEYS[SensorKey.BATTERY_VOLTAGE], SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
    (SensorKey.CONSUMPTION_CURRENT, SENSOR_TRANSLATION_KEYS[SensorKey.CONSUMPTION_CURRENT], SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE),
    (SensorKey.BATTERY_TEMPERATURE, SENSOR_TRANSLATION_KEYS[SensorKey.BATTERY_TEMPERATURE], SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    (SensorKey.BATTERY_SOC, SENSOR_TRANSLATION_KEYS[SensorKey.BATTERY_SOC], SensorDeviceClass.BATTERY, PERCENTAGE),
    (SensorKey.PV_VOLTAGE, SENSOR_TRANSLATION_KEYS[SensorKey.PV_VOLTAGE], SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
    (SensorKey.CHARGE_CURRENT, SENSOR_TRANSLATION_KEYS[SensorKey.CHARGE_CURRENT], SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE),
    (
        SensorKey.DEVICE_UPTIME,
        SENSOR_TRANSLATION_KEYS[SensorKey.DEVICE_UPTIME],
        SensorDeviceClass.DURATION,
        UnitOfTime.SECONDS,
    ),
    (SensorKey.OPERATING_STATE, SENSOR_TRANSLATION_KEYS[SensorKey.OPERATING_STATE], None, None),
    (SensorKey.OPERATING_MODE, SENSOR_TRANSLATION_KEYS[SensorKey.OPERATING_MODE], None, None),
    (SensorKey.CHARGE_SOURCE, SENSOR_TRANSLATION_KEYS[SensorKey.CHARGE_SOURCE], None, None),
    (SensorKey.CYCLE_DURATION, SENSOR_TRANSLATION_KEYS[SensorKey.CYCLE_DURATION], SensorDeviceClass.DURATION, UnitOfTime.MINUTES),
    (SensorKey.CYCLE_COMPLETION_TIME, SENSOR_TRANSLATION_KEYS[SensorKey.CYCLE_COMPLETION_TIME], SensorDeviceClass.TIMESTAMP, None),
    (SensorKey.LAST_QUICK_UPDATE, SENSOR_TRANSLATION_KEYS[SensorKey.LAST_QUICK_UPDATE], SensorDeviceClass.TIMESTAMP, None),
    (SensorKey.LAST_FULL_UPDATE, SENSOR_TRANSLATION_KEYS[SensorKey.LAST_FULL_UPDATE], SensorDeviceClass.TIMESTAMP, None),
    (SensorKey.CLEANING_PROGRAM, SENSOR_TRANSLATION_KEYS[SensorKey.CLEANING_PROGRAM], None, None),
    (SensorKey.ERROR_CODE, SENSOR_TRANSLATION_KEYS[SensorKey.ERROR_CODE], None, None),
    (SensorKey.PCB_OPERATING_HOURS, SENSOR_TRANSLATION_KEYS[SensorKey.PCB_OPERATING_HOURS], None, UnitOfTime.HOURS),
    (SensorKey.CLEANING_CYCLE_COUNTER, SENSOR_TRANSLATION_KEYS[SensorKey.CLEANING_CYCLE_COUNTER], None, None),
    (SensorKey.CHARGING_COUNTER, SENSOR_TRANSLATION_KEYS[SensorKey.CHARGING_COUNTER], None, None),
    (SensorKey.MOTOR_FAULT_RATE, SENSOR_TRANSLATION_KEYS[SensorKey.MOTOR_FAULT_RATE], None, None),
)
_SENSOR_UNIQUE_ID_SUFFIXES = {
    SensorKey.LAST_QUICK_UPDATE: "last_update",
    SensorKey.LAST_FULL_UPDATE: "last_log_update",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up all shared telemetry sensors."""
    coordinator: DolphinSkimmiCoordinator = entry.runtime_data
    registry = er.async_get(hass)
    old_entity_id = registry.async_get_entity_id(
        "sensor", "dolphin_skimmi", f"{entry.entry_id}_software_version"
    )
    if old_entity_id is not None:
        registry.async_remove(old_entity_id)
    async_add_entities(
        [
            (
                DolphinSkimmiCycleCompletionSensor
                if key == SensorKey.CYCLE_COMPLETION_TIME
                else DolphinSkimmiTelemetrySensor
            )(
                coordinator,
                entry,
                key,
                translation_key,
                device_class,
                unit,
                unique_id_suffix=_SENSOR_UNIQUE_ID_SUFFIXES.get(key, key),
            )
            for key, translation_key, device_class, unit in _SENSOR_DEFINITIONS
        ]
        + [
            DolphinSkimmiConnectionReasonSensor(coordinator, entry),
            DolphinSkimmiChargeCurrentDiagnosticSensor(coordinator, entry),
            DolphinSkimmiAdvertisementRssiSensor(coordinator, entry),
            DolphinSkimmiCommandSensor(coordinator, entry, "drive"),
            DolphinSkimmiCommandSensor(coordinator, entry, "front"),
        ]
    )


class DolphinSkimmiConnectionReasonSensor(DolphinSkimmiEntity, SensorEntity):
    """Expose the highest-priority active connection assertion."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "connection_reason"

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
    ) -> None:
        """Initialize the connection reason sensor."""
        super().__init__(coordinator, entry, "connection_reason")

    @property
    @override
    def native_value(self) -> StateType:
        """Return the highest-priority connection reason."""
        return self.coordinator.connection_reason


class DolphinSkimmiTelemetrySensor(DolphinSkimmiEntity, SensorEntity):
    """Expose one value maintained by the shared telemetry engine."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
        key: str,
        translation_key: str,
        device_class: SensorDeviceClass | None,
        unit: str | None,
        unique_id_suffix: str,
    ) -> None:
        """Initialize a telemetry sensor."""
        super().__init__(coordinator, entry, unique_id_suffix)
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        if (
            device_class is not None and device_class != SensorDeviceClass.TIMESTAMP
        ) or key in {
            SensorKey.PCB_OPERATING_HOURS,
            SensorKey.CLEANING_CYCLE_COUNTER,
            SensorKey.CHARGING_COUNTER,
        }:
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if key in {
            SensorKey.BATTERY_VOLTAGE,
            SensorKey.CONSUMPTION_CURRENT,
            SensorKey.BATTERY_TEMPERATURE,
            SensorKey.PV_VOLTAGE,
            SensorKey.CHARGE_CURRENT,
        }:
            self._attr_suggested_display_precision = 3 if key != SensorKey.BATTERY_TEMPERATURE else 1
        elif key in {SensorKey.BATTERY_SOC, SensorKey.CYCLE_DURATION}:
            self._attr_suggested_display_precision = 0
        elif key == SensorKey.DEVICE_UPTIME:
            self._attr_suggested_display_precision = 3
        elif key == SensorKey.PCB_OPERATING_HOURS:
            self._attr_suggested_display_precision = 2
        if key in {
            SensorKey.DEVICE_UPTIME,
            SensorKey.ERROR_CODE,
            SensorKey.LAST_QUICK_UPDATE,
            SensorKey.LAST_FULL_UPDATE,
            SensorKey.PCB_OPERATING_HOURS,
            SensorKey.CLEANING_CYCLE_COUNTER,
            SensorKey.CHARGING_COUNTER,
        }:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if key == SensorKey.MOTOR_FAULT_RATE:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    @override
    def available(self) -> bool:
        """Require an active BLE session and fresh supporting telemetry."""
        return self.coordinator.telemetry_available(self._key)

    @property
    @override
    def native_value(self) -> StateType:
        """Return the native value, including ``None`` for healthy unknown data."""
        return self.coordinator.telemetry_value(self._key)


class DolphinSkimmiCycleCompletionSensor(DolphinSkimmiTelemetrySensor, RestoreEntity):
    """Restore a completion timestamp only after checking the robot's counter."""

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        state = await self.async_get_last_state()
        if state is None:
            return
        counter = state.attributes.get("cleaning_cycle_counter")
        completion = dt_util.parse_datetime(state.state)
        if type(counter) is int and completion is not None and completion.tzinfo is not None:
            self.coordinator.telemetry.restore_cycle_completion(completion, counter)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        counter = self.coordinator.telemetry.cycle_completion_counter
        if counter is None or self.native_value is None:
            return {}
        return {"cleaning_cycle_counter": counter}


class DolphinSkimmiChargeCurrentDiagnosticSensor(DolphinSkimmiEntity, SensorEntity):
    """Expose the last retained charge-current sample for diagnostics."""

    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 3
    _attr_translation_key = "charge_current_diagnostic"

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
    ) -> None:
        """Initialize the retained charge-current diagnostic sensor."""
        super().__init__(coordinator, entry, "charge_current_diagnostic")

    @property
    @override
    def available(self) -> bool:
        """Require retained charge-current telemetry to remain valid."""
        return self.coordinator.telemetry_available(SensorKey.CHARGE_CURRENT)

    @property
    @override
    def native_value(self) -> StateType:
        """Return the retained raw value, including between short connections."""
        return self.coordinator.telemetry.values[SensorKey.CHARGE_CURRENT]


class DolphinSkimmiAdvertisementRssiSensor(DolphinSkimmiEntity, SensorEntity):
    """Expose signal strength from recent Bluetooth advertisements."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "advertisement_rssi"

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
    ) -> None:
        super().__init__(coordinator, entry, "advertisement_rssi")
        self._was_connected = coordinator.connected
        self._disconnect_grace_cancel: Callable[[], None] | None = None

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        connected = self.coordinator.connected
        if connected and self._disconnect_grace_cancel is not None:
            self._disconnect_grace_cancel()
            self._disconnect_grace_cancel = None
        elif self._was_connected and not connected:
            self._disconnect_grace_cancel = async_call_later(
                self.hass, 10.0, self._async_end_disconnect_grace
            )
        self._was_connected = connected
        super()._handle_coordinator_update()

    @callback
    def _async_end_disconnect_grace(self, _now: datetime) -> None:
        self._disconnect_grace_cancel = None
        self.async_write_ha_state()

    @override
    async def async_will_remove_from_hass(self) -> None:
        if self._disconnect_grace_cancel is not None:
            self._disconnect_grace_cancel()
            self._disconnect_grace_cancel = None
        await super().async_will_remove_from_hass()

    @property
    @override
    def available(self) -> bool:
        return (
            self.coordinator.connected
            or self.coordinator.advertisement_rssi_available
            or self._disconnect_grace_cancel is not None
        )

    @property
    @override
    def native_value(self) -> int | None:
        if self.coordinator.advertisement_rssi_available:
            return self.coordinator.advertisement_rssi
        return None


class DolphinSkimmiCommandSensor(DolphinSkimmiEntity, SensorEntity):
    """Expose the state machine's effective commanded channel state."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: DolphinSkimmiCoordinator,
        entry: ConfigEntry[Any],
        channel: str,
    ) -> None:
        super().__init__(coordinator, entry, f"{channel}_command")
        self._channel = channel
        self._attr_translation_key = (
            "drive_command" if channel == "drive" else "front_paddle_command"
        )

    @property
    @override
    def available(self) -> bool:
        return (
            self.coordinator.controls_available
            and self.coordinator.live_state_available
        )

    @property
    @override
    def native_value(self) -> StateType:
        snapshot = self.coordinator.manual.snapshot
        return (
            snapshot.drive_command
            if self._channel == "drive"
            else snapshot.front_command
        )

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        snapshot = self.coordinator.manual.snapshot
        latch = (
            snapshot.drive_latch
            if self._channel == "drive"
            else snapshot.front_latch
        )
        deadline = (
            snapshot.drive_deadline
            if self._channel == "drive"
            else snapshot.front_deadline
        )
        if snapshot.raw_speeds is not None:
            deadline = snapshot.raw_deadline
        attributes: dict[str, object] = {"latched_direction": latch}
        if deadline is not None:
            remaining = max(0.0, deadline - self.coordinator.hass.loop.time())
            attributes["expires_at"] = (
                datetime.now(UTC) + timedelta(seconds=remaining)
            ).isoformat()
        if snapshot.raw_speeds is not None:
            attributes.update(
                {
                    "right_speed": snapshot.raw_speeds[0],
                    "left_speed": snapshot.raw_speeds[1],
                    "front_speed": snapshot.raw_speeds[2],
                }
            )
        return attributes
