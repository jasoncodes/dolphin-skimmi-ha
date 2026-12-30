"""Bluetooth connection, telemetry, and controls for Dolphin Skimmi."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime

from bleak import BleakClient, BleakError
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later

from .configuration import (
    CONFIGURATION_SETTING_BY_KEY,
    CONFIGURATION_SETTINGS,
    minutes_to_seconds,
    seconds_to_minutes,
)
from .connection_manager import (
    ConnectionLease,
    ConnectionLifecycleManager,
    ConnectionReason,
)
from .const import (
    ADAPTIVE_CHARGE_HOLD_AMPS,
    ADAPTIVE_CHARGE_RELEASE_SAMPLES,
    ADAPTIVE_CHARGING_LOG_TIMEOUT_SECONDS,
    ADAPTIVE_PROBE_TIMEOUT_SECONDS,
    ADVERTISEMENT_HISTORY_SAMPLE_SECONDS,
    ADVERTISEMENT_RSSI_STALE_SECONDS,
    CONNECTION_MODE_ADAPTIVE,
    CONNECTION_MODE_POLLING,
    CONNECTION_MODE_STAY_CONNECTED,
    DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
    EVENT_DEBUG_MESSAGE,
    FULL_UPDATE_TIMEOUT_SECONDS,
    LOG_NOTIFY_CHAR,
    PROTOCOL_NOTIFY_CHAR,
    RECONNECT_RETRY_SECONDS,
    STAY_CONNECTED_OVERRIDE_SECONDS,
    TEMPORARY_DISCONNECT_SECONDS,
    WRITE_CHAR,
)
from .control import (
    ControlAckTimeout,
    ControlCommandRejected,  # noqa: F401 - compatibility re-export
    ControlEngine,
)
from .protocol import (
    format_protocol_frame,
    is_skimmi_advertisement,
    parse_frames,
)
from .request_session import ConfigurationRequestSession
from .telemetry import (
    CURRENT_SENSOR_KEYS,
    DISCONNECTED_SNAPSHOT_SENSOR_KEYS,
    BatteryTelemetry,
    DebugLogMessage,
    DeviceInfoTelemetry,
    ResetReason,
    SensorKey,
    SensorUpdate,
    SystemStatus,
    TelemetryEngine,
)
from .transport import SerializedFrameWriter

_LOGGER = logging.getLogger("dolphin_skimmi")
ACK_TIMEOUT_SECONDS = 10.0
NOTIFY_DISABLE_TIMEOUT_SECONDS = 2.0
STALE_PRESERVED_SENSOR_KEYS = frozenset(
    {SensorKey.LAST_QUICK_UPDATE, SensorKey.LAST_FULL_UPDATE}
)
STALE_POLL_GRACE_SECONDS = 30.0
CONNECTION_LEASE_LOG_INTERVAL_SECONDS = 10.0
SNAPSHOT_MIN_DWELL_SECONDS = 5.0
SNAPSHOT_PROTOCOL_QUIET_SECONDS = 5.0
MIN_DISCONNECTED_SECONDS = 5.0
ADDRESS_RECOVERY_SCAN_COOLDOWN_SECONDS = 300.0
SNAPSHOT_SETTLE_TIMEOUT_SECONDS = 10.0


class DolphinSkimmiCoordinator(ActiveBluetoothDataUpdateCoordinator[None]):
    """Keep a Skimmi connection and emit raw protocol/debug telemetry."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        config_entry_id: str,
        address: str,
        title: str,
        advertised_name: str | None = None,
        mode: str = CONNECTION_MODE_ADAPTIVE,
        poll_interval_minutes: int = DEFAULT_POLL_INTERVAL_MINUTES,
        full_update_interval_minutes: int = DEFAULT_FULL_UPDATE_INTERVAL_MINUTES,
        post_activity_hold_minutes: int = DEFAULT_POST_ACTIVITY_HOLD_MINUTES,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            address=address,
            mode=BluetoothScanningMode.PASSIVE,
            needs_poll_method=self._needs_poll,
            poll_method=self._async_poll_device,
            connectable=True,
        )
        self._config_entry_id = config_entry_id
        self.title = title
        self.configured_address = address
        self._advertised_name = advertised_name if advertised_name != address else None
        self._connection_mode = mode
        self._client: BleakClient | None = None
        self._notify_subscriptions: dict[int, set[str]] = {}
        self._connection_manager = ConnectionLifecycleManager(
            on_release=self._handle_connection_lease_released
        )
        self._control_leases: list[ConnectionLease] = []
        self._manual_lease: ConnectionLease | None = None
        self._manual_cleanup_lease: ConnectionLease | None = None
        self._reconnect_cleanup_lease: ConnectionLease | None = None
        self._manual_cleanup_active = False
        self._pickup_lease: ConnectionLease | None = None
        self._adaptive_lease: ConnectionLease | None = None
        self._temporary_override_lease: ConnectionLease | None = None
        self._snapshot_lease: ConnectionLease | None = None
        self._system_status_updated = asyncio.Event()
        self._control_protocol_buffer = bytearray()
        self._frame_writer = SerializedFrameWriter(
            self._async_write_frame, acquire_lease=self._connection_manager.acquire,
            serialize_reads=True,
        )
        self._configuration_session = ConfigurationRequestSession(
            send_frame=self._frame_writer.write,
            acquire_lease=self._connection_manager.acquire,
            monotonic=self.hass.loop.time,
        )
        self._configuration_values: dict[str, int | None] = {
            setting.key: None for setting in CONFIGURATION_SETTINGS
        }
        self._configuration_available: dict[str, bool] = {
            setting.key: True for setting in CONFIGURATION_SETTINGS
        }
        self._configuration_lock = asyncio.Lock()
        self._configuration_generation = 0
        self._configuration_refresh_tasks: set[asyncio.Task[None]] = set()
        self.telemetry = TelemetryEngine(
            send_frame=self._frame_writer.write,
            acquire_lease=self._connection_manager.acquire,
            reset_connection=self._async_reset_from_telemetry,
            on_sensor_update=self._handle_sensor_update,
            on_debug_message=self._handle_debug_message,
            on_system_status=self._handle_system_status,
            on_battery_log=self._handle_battery_log,
            on_device_info=self._handle_cycle_poll_counter,
            should_refresh_after_battery_log=self._should_refresh_after_battery_log,
            on_battery_snapshot=self._handle_battery_snapshot,
            on_status_request=self._schedule_configuration_refresh,
            on_recovery_change=self._handle_recovery_change,
            on_session_stopped=self._handle_configuration_session_stopped,
            monotonic=self.hass.loop.time,
            title=title,
        )
        self.control = ControlEngine(
            send_frame=self._frame_writer.write,
            acquire_lease=self._connection_manager.acquire,
            request_status=lambda: self.telemetry.request("0701"),
            reset_transport=self._async_reset_control_transport,
            monotonic=self.hass.loop.time,
            on_change=self._handle_control_change,
            on_manual_cleanup=self._handle_manual_cleanup_change,
            title=title,
        )
        self.manual = self.control.manual
        self._stay_connected_override_until: float | None = None
        self._stay_connected_override_cancel: Callable[[], None] | None = None
        self._stay_connected_override_pending = False
        self._temporary_disconnect_until: float | None = None
        self._temporary_disconnect_cancel: Callable[[], None] | None = None
        self._reconnect_retry_cancel: Callable[[], None] | None = None
        self._poll_interval_cancel: Callable[[], None] | None = None
        self._probe_timeout_cancel: Callable[[], None] | None = None
        self._snapshot_disconnect_task: asyncio.Task[None] | None = None
        self.poll_interval_seconds = max(1, poll_interval_minutes) * 60.0
        self._scheduled_state_fresh = not self.scheduled_polling
        self._scheduled_state_seen = False
        self._scheduled_state_stale_cancel: Callable[[], None] | None = None
        self._current_samples_this_connection: set[str] = set()
        self._post_activity_hold_seconds = max(0, post_activity_hold_minutes) * 60.0
        self.full_update_interval_seconds = max(0, full_update_interval_minutes) * 60.0
        self._next_full_update_at = (
            self.hass.loop.time()
            if self.full_update_interval_seconds and self.scheduled_polling
            else None
        )
        self._snapshot_waiting_for_full_update = False
        self._probe_timeout_seconds = ADAPTIVE_PROBE_TIMEOUT_SECONDS
        self._probe_ready = mode in {
            CONNECTION_MODE_POLLING,
            CONNECTION_MODE_ADAPTIVE,
        }
        self._snapshot_status_received = False
        self._snapshot_battery_received = False
        self._adaptive_charge_log_received = False
        self._adaptive_holding = False
        self._adaptive_charging_hold = False
        self._control_hold = False
        self._adaptive_low_charge_samples = 0
        self._post_charge_hold_until: float | None = None
        self._activity_seen = False
        self._post_activity_lease: ConnectionLease | None = None
        self._post_activity_cancel: Callable[[], None] | None = None
        self._previous_cycle_poll: tuple[SystemStatus, int, datetime] | None = None
        self._completed_cycle_poll: tuple[SystemStatus, int, datetime] | None = None
        self._cycle_poll_status: tuple[SystemStatus, datetime] | None = None
        self._cycle_poll_counter: int | None = None
        self._snapshot_connecting = False
        self._snapshot_requested_at: float | None = None
        self._last_disconnected_at: float | None = None
        self._snapshot_connected_at: float | None = None
        self._lease_log_timer: asyncio.TimerHandle | None = None
        self._last_protocol_activity_at: float | None = None
        self._shutdown_started = False
        self._manual_full_update_requested = False
        self._quick_update_pending = False
        self._full_update_pending = False
        self._pickup_pending = False
        self._poll_pending = self.scheduled_polling
        self.advertisement_rssi: int | None = None
        self._advertisement_rssi_available = False
        self._advertisement_rssi_time: float | None = None
        self._advertisement_rssi_stale_cancel: Callable[[], None] | None = None
        self._advertisement_history_sample_cancel: Callable[[], None] | None = None
        self._address_recovery_scan_task: asyncio.Task[None] | None = None
        self._address_recovery_scan_after = (
            hass.loop.time() + ADVERTISEMENT_HISTORY_SAMPLE_SECONDS
        )

    @property
    def connected(self) -> bool:
        """Return whether the Skimmi BLE connection is active."""
        return self._client is not None and self._client.is_connected

    @property
    def short_connection_mode(self) -> bool:
        """Return whether idle connections should be released."""
        return self._connection_mode != CONNECTION_MODE_STAY_CONNECTED

    @property
    def scheduled_polling(self) -> bool:
        """Return whether disconnected snapshots should run on a timer."""
        return self._connection_mode in {CONNECTION_MODE_POLLING, CONNECTION_MODE_ADAPTIVE}

    @property
    def holds_automatic_activity(self) -> bool:
        """Return whether automatic activity promotes a snapshot session."""
        return self._connection_mode == CONNECTION_MODE_ADAPTIVE

    @property
    def controls_enabled(self) -> bool:
        """Return whether the configured mode permits robot controls."""
        return True

    @property
    def controls_available(self) -> bool:
        """Return whether robot control is enabled and connected."""
        return True

    @property
    def live_state_available(self) -> bool:
        """Return whether scheduled-mode robot state is still trustworthy."""
        return not self.scheduled_polling or self._scheduled_state_fresh

    @property
    def temporary_disconnect_available(self) -> bool:
        """Offer transport release only for intentionally held BLE sessions."""
        if not self.connected:
            return False
        if self._connection_mode == CONNECTION_MODE_STAY_CONNECTED:
            return True
        return self.short_connection_mode and (
            self._connection_manager.persistent_held
            or self._adaptive_holding
            or self._control_hold
            or self.control.pickup_action is not None
            or self.stay_connected_override_active
        )

    @property
    def stay_connected_override_active(self) -> bool:
        """Return whether the current connection has a timed hold assertion."""
        return (
            self.connected
            and self._stay_connected_override_until is not None
            and self.hass.loop.time() < self._stay_connected_override_until
        )

    @property
    def stay_connected_override_available(self) -> bool:
        """Offer a timed hold in every short connection mode."""
        return (
            self.short_connection_mode
            and not self.stay_connected_override_active
            and not self._snapshot_connecting
            and not self._stay_connected_override_pending
        )

    @property
    def quick_update_available(self) -> bool:
        """Return whether a protocol snapshot can be requested."""
        return True

    @property
    def full_update_available(self) -> bool:
        """Return whether a full telemetry update can be requested."""
        return True

    @property
    def connection_reason(self) -> str:
        """Return the highest-priority reason for the connection assertion."""
        if self._connection_mode == CONNECTION_MODE_STAY_CONNECTED:
            return "stay_connected"

        if self._connection_manager.manual_held:
            return "manual"
        if ConnectionReason.PICKUP in self._connection_manager.reasons:
            return "manual"

        status = self.last_system_status
        if self._pickup_pending or self.control.pickup_action is not None:
            return "manual"
        if status is not None and status.operating_mode == "pickup":
            return "manual"
        if (
            (
                self._control_hold
                and ConnectionReason.CONFIG not in self._connection_manager.reasons
                and ConnectionReason.CLEANING not in self._connection_manager.reasons
            )
            or self._reconnect_manual_cleanup
            or self.manual.snapshot.active
            or self._manual_status_observed
            or (
                self.connected
                and self._snapshot_status_received
                and status is not None
                and status.operating_mode == "manual"
            )
        ):
            return "manual"
        if ConnectionReason.RECOVERY in self._connection_manager.reasons:
            return "recovery"
        if ConnectionReason.TEMPORARY_OVERRIDE in self._connection_manager.reasons:
            return "temporary"
        if ConnectionReason.CLEANING in self._connection_manager.reasons:
            return "cleaning"
        if self._stay_connected_override_pending or self.stay_connected_override_active:
            return "temporary"
        if self._full_update_pending or self._manual_full_update_requested:
            return "full_update"
        if self._quick_update_pending:
            return "quick_update"

        if (
            self.connected
            and self._snapshot_status_received
            and self.holds_automatic_activity
            and status is not None
        ):
            if status.operating_mode == "cleaning":
                return "cleaning"
            if self._post_charge_hold_until is not None:
                return "post_charge"
            if status.charge_source != "not_charging":
                if not self._adaptive_charge_log_received:
                    return "charging_full_update"
                battery_soc = self.telemetry.values[SensorKey.BATTERY_SOC]
                if isinstance(battery_soc, (int, float)) and battery_soc >= 100:
                    return "charged"
                charge_current = self.telemetry.values[SensorKey.CHARGE_CURRENT]
                if (
                    isinstance(charge_current, (int, float))
                    and charge_current > ADAPTIVE_CHARGE_HOLD_AMPS
                ):
                    return "charging"

        if self._post_activity_lease is not None:
            return "post_activity"
        if self._poll_pending:
            return "poll"
        if ConnectionReason.CONFIG in self._connection_manager.reasons:
            return "config"
        if (
            ConnectionReason.SNAPSHOT in self._connection_manager.reasons
            or ConnectionReason.TELEMETRY in self._connection_manager.reasons
        ):
            return "poll"
        if self._reconnect_retry_cancel is not None:
            return "reconnect"
        return "none"

    @property
    def advertisement_rssi_available(self) -> bool:
        """Return whether a recent advertisement supports the RSSI value."""
        return self._advertisement_rssi_available

    def telemetry_available(self, key: str) -> bool:
        """Return whether one telemetry value should be exposed."""
        if (
            self.scheduled_polling
            and not self._scheduled_state_fresh
            and key not in STALE_PRESERVED_SENSOR_KEYS
        ):
            return False
        if key in CURRENT_SENSOR_KEYS and self.scheduled_polling:
            # A disconnected scheduled-mode current is intentionally unknown,
            # not unavailable. Its point-in-time probe value is not a valid
            # estimate of consumption while the BLE link is closed.
            return True
        if not self.telemetry.availability[key]:
            return False
        if key in CURRENT_SENSOR_KEYS and self.short_connection_mode:
            return self.connected and self._connection_is_held
        return self.connected or (
            self.short_connection_mode
            and (
                key in DISCONNECTED_SNAPSHOT_SENSOR_KEYS
                or (
                    key in {SensorKey.DEVICE_UPTIME, SensorKey.PV_VOLTAGE}
                    and self.scheduled_polling
                    and self.full_update_interval_seconds > 0
                )
            )
        )

    def telemetry_value(self, key: str) -> object | None:
        """Return the HA-facing value without changing retained telemetry."""
        if key in CURRENT_SENSOR_KEYS and self.scheduled_polling:
            held = self.connected and self._connection_is_held
            if not held or key not in self._current_samples_this_connection:
                return None
        return self.telemetry.values[key]

    @property
    def _connection_is_held(self) -> bool:
        """Return whether a short-mode connection has any hold assertion."""
        return (
            self._connection_manager.persistent_held
            or self._adaptive_holding
            or self._control_hold
            or self.control.pickup_action is not None
            or self.stay_connected_override_active
        )

    def _sync_connection_leases(self) -> None:
        """Mirror higher-level control state into lifecycle assertions."""
        manual_active = self.manual.snapshot.active or self._manual_status_observed
        if manual_active and self._manual_lease is None:
            self._manual_lease = self._connection_manager.acquire(
                ConnectionReason.MANUAL
            )
        elif not manual_active and self._manual_lease is not None:
            self._manual_lease.release()
            self._manual_lease = None

        if self._manual_cleanup_active and self._manual_cleanup_lease is None:
            self._manual_cleanup_lease = self._connection_manager.acquire(
                ConnectionReason.MANUAL_CLEANUP
            )
        elif not self._manual_cleanup_active and self._manual_cleanup_lease is not None:
            self._manual_cleanup_lease.release()
            self._manual_cleanup_lease = None

        if self._reconnect_manual_cleanup and self._reconnect_cleanup_lease is None:
            self._reconnect_cleanup_lease = self._connection_manager.acquire(
                ConnectionReason.RECONNECT_CLEANUP
            )
        elif (
            not self._reconnect_manual_cleanup
            and self._reconnect_cleanup_lease is not None
        ):
            self._reconnect_cleanup_lease.release()
            self._reconnect_cleanup_lease = None

        pickup_active = self.control.pickup_action is not None
        if pickup_active and self._pickup_lease is None:
            self._pickup_lease = self._connection_manager.acquire(
                ConnectionReason.PICKUP
            )
        elif not pickup_active and self._pickup_lease is not None:
            self._pickup_lease.release()
            self._pickup_lease = None

        adaptive_active = self._adaptive_holding
        if adaptive_active and self._adaptive_lease is None:
            self._adaptive_lease = self._connection_manager.acquire(
                ConnectionReason.ADAPTIVE
            )
        elif not adaptive_active and self._adaptive_lease is not None:
            self._adaptive_lease.release()
            self._adaptive_lease = None

        temporary_active = self.stay_connected_override_active
        if temporary_active and self._temporary_override_lease is None:
            self._temporary_override_lease = self._connection_manager.acquire(
                ConnectionReason.TEMPORARY_OVERRIDE
            )
        elif not temporary_active and self._temporary_override_lease is not None:
            self._temporary_override_lease.release()
            self._temporary_override_lease = None

        self.async_update_listeners()

    @property
    def _preserve_disconnected_periodic_full_update_values(self) -> bool:
        """Return whether periodic full-update values are retained between samples."""
        return self.scheduled_polling and self.full_update_interval_seconds > 0

    def configuration_available(self, key: str) -> bool:
        """Return whether a setting has a current or retained readback."""
        if key not in self._configuration_available:
            return False
        if self.scheduled_polling and not self._scheduled_state_fresh:
            return False
        if self._configuration_values[key] is None:
            return self._configuration_available[key]
        if not self._configuration_available[key]:
            return False
        return self.connected or self.short_connection_mode

    def configuration_value(self, key: str) -> float | None:
        """Return the latest readback in minutes without rounding."""
        seconds = self.configuration_seconds(key)
        return None if seconds is None else seconds_to_minutes(seconds)

    def configuration_seconds(self, key: str) -> int | None:
        """Return the exact last-read wire value in seconds."""
        return self._configuration_values.get(key)

    async def async_set_configuration(self, key: str, minutes: float) -> None:
        """Write one setting and accept it only after an exact readback."""
        setting = CONFIGURATION_SETTING_BY_KEY.get(key)
        if setting is None:
            raise ServiceValidationError(f"unsupported configuration setting {key!r}")
        try:
            seconds = minutes_to_seconds(setting, minutes)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        lease: ConnectionLease | None = None
        try:
            lease = await self._async_prepare_control_connection(ConnectionReason.CONFIG)
            async with self._configuration_lock:
                self._configuration_generation += 1
                try:
                    await self._configuration_session.write_config(
                        setting.group, setting.parameter, seconds
                    )
                    response = await self._configuration_session.read_config(
                        setting.group, setting.parameter
                    )
                    if response.value_size != 2 or response.value != seconds:
                        raise HomeAssistantError(
                            f"{key} readback did not match the requested value"
                        )
                except Exception:
                    self._configuration_values[key] = None
                    self._configuration_available[key] = False
                    self.async_update_listeners()
                    raise
                self._configuration_values[key] = response.value
                self._configuration_available[key] = True
                self.async_update_listeners()
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._release_control_hold(lease)

    @callback
    def _schedule_configuration_refresh(self) -> None:
        """Refresh all configuration values after each system-status request."""
        generation = self._configuration_generation
        lease = self._connection_manager.acquire(ConnectionReason.SNAPSHOT)
        task = self.hass.async_create_task(
            self._async_refresh_configuration(generation),
            f"{self.title} configuration refresh",
        )
        self._configuration_refresh_tasks.add(task)
        task.add_done_callback(self._configuration_refresh_tasks.discard)
        task.add_done_callback(lambda _task: lease.release())

    async def _async_refresh_configuration(self, generation: int) -> None:
        """Read configuration sequentially and publish each successful response."""
        async with self._configuration_lock:
            if generation != self._configuration_generation:
                return
            results = await self._configuration_session.read_config_many(
                [
                    (setting.group, setting.parameter)
                    for setting in CONFIGURATION_SETTINGS
                ],
                timeout=10.0,
                max_in_flight=3,
            )
            if generation != self._configuration_generation:
                return
            for setting, result in zip(CONFIGURATION_SETTINGS, results, strict=True):
                if isinstance(result, Exception) or result.value_size != 2:
                    self._configuration_values[setting.key] = None
                    self._configuration_available[setting.key] = False
                    _LOGGER.debug(
                        "%s: config read failed for %02x/%02x: %s",
                        self.title,
                        setting.group,
                        setting.parameter,
                        result,
                    )
                else:
                    self._configuration_values[setting.key] = result.value
                    self._configuration_available[setting.key] = True
            self.async_update_listeners()

    async def _handle_configuration_session_stopped(
        self, preserve_snapshot_values: bool
    ) -> None:
        """Drop pending transactions and follow telemetry snapshot retention."""
        self._activity_seen = False
        self._clear_post_activity_hold()
        self._configuration_generation += 1
        self._frame_writer.reset()
        refresh_tasks = tuple(self._configuration_refresh_tasks)
        self._configuration_session.fail_pending(
            ConnectionError("Skimmi Bluetooth configuration session stopped")
        )
        if refresh_tasks:
            await asyncio.gather(*refresh_tasks, return_exceptions=True)
        if not preserve_snapshot_values:
            for key in self._configuration_values:
                self._configuration_values[key] = None
                self._configuration_available[key] = False
        self.async_update_listeners()

    @property
    def last_system_status(self) -> SystemStatus | None:
        """Return the newest status accepted by the shared control engine."""
        return self.control.last_system_status

    @last_system_status.setter
    def last_system_status(self, value: SystemStatus | None) -> None:
        """Retain compatibility for coordinator-only telemetry lifecycle code."""
        self.control._last_system_status = value

    @property
    def _manual_status_observed(self) -> bool:
        """Expose shared manual status state to existing coordinator tests."""
        return self.control.manual_status_observed

    @_manual_status_observed.setter
    def _manual_status_observed(self, value: bool) -> None:
        self.control._manual_status_observed = value

    @property
    def _reconnect_manual_cleanup(self) -> bool:
        """Expose shared reconnect cleanup state to existing lifecycle code."""
        return self.control.reconnect_cleanup_pending

    @_reconnect_manual_cleanup.setter
    def _reconnect_manual_cleanup(self, value: bool) -> None:
        self.control._reconnect_cleanup_pending = value

    @callback
    def _needs_poll(
        self,
        _service_info: bluetooth.BluetoothServiceInfoBleak,
        seconds_since_last_poll: float | None,
    ) -> bool:
        """Connect according to the configured connection mode."""
        if self.short_connection_mode:
            return self._probe_ready and not self.connected
        if self._temporary_disconnect_until is not None:
            if self.hass.loop.time() < self._temporary_disconnect_until:
                return False
            self._temporary_disconnect_until = None
        return not self.connected and (
            seconds_since_last_poll is None
            or seconds_since_last_poll >= RECONNECT_RETRY_SECONDS
        )

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Record advertisement signal strength and continue active polling."""
        self._record_advertisement_rssi(service_info, source="advertisement")
        super()._async_handle_bluetooth_event(service_info, change)

    @callback
    def _record_advertisement_rssi(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        *,
        source: str,
    ) -> None:
        """Publish the newest scanner RSSI and arm its freshness deadline."""
        if service_info.rssi is None or (
            self._advertisement_rssi_time is not None
            and service_info.time <= self._advertisement_rssi_time
        ):
            return
        if self._advertisement_rssi_stale_cancel is not None:
            self._advertisement_rssi_stale_cancel()
        self.advertisement_rssi = service_info.rssi
        self._advertisement_rssi_time = service_info.time
        self._advertisement_rssi_available = True
        age = max(0.0, self.hass.loop.time() - service_info.time)
        _LOGGER.debug(
            "%s: new advertisement data via %s: RSSI=%s, age=%.1f seconds",
            self.title,
            source,
            service_info.rssi,
            age,
        )
        self._advertisement_rssi_stale_cancel = async_call_later(
            self.hass,
            max(0.0, ADVERTISEMENT_RSSI_STALE_SECONDS - age),
            self._async_expire_advertisement_rssi,
        )
        # Advertisement callbacks are not guaranteed to cause the parent
        # coordinator to notify entities (particularly when no poll is due).
        self.async_update_listeners()

    @callback
    def _async_expire_advertisement_rssi(self, _now: datetime) -> None:
        """Mark RSSI unavailable after its mode-specific freshness window."""
        self._advertisement_rssi_stale_cancel = None
        self._advertisement_rssi_available = False
        self.async_update_listeners()

    @callback
    def _record_scheduled_state_freshness(self) -> None:
        """Record a successful scheduled-mode status refresh."""
        if not self.scheduled_polling:
            return
        recovered = self._scheduled_state_seen and not self._scheduled_state_fresh
        self._scheduled_state_seen = True
        self._scheduled_state_fresh = True
        if self._scheduled_state_stale_cancel is not None:
            self._scheduled_state_stale_cancel()
        stale_after = self.poll_interval_seconds * 2 + STALE_POLL_GRACE_SECONDS
        self._scheduled_state_stale_cancel = async_call_later(
            self.hass,
            stale_after,
            self._async_expire_scheduled_state,
        )
        if recovered:
            _LOGGER.info(
                "%s: scheduled telemetry recovered after a successful status refresh",
                self.title,
            )
            if (
                self.connected
                and not self.telemetry.availability[SensorKey.DEVICE_UPTIME]
                and not self._snapshot_waiting_for_full_update
                and not self._full_update_pending
            ):
                # Status and battery reads cannot restore uptime/PV telemetry.
                # Keep this recovered session for one rich debug-log sample,
                # irrespective of when the next periodic sample was due.
                self._full_update_pending = True
                self._snapshot_waiting_for_full_update = True
                self._schedule_next_full_update_sample()
                self._schedule_probe_timeout(FULL_UPDATE_TIMEOUT_SECONDS)
                _LOGGER.info(
                    "%s: requesting one full update after telemetry recovery",
                    self.title,
                )

    @callback
    def _async_expire_scheduled_state(self, _now: datetime) -> None:
        """Withdraw robot state after repeated scheduled refresh failures."""
        self._scheduled_state_stale_cancel = None
        if not self.scheduled_polling or not self._scheduled_state_fresh:
            return
        self._scheduled_state_fresh = False
        self._current_samples_this_connection.clear()
        self.telemetry.invalidate_robot_state(preserve_keys=STALE_PRESERVED_SENSOR_KEYS)
        self.async_update_listeners()
        _LOGGER.info(
            "%s: scheduled telemetry unavailable after %.0f seconds without a status refresh",
            self.title,
            self.poll_interval_seconds * 2 + STALE_POLL_GRACE_SECONDS,
        )

    @callback
    def _async_start(self) -> None:
        """Start Bluetooth callbacks and scanner-history sampling."""
        super()._async_start()
        self._async_sample_advertisement_history()

    @callback
    def _async_sample_advertisement_history(self, _now: datetime | None = None) -> None:
        """Read scanner history and recover the subscription after an address change."""
        self._advertisement_history_sample_cancel = None
        if self.hass.is_stopping or self._shutdown_started:
            return
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if service_info is None or (
            self.hass.loop.time() - service_info.time > RECONNECT_RETRY_SECONDS
        ):
            service_info = self._async_follow_advertised_name() or service_info
            if service_info is None or (
                self.hass.loop.time() - service_info.time > RECONNECT_RETRY_SECONDS
            ):
                self._async_schedule_address_recovery_scan()
        if service_info is not None:
            self._record_advertisement_rssi(service_info, source="scanner_history")
        self._advertisement_history_sample_cancel = async_call_later(
            self.hass,
            ADVERTISEMENT_HISTORY_SAMPLE_SECONDS,
            self._async_sample_advertisement_history,
        )

    @callback
    def _async_schedule_address_recovery_scan(self) -> None:
        """Obtain scan-response identity fields when the saved address is missing."""
        if (
            not self._advertised_name
            or self.connected
            or self._address_recovery_scan_task is not None
            or self.hass.loop.time() < self._address_recovery_scan_after
        ):
            return
        self._address_recovery_scan_after = (
            self.hass.loop.time() + ADDRESS_RECOVERY_SCAN_COOLDOWN_SECONDS
        )
        _LOGGER.debug("%s: requesting active scan to recover missing address", self.title)
        self._address_recovery_scan_task = self.hass.async_create_background_task(
            self._async_scan_for_rotated_address(),
            f"{self.title} address recovery scan",
        )

    async def _async_scan_for_rotated_address(self) -> None:
        """Let HA bound the active sweep, then retry identity-based recovery."""
        try:
            await bluetooth.async_request_active_scan(self.hass)
            if not self.hass.is_stopping and not self._shutdown_started:
                self._async_follow_advertised_name()
        except Exception:
            _LOGGER.exception("%s: address recovery scan failed", self.title)
        finally:
            self._address_recovery_scan_task = None

    @callback
    def _async_follow_advertised_name(self) -> bluetooth.BluetoothServiceInfoBleak | None:
        """Move the address-specific Bluetooth callbacks to the robot's new address."""
        if (
            not self._advertised_name
            or self.connected
            or self._connection_manager.connecting
            or self._snapshot_connecting
        ):
            return None
        fresh_since = self.hass.loop.time() - RECONNECT_RETRY_SECONDS
        matches = [
            info
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if info.name == self._advertised_name
            and info.time >= fresh_since
            and is_skimmi_advertisement(info.manufacturer_data, info.service_uuids)
        ]
        if len(matches) != 1 or matches[0].address == self.address:
            return None

        service_info = matches[0]
        _LOGGER.info(
            "%s: Bluetooth address changed from %s to %s",
            self.title,
            self.address,
            service_info.address,
        )
        super()._async_stop()
        self.address = service_info.address
        self._last_service_info = service_info
        self._last_poll = None
        super()._async_start()
        return service_info

    @callback
    def _async_stop(self) -> None:
        """Stop Bluetooth callbacks and scanner-history sampling."""
        if self._advertisement_history_sample_cancel is not None:
            self._advertisement_history_sample_cancel()
            self._advertisement_history_sample_cancel = None
        super()._async_stop()

    async def _async_poll_device(
        self, service_info: bluetooth.BluetoothServiceInfoBleak
    ) -> None:
        """Connect and subscribe according to the configured mode."""
        if self.short_connection_mode and not self._probe_ready:
            # Ignore a duplicate queued poll once this window has begun.
            return
        self._cancel_reconnect_retry()
        if self.short_connection_mode:
            self._begin_cycle_poll()
            self._probe_ready = False
            self._snapshot_connecting = True
            if self._snapshot_requested_at is None:
                self._snapshot_requested_at = self.hass.loop.time()
        snapshot_lease = await self._connection_manager.async_acquire(ConnectionReason.SNAPSHOT)
        self._snapshot_lease = snapshot_lease
        try:
            await self._async_ensure_connected(service_info)
        finally:
            snapshot_lease.release()
            if self._snapshot_lease is snapshot_lease:
                self._snapshot_lease = None
            self._snapshot_connecting = False
            if not self.connected and not self._shutdown_started:
                self._full_update_pending = False
                if self.short_connection_mode:
                    self._schedule_poll_interval()
                else:
                    self._schedule_reconnect_retry()
                self.async_update_listeners()

    async def _async_ensure_connected(
        self, service_info: bluetooth.BluetoothServiceInfoBleak
    ) -> None:
        """Establish one shared connection for concurrent callers."""
        await self._connection_manager.wait_until_open()
        if self.connected:
            return
        await self._connection_manager.run_shared(
            lambda: self._async_establish_connected(service_info)
        )

    async def _async_wait_for_disconnected_gap(self) -> None:
        """Leave a quiet transport gap before any new connection attempt."""
        while self._last_disconnected_at is not None:
            remaining = (
                self._last_disconnected_at + MIN_DISCONNECTED_SECONDS
                - self.hass.loop.time()
            )
            if remaining <= 0:
                return
            _LOGGER.debug(
                "%s: waiting %.3f seconds before reconnecting", self.title, remaining
            )
            await asyncio.sleep(remaining)

    async def _async_establish_connected(
        self, service_info: bluetooth.BluetoothServiceInfoBleak
    ) -> None:
        """Establish a connection through HA's selected Bluetooth adapter/proxy."""
        if self.connected:
            return

        # A timed hold belongs to the connection that created it. Clear it
        # before replacing a client that has already dropped out of band.
        self._clear_stay_connected_override()

        if self._client is not None:
            await self.telemetry.session_stopped(
                preserve_current_values=self.scheduled_polling,
                preserve_uptime=self._preserve_disconnected_periodic_full_update_values,
                preserve_pv_voltage=self._preserve_disconnected_periodic_full_update_values,
            )
            await self._disconnect_client(self._client)
            self._client = None
            self._current_samples_this_connection.clear()

        await self._async_wait_for_disconnected_gap()

        def disconnected_callback(_client: BleakClient) -> None:
            """Record a connection loss from Bleak's callback."""
            if self._client is not _client:
                return
            self._async_connection_lost()
            _LOGGER.warning("%s: Bluetooth connection lost", self.title)

        sample_full_update = (
            self._full_update_sample_is_due() or self._manual_full_update_requested
        )
        if sample_full_update:
            self._full_update_pending = True
        pending_client: BleakClient | None = None

        class TrackedBleakClient(BleakClient):
            """Keep ownership of clients created by establish_connection."""

            def __init__(self, *args: object, **kwargs: object) -> None:
                nonlocal pending_client
                super().__init__(*args, **kwargs)
                pending_client = self

        try:
            client = await establish_connection(
                TrackedBleakClient,
                service_info.device,
                self.address,
                disconnected_callback=disconnected_callback,
                max_attempts=1,
                pair=True,
            )
        except BaseException:
            abandoned_client = pending_client
            pending_client = None
            if abandoned_client is not None:
                try:
                    async with asyncio.timeout(5):
                        await abandoned_client.disconnect()
                except BaseException:
                    _LOGGER.debug(
                        "%s: error cleaning up failed connection attempt",
                        self.title,
                        exc_info=True,
                    )
            raise
        pending_client = None
        self._manual_full_update_requested = False
        if sample_full_update:
            self._schedule_next_full_update_sample()
        try:
            # A new GATT session needs its own status response. Clearing this
            # here, rather than in control preparation, lets concurrent
            # control requests share the same in-flight connection startup.
            self._system_status_updated.clear()
            # Keep notification setup identical for every session. The
            # device can reject enabling debug notifications after protocol
            # traffic has started, so subscribe before the protocol channel.
            await self._start_client_notify(
                client,
                LOG_NOTIFY_CHAR, self.telemetry.handle_debug_notification
            )
            await self._start_client_notify(
                client,
                PROTOCOL_NOTIFY_CHAR, self._handle_protocol_notification
            )
        except BaseException:
            try:
                async with asyncio.timeout(5):
                    await self._disconnect_client(client)
            except BaseException:
                _LOGGER.debug(
                    "%s: error cleaning up connection setup",
                    self.title,
                    exc_info=True,
                )
            raise

        if not client.is_connected:
            await self._disconnect_client(client)
            raise BleakError("Skimmi disconnected during connection setup")

        self._client = client
        self._log_connection_leases()
        self._snapshot_waiting_for_full_update = sample_full_update
        self._cycle_poll_status = None
        self._cycle_poll_counter = None
        self._snapshot_status_received = False
        self._snapshot_battery_received = False
        self._adaptive_charge_log_received = False
        self._adaptive_holding = False
        self._adaptive_charging_hold = False
        self._adaptive_low_charge_samples = 0
        self._post_charge_hold_until = None
        self._snapshot_connected_at = self.hass.loop.time()
        self._last_protocol_activity_at = None
        self._current_samples_this_connection.clear()
        # Keep the last observed activity visible during the brief transport
        # gap between periodic polls.  Polling mode deliberately leaves the
        # vacuum entity available, so clearing this would make it flicker to
        # ``unknown`` on every reconnect before the status response arrives.
        if not self.short_connection_mode:
            self.control._last_system_status = None
        self._control_protocol_buffer.clear()
        await self.telemetry.session_started(log_only=False)
        self._cancel_reconnect_retry()
        if self.short_connection_mode:
            self._schedule_probe_timeout(
                FULL_UPDATE_TIMEOUT_SECONDS
                if self._snapshot_waiting_for_full_update
                else ADAPTIVE_PROBE_TIMEOUT_SECONDS
            )
            if self._stay_connected_override_pending:
                self._stay_connected_override_pending = False
                self._activate_stay_connected_override()
        self.async_update_listeners()
        _LOGGER.info(
            "%s: connected through Home Assistant Bluetooth using %s mode (%s)",
            self.title,
            self._connection_mode,
            self._connection_manager.describe(),
        )
        if self.short_connection_mode and self._snapshot_requested_at is not None:
            _LOGGER.debug(
                "%s: snapshot probe connected after %.3f seconds",
                self.title,
                self._snapshot_connected_at - self._snapshot_requested_at,
            )

    async def _start_client_notify(
        self,
        client: BleakClient,
        characteristic: str,
        callback: Callable[..., None],
    ) -> None:
        """Subscribe to notifications and remember them for orderly teardown."""
        await client.start_notify(characteristic, callback)
        self._notify_subscriptions.setdefault(id(client), set()).add(characteristic)

    async def _disconnect_client(self, client: BleakClient) -> None:
        """Disable active GATT notifications before closing the connection."""
        try:
            try:
                stop_notify = getattr(client, "stop_notify", None)
                if stop_notify is not None:
                    subscriptions = self._notify_subscriptions.get(id(client), set())
                    # The official client disables protocol notifications before
                    # disconnecting. Also disable the debug stream this integration
                    # subscribed to for the same GATT session.
                    for characteristic in (
                        PROTOCOL_NOTIFY_CHAR,
                        LOG_NOTIFY_CHAR,
                    ):
                        if characteristic not in subscriptions:
                            continue
                        try:
                            async with asyncio.timeout(
                                NOTIFY_DISABLE_TIMEOUT_SECONDS
                            ):
                                await stop_notify(characteristic)
                            _LOGGER.debug(
                                "%s: stopped BLE notifications for %s",
                                self.title,
                                characteristic,
                            )
                        except Exception:
                            _LOGGER.debug(
                                "%s: error stopping BLE notifications for %s",
                                self.title,
                                characteristic,
                                exc_info=True,
                            )
            finally:
                self._notify_subscriptions.pop(id(client), None)
        finally:
            await client.disconnect()
            self._last_disconnected_at = self.hass.loop.time()

    async def async_stay_connected_override(self) -> None:
        """Connect if needed and keep the short-mode BLE session open."""
        with await self._connection_manager.async_acquire(ConnectionReason.TEMPORARY_OVERRIDE):
            if not self.stay_connected_override_available:
                raise HomeAssistantError(
                    "Stay-connected override is unavailable for this connection session"
                )
            self._clear_temporary_disconnect()
            if not self.connected:
                self._stay_connected_override_pending = True
                await self.async_quick_update()
                return
            self._stay_connected_override_pending = False
            self._cancel_poll_interval()
            self._activate_stay_connected_override()
            self.async_update_listeners()
            _LOGGER.info(
                "%s: staying connected for %.0f seconds by request",
                self.title,
                STAY_CONNECTED_OVERRIDE_SECONDS,
            )

    @callback
    def _activate_stay_connected_override(self) -> None:
        """Start the ten-minute hold for the current connected session."""
        self._cancel_probe_timeout()
        self._clear_stay_connected_override()
        self._stay_connected_override_until = (
            self.hass.loop.time() + STAY_CONNECTED_OVERRIDE_SECONDS
        )
        self._stay_connected_override_cancel = async_call_later(
            self.hass,
            STAY_CONNECTED_OVERRIDE_SECONDS,
            self._async_expire_stay_connected_override,
        )
        self._sync_connection_leases()

    async def async_disconnect_temporarily(self) -> None:
        """Release BLE and suppress integration reconnects for thirty seconds."""
        if not self.temporary_disconnect_available:
            raise HomeAssistantError(
                "Temporary disconnect is unavailable for this connection session"
            )
        self._quick_update_pending = False
        self._full_update_pending = False
        self._manual_full_update_requested = False
        self._stay_connected_override_pending = False
        self._clear_stay_connected_override()
        self._cancel_reconnect_retry()
        self._cancel_poll_interval()
        self._cancel_probe_timeout()
        self._temporary_disconnect_until = (
            self.hass.loop.time() + TEMPORARY_DISCONNECT_SECONDS
        )
        self._activity_seen = False
        self._clear_post_activity_hold()
        if self._temporary_disconnect_cancel is not None:
            self._temporary_disconnect_cancel()
        self._temporary_disconnect_cancel = async_call_later(
            self.hass,
            TEMPORARY_DISCONNECT_SECONDS,
            self._async_resume_reconnect,
        )

        if self.control.pickup_action is not None:
            await self.control.async_pickup_control(action="stop")
        elif self.manual.snapshot.active or self._manual_status_observed:
            await self.control.async_manual_control_raw(
                right_speed=0,
                left_speed=0,
                front_speed=0,
            )
        else:
            self.manual.clear(reason="temporary_disconnect")
        await self.telemetry.session_stopped(
            preserve_snapshot_values=self.short_connection_mode,
            preserve_current_values=self.scheduled_polling,
            preserve_uptime=self._preserve_disconnected_periodic_full_update_values,
            preserve_pv_voltage=self._preserve_disconnected_periodic_full_update_values,
        )
        client = self._client
        self._client = None
        self._current_samples_this_connection.clear()
        if client is not None:
            try:
                await self._disconnect_client(client)
            except BleakError:
                _LOGGER.debug(
                    "%s: error while temporarily disconnecting",
                    self.title,
                    exc_info=True,
                )
        self.async_update_listeners()
        _LOGGER.info(
            "%s: disconnected temporarily for %.0f seconds",
            self.title,
            TEMPORARY_DISCONNECT_SECONDS,
        )

    async def async_quick_update(self) -> None:
        """Request a quick snapshot now, connecting first when necessary."""
        with await self._connection_manager.async_acquire(ConnectionReason.TELEMETRY):
            if not self.quick_update_available:
                raise HomeAssistantError(
                    "Quick update is unavailable for this connection mode"
                )
            self._quick_update_pending = True
            self.async_update_listeners()
            # A manual refresh replaces the pending periodic probe, so the next
            # scheduled poll is measured from this snapshot rather than the old
            # countdown.
            if self.short_connection_mode:
                self._cancel_poll_interval()
            # A manual refresh may coincide with a scanner update that has not
            # dispatched the integration callback. Consume it when it is newer,
            # but do not extend RSSI freshness from the refresh action itself.
            service_info = bluetooth.async_last_service_info(
                self.hass, self.address, connectable=True
            )
            if service_info is not None:
                self._record_advertisement_rssi(service_info, source="manual_quick_update")
            if self.connected:
                await self.telemetry.request_snapshot()
                return
            if not self.short_connection_mode:
                self._clear_temporary_disconnect()
                service_info = bluetooth.async_last_service_info(
                    self.hass, self.address, connectable=True
                )
                if service_info is None:
                    raise HomeAssistantError("No current Skimmi advertisement is available")
                self._last_service_info = service_info
                await self._async_poll_device(service_info)
                return
            self._clear_temporary_disconnect()
            await self._async_refresh_snapshot()

    async def async_full_update(self) -> None:
        """Request a full telemetry update now, connecting when necessary."""
        with await self._connection_manager.async_acquire(ConnectionReason.TELEMETRY):
            if not self.full_update_available:
                raise HomeAssistantError("Full update is unavailable")
            self._full_update_pending = True
            self.async_update_listeners()
            if self.connected:
                client = self._client
                if client is None:
                    raise HomeAssistantError("Skimmi is not connected")
                self._snapshot_waiting_for_full_update = True
                self._snapshot_battery_received = True
                if self.short_connection_mode:
                    self._schedule_probe_timeout(FULL_UPDATE_TIMEOUT_SECONDS)
                await self.telemetry.request("0701")
                return
            self._manual_full_update_requested = True
            self._clear_temporary_disconnect()
            await self.async_quick_update()

    async def _async_resume_reconnect(self, _now: datetime) -> None:
        """Resume connection attempts after the temporary disconnect."""
        self._temporary_disconnect_cancel = None
        self._temporary_disconnect_until = None
        if self.short_connection_mode:
            self._poll_pending = True
            self._probe_ready = True
        if self._last_service_info is not None:
            self._debounced_poll.async_schedule_call()
        _LOGGER.debug("%s: temporary disconnect ended; retrying connection", self.title)

    async def _async_expire_stay_connected_override(self, _now: datetime) -> None:
        """Release the timed hold and resume the normal connection policy."""
        if self.stay_connected_override_active:
            return
        self._stay_connected_override_cancel = None
        self._stay_connected_override_until = None
        self._sync_connection_leases()
        self.async_update_listeners()
        self._evaluate_snapshot_connection()
        _LOGGER.info(
            "%s: requested stay-connected hold expired",
            self.title,
        )

    @callback
    def _clear_stay_connected_override(self) -> None:
        """Clear a timed hold when the owning BLE session ends."""
        if self._stay_connected_override_cancel is not None:
            self._stay_connected_override_cancel()
            self._stay_connected_override_cancel = None
        self._stay_connected_override_until = None

    @callback
    def _clear_temporary_disconnect(self) -> None:
        """Cancel a temporary transport-release interval."""
        if self._temporary_disconnect_cancel is not None:
            self._temporary_disconnect_cancel()
            self._temporary_disconnect_cancel = None
        self._temporary_disconnect_until = None

    def _schedule_reconnect_retry(self) -> None:
        """Schedule a retry while advertisement history remains available."""
        if (
            self.hass.is_stopping
            or self.short_connection_mode
            or self.connected
            or self._temporary_disconnect_until is not None
            or self._reconnect_retry_cancel is not None
        ):
            return
        self._reconnect_retry_cancel = async_call_later(
            self.hass,
            RECONNECT_RETRY_SECONDS,
            self._async_retry_connection,
        )
        _LOGGER.debug(
            "%s: scheduled connection retry in %.0f seconds",
            self.title,
            RECONNECT_RETRY_SECONDS,
        )

    @callback
    def _cancel_reconnect_retry(self) -> None:
        """Cancel a pending reconnect retry."""
        if self._reconnect_retry_cancel is not None:
            self._reconnect_retry_cancel()
            self._reconnect_retry_cancel = None

    async def _async_retry_connection(self, _now: datetime) -> None:
        """Retry if Home Assistant still has a fresh advertisement."""
        self._reconnect_retry_cancel = None
        if (
            self.short_connection_mode
            or self.connected
            or self._temporary_disconnect_until is not None
        ):
            return

        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if service_info is None:
            _LOGGER.debug(
                "%s: skipping connection retry; no current advertisement",
                self.title,
            )
            return

        advertisement_age = self.hass.loop.time() - service_info.time
        if advertisement_age > RECONNECT_RETRY_SECONDS:
            _LOGGER.debug(
                "%s: skipping connection retry; advertisement is %.1f seconds old",
                self.title,
                advertisement_age,
            )
            # Home Assistant may refresh the stored advertisement without
            # dispatching another callback when the payload is unchanged.
            # Keep checking while that history entry remains present so a
            # later advertisement can trigger recovery.
            self._schedule_reconnect_retry()
            return

        self._last_service_info = service_info
        _LOGGER.debug("%s: retrying connection after failed attempt", self.title)
        self._debounced_poll.async_schedule_call()

    def _schedule_probe_timeout(
        self, seconds: float = ADAPTIVE_PROBE_TIMEOUT_SECONDS
    ) -> None:
        """Bound a snapshot or charging-log probe."""
        self._cancel_probe_timeout()
        self._probe_timeout_seconds = seconds
        self._probe_timeout_cancel = async_call_later(
            self.hass,
            seconds,
            self._async_probe_timed_out,
        )

    @callback
    def _cancel_probe_timeout(self) -> None:
        if self._probe_timeout_cancel is not None:
            self._probe_timeout_cancel()
            self._probe_timeout_cancel = None

    def _schedule_poll_interval(self) -> None:
        """Wait the configured disconnected interval before the next probe."""
        if (
            self.hass.is_stopping
            or not self.scheduled_polling
            or self._poll_interval_cancel is not None
        ):
            return
        self._poll_pending = False
        self._probe_ready = False
        self._poll_interval_cancel = async_call_later(
            self.hass,
            self.poll_interval_seconds,
            self._async_begin_probe,
        )
        _LOGGER.debug(
            "%s: next snapshot probe in %.0f seconds",
            self.title,
            self.poll_interval_seconds,
        )

    def _schedule_manual_recovery(self) -> None:
        """Reconnect after a lost manual session regardless of poll policy."""
        if (
            self.hass.is_stopping
            or not self.short_connection_mode
            or self.connected
            or self._temporary_disconnect_until is not None
            or self._poll_interval_cancel is not None
        ):
            return
        self._probe_ready = False
        self._poll_interval_cancel = async_call_later(
            self.hass,
            RECONNECT_RETRY_SECONDS,
            self._async_begin_probe,
        )

    @callback
    def _cancel_poll_interval(self) -> None:
        if self._poll_interval_cancel is not None:
            self._poll_interval_cancel()
            self._poll_interval_cancel = None
        self._poll_pending = False

    async def _async_refresh_snapshot(self) -> None:
        """Replace the periodic wait with one immediate snapshot."""
        with await self._connection_manager.async_acquire(ConnectionReason.TELEMETRY):
            if self.connected:
                await self.telemetry.request_snapshot()
                return
            if self._snapshot_connecting:
                return
            self._cancel_poll_interval()
            _LOGGER.info("%s: snapshot probe requested now", self.title)
            await self._async_begin_probe()

    async def _async_begin_probe(self, _now: datetime | None = None) -> None:
        """Permit one connection attempt for the next snapshot."""
        self._poll_interval_cancel = None
        if not self.short_connection_mode or self.hass.is_stopping:
            return
        if not (
            self._quick_update_pending
            or self._full_update_pending
            or self._manual_full_update_requested
            or self._control_hold
            or self._stay_connected_override_pending
        ):
            self._poll_pending = True
        self.async_update_listeners()
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if (
            service_info is None
            or self.hass.loop.time() - service_info.time > RECONNECT_RETRY_SECONDS
        ):
            # A connection attempt must not suppress discovery of a new address.
            self._async_schedule_address_recovery_scan()
            if service_info is None:
                service_info = self._last_service_info
            if service_info is None:
                _LOGGER.warning(
                    "%s: snapshot probe skipped; no known advertisement",
                    self.title,
                )
                self._completed_cycle_poll = None
                self._schedule_poll_interval()
                return
            _LOGGER.warning(
                "%s: snapshot probe retrying with last-known advertisement "
                "(%.1f seconds old)",
                self.title,
                self.hass.loop.time() - service_info.time,
            )
        # A poll may use an advertisement that arrived since the last
        # callback. Keep the RSSI sensor in sync with scanner history.
        if self.hass.loop.time() - service_info.time <= RECONNECT_RETRY_SECONDS:
            self._record_advertisement_rssi(service_info, source="snapshot")
        self._probe_ready = True
        self._snapshot_requested_at = self.hass.loop.time()
        self._last_service_info = service_info
        self._debounced_poll.async_schedule_call()

    async def _async_probe_timed_out(self, _now: datetime) -> None:
        """End a snapshot probe that did not produce its required response."""
        self._probe_timeout_cancel = None
        if self.connected:
            self.telemetry.start_recovery("snapshot probe timeout")
            return
        current_task = asyncio.current_task()
        if (
            self._snapshot_disconnect_task is not None
            and self._snapshot_disconnect_task is not current_task
        ):
            return
        self._snapshot_disconnect_task = current_task
        _LOGGER.warning(
            "%s: snapshot probe timed out after %.0f seconds (%s)",
            self.title,
            self._probe_timeout_seconds,
            self._connection_manager.describe(),
        )
        if not self._connection_manager.persistent_held:
            self.telemetry.expire_pending_requests()
        await self._async_disconnect_snapshot(reason="timeout")

    @callback
    def _handle_battery_snapshot(
        self, _battery: BatteryTelemetry, response_latency: float | None = None
    ) -> None:
        """Record the fast 0x000D half of a snapshot."""
        if not self.short_connection_mode or not self.connected:
            return
        self._snapshot_battery_received = True
        self._complete_cycle_poll()
        self._quick_update_pending = False
        if response_latency is not None:
            _LOGGER.debug(
                "%s: battery response after %.3f seconds",
                self.title,
                response_latency,
            )
        self._evaluate_snapshot_connection()

    def _should_refresh_after_battery_log(self) -> bool:
        """Avoid starting background reads while an idle session is settling."""
        if self._shutdown_started or self.telemetry.recovering:
            return False
        return not (
            self.short_connection_mode
            and not self._connection_is_held
            and self._snapshot_disconnect_task is not None
            and not self._snapshot_disconnect_task.done()
        )

    @callback
    def _handle_recovery_change(self) -> None:
        """Expose recovery ownership and prevent short probe teardown."""
        if self.telemetry.recovering:
            self._cancel_probe_timeout()
        self.async_update_listeners()

    @callback
    def _handle_battery_log(self) -> None:
        """Use full log current to enter or leave the charging hold."""
        # A successful log starts the next periodic full-log interval. Failed
        # attempts retain the attempt-based retry scheduled when they began.
        if self.scheduled_polling:
            self._schedule_next_full_update_sample()
        self._full_update_pending = False
        if not self.connected:
            return
        if self.short_connection_mode:
            self._snapshot_battery_received = True
        sampled_waiting_full_update = self._snapshot_waiting_for_full_update
        self._snapshot_waiting_for_full_update = False
        self._complete_cycle_poll()
        if not self.holds_automatic_activity:
            if sampled_waiting_full_update:
                self._evaluate_snapshot_connection()
            return
        self._adaptive_charge_log_received = True
        status = self.last_system_status
        charge_current = self.telemetry.values[SensorKey.CHARGE_CURRENT]
        battery_soc = self.telemetry.values[SensorKey.BATTERY_SOC]
        full_battery_charging = bool(
            status is not None
            and status.charge_source != "not_charging"
            and isinstance(battery_soc, (int, float))
            and battery_soc >= 100
        )
        if full_battery_charging or (
            isinstance(charge_current, (int, float))
            and charge_current > ADAPTIVE_CHARGE_HOLD_AMPS
        ):
            self._adaptive_holding = True
            self._adaptive_charging_hold = True
            self._adaptive_low_charge_samples = 0
            self._post_charge_hold_until = None
            self._sync_connection_leases()
            self._cancel_probe_timeout()
            self.async_update_listeners()
            return
        if status is not None and status.operating_state == "idle":
            if self._adaptive_charging_hold:
                self._adaptive_low_charge_samples += 1
                if self._adaptive_low_charge_samples < ADAPTIVE_CHARGE_RELEASE_SAMPLES:
                    return
                if self._post_activity_hold_seconds:
                    now = self.hass.loop.time()
                    if self._post_charge_hold_until is None:
                        self._post_charge_hold_until = now + self._post_activity_hold_seconds
                        _LOGGER.info("%s: holding connection after charging tapered off", self.title)
                        self.async_update_listeners()
                    if now < self._post_charge_hold_until:
                        return
                    self._post_charge_hold_until = None
                    _LOGGER.info("%s: post-charge connection hold complete", self.title)
                self._adaptive_charging_hold = False
            if self._snapshot_battery_received:
                self._adaptive_holding = False
                self._sync_connection_leases()
                self.async_update_listeners()
                if self.stay_connected_override_active:
                    return
                self._schedule_snapshot_disconnect(
                    "idle charge current below threshold"
                )
            return
        if sampled_waiting_full_update:
            self._evaluate_snapshot_connection()

    def _evaluate_snapshot_connection(self) -> None:
        """Promote a snapshot probe or close it once complete."""
        if (
            not self.short_connection_mode
            or not self.connected
            or self._control_hold
            or self._connection_manager.manual_held
            or self.stay_connected_override_active
        ):
            return
        status = self.last_system_status
        if not self._snapshot_status_received or status is None:
            return
        manual = (
            status.operating_mode in {"manual", "pickup"}
            or self.manual.snapshot.active
            or self.control.pickup_action is not None
        )
        if manual:
            self._adaptive_holding = True
            self._sync_connection_leases()
            self._cancel_probe_timeout()
            return
        if not self.holds_automatic_activity:
            if self._snapshot_battery_received:
                if self._snapshot_waiting_for_full_update:
                    return
                self._schedule_snapshot_disconnect("snapshot complete")
            return
        active = status.operating_mode == "cleaning"
        if active:
            self._adaptive_holding = True
            self._sync_connection_leases()
            self._cancel_probe_timeout()
            return
        if status.charge_source != "not_charging":
            if not self._adaptive_charge_log_received:
                self._schedule_probe_timeout(ADAPTIVE_CHARGING_LOG_TIMEOUT_SECONDS)
                return
            if (
                status.operating_state == "idle"
                and not self._adaptive_charging_hold
                and self._snapshot_battery_received
                and not self._snapshot_waiting_for_full_update
            ):
                self._schedule_snapshot_disconnect(
                    "idle charge current below threshold"
                )
            return
        if self._adaptive_charging_hold:
            return
        if self._snapshot_battery_received:
            if self._snapshot_waiting_for_full_update:
                return
            self._schedule_snapshot_disconnect("idle snapshot complete")

    def _full_update_sample_is_due(self) -> bool:
        """Return whether this scheduled session should await one full update."""
        return (
            self.short_connection_mode
            and self.scheduled_polling
            and self._next_full_update_at is not None
            and self.hass.loop.time() >= self._next_full_update_at
        )

    def _schedule_next_full_update_sample(self) -> None:
        """Schedule from the attempt so success does not shift the cadence."""
        if self.full_update_interval_seconds:
            self._next_full_update_at = (
                self.hass.loop.time() + self.full_update_interval_seconds
            )

    def _schedule_snapshot_disconnect(self, reason: str) -> None:
        if (
            self._snapshot_disconnect_task is not None
            and not self._snapshot_disconnect_task.done()
        ):
            return
        self._poll_pending = False
        self._snapshot_disconnect_task = self.hass.async_create_task(
            self._async_disconnect_snapshot(reason=reason),
            eager_start=False,
        )

    async def _async_disconnect_snapshot(self, *, reason: str) -> None:
        """Disconnect after a snapshot probe or held session becomes idle."""
        existing = self._snapshot_disconnect_task
        if (
            existing is not None
            and existing is not asyncio.current_task()
            and not existing.done()
        ):
            await asyncio.shield(existing)
            return
        try:
            if not await self._async_wait_for_snapshot_settle():
                return
            await self._async_disconnect_settled_snapshot(reason=reason)
        finally:
            if self._snapshot_disconnect_task is asyncio.current_task():
                self._snapshot_disconnect_task = None

    async def _async_wait_for_snapshot_settle(self) -> bool:
        """Allow pending reads and protocol activity to settle before teardown."""
        client = self._client
        started = self.hass.loop.time()
        deadline = started + SNAPSHOT_SETTLE_TIMEOUT_SECONDS
        _LOGGER.debug(
            "%s: waiting for snapshot settle connected_at=%s "
            "last_protocol_activity_at=%s configuration_tasks=%d",
            self.title,
            self._snapshot_connected_at,
            self._last_protocol_activity_at,
            len(self._configuration_refresh_tasks),
        )
        while True:
            if (
                self._client is not client
                or self._control_hold
                or self.control.pickup_action is not None
                or self.stay_connected_override_active
                or self._connection_manager.persistent_held
            ):
                return False
            if not self.connected:
                return True
            now = self.hass.loop.time()
            dwell_remaining = (
                max(0.0, self._snapshot_connected_at + SNAPSHOT_MIN_DWELL_SECONDS - now)
                if self._snapshot_connected_at is not None
                else 0.0
            )
            quiet_remaining = (
                max(
                    0.0,
                    self._last_protocol_activity_at
                    + SNAPSHOT_PROTOCOL_QUIET_SECONDS
                    - now,
                )
                if self._last_protocol_activity_at is not None
                else 0.0
            )
            pending_reads = any(
                not task.done() for task in self._configuration_refresh_tasks
            )
            if (
                not self._connection_manager.held
                and not pending_reads
                and not dwell_remaining
                and not quiet_remaining
            ):
                _LOGGER.debug(
                    "%s: snapshot settled after %.3f seconds", self.title, now - started
                )
                return True
            if now >= deadline:
                _LOGGER.debug(
                    "%s: snapshot settle deadline reached pending_reads=%s "
                    "dwell_remaining=%.3f quiet_remaining=%.3f (%s)",
                    self.title,
                    pending_reads,
                    dwell_remaining,
                    quiet_remaining,
                    self._connection_manager.describe(),
                )
                if dwell_remaining or quiet_remaining:
                    # The diagnostic deadline must not shorten either quiet policy.
                    deadline = now + SNAPSHOT_SETTLE_TIMEOUT_SECONDS
                    continue
                return True
            await asyncio.sleep(min(0.1, deadline - now))

    async def _async_disconnect_settled_snapshot(self, *, reason: str) -> None:
        """Recheck ownership and release one settled snapshot session."""
        if (
            self._control_hold
            or self.control.pickup_action is not None
            or self.stay_connected_override_active
            or not self._connection_manager.can_disconnect()
        ):
            return
        if not self._connection_manager.begin_close():
            return
        try:
            self._quick_update_pending = False
            self._full_update_pending = False
            self._stay_connected_override_pending = False
            self._clear_stay_connected_override()
            self._cancel_probe_timeout()
            full_update_failed = self._snapshot_waiting_for_full_update
            await self.telemetry.session_stopped(
                preserve_snapshot_values=True,
                preserve_current_values=self.scheduled_polling,
                preserve_uptime=(
                    self._preserve_disconnected_periodic_full_update_values
                    and not full_update_failed
                ),
                preserve_pv_voltage=(
                    self._preserve_disconnected_periodic_full_update_values
                    and not full_update_failed
                ),
            )
            client = self._client
            self._client = None
            self._current_samples_this_connection.clear()
            if client is not None:
                try:
                    await self._disconnect_client(client)
                except BleakError:
                    _LOGGER.debug(
                        "%s: error ending snapshot session",
                        self.title,
                        exc_info=True,
                    )
            self.async_update_listeners()
            elapsed = (
                None
                if self._snapshot_requested_at is None
                else self.hass.loop.time() - self._snapshot_requested_at
            )
            _LOGGER.info(
                "%s: snapshot connection disconnected (%s; %s)%s",
                self.title,
                reason,
                self._connection_manager.describe(),
                "" if elapsed is None else f" after {elapsed:.3f} seconds",
            )
            self._snapshot_requested_at = None
            self._snapshot_connected_at = None
            self._adaptive_holding = False
            self._adaptive_charging_hold = False
            self._snapshot_waiting_for_full_update = False
            self._sync_connection_leases()
            self._schedule_poll_interval()
        finally:
            self._connection_manager.finish_close()
            if self._snapshot_disconnect_task is asyncio.current_task():
                self._snapshot_disconnect_task = None

    @callback
    def _async_connection_lost(self) -> None:
        """Record a connection loss and update connection entities."""
        self._last_disconnected_at = self.hass.loop.time()
        full_update_failed = self._snapshot_waiting_for_full_update
        self._quick_update_pending = False
        self._full_update_pending = False
        self._poll_pending = False
        self._stay_connected_override_pending = False
        self._clear_stay_connected_override()
        self.control.notify_transport_lost()
        self._connection_manager.notify_transport_lost()
        self._sync_connection_leases()
        if self._client is not None:
            self._notify_subscriptions.pop(id(self._client), None)
        self._client = None
        self._current_samples_this_connection.clear()
        self._snapshot_waiting_for_full_update = False
        self._cancel_probe_timeout()
        self.hass.async_create_task(
            self.telemetry.session_stopped(
                preserve_snapshot_values=self.short_connection_mode,
                preserve_current_values=self.scheduled_polling,
                preserve_uptime=(
                    self._preserve_disconnected_periodic_full_update_values
                    and not full_update_failed
                ),
                preserve_pv_voltage=(
                    self._preserve_disconnected_periodic_full_update_values
                    and not full_update_failed
                ),
            )
        )
        self.async_update_listeners()
        if self.short_connection_mode:
            if self._reconnect_manual_cleanup:
                self._schedule_manual_recovery()
            else:
                self._schedule_poll_interval()
        else:
            self._schedule_reconnect_retry()

    async def _async_write_frame(self, frame: bytes) -> None:
        """Write one frame in transport order without waiting for its ACK."""
        client = self._client
        if client is None or not client.is_connected:
            raise BleakError("Skimmi is not connected")
        _LOGGER.debug("%s: protocol write raw=%s", self.title, frame.hex())
        self._last_protocol_activity_at = self.hass.loop.time()
        parsed_frames, _remaining = parse_frames(frame)
        for parsed in parsed_frames:
            _LOGGER.debug(format_protocol_frame(self.title, parsed))
        await client.write_gatt_char(WRITE_CHAR, frame, response=False)
        self._last_protocol_activity_at = self.hass.loop.time()

    @callback
    def _handle_protocol_notification(
        self, sender: object, data: bytes | bytearray
    ) -> None:
        """Route control ACKs while retaining the telemetry byte stream."""
        self._last_protocol_activity_at = self.hass.loop.time()
        self._control_protocol_buffer.extend(data)
        frames, remaining = parse_frames(bytes(self._control_protocol_buffer))
        self._control_protocol_buffer = bytearray(remaining)
        for frame in frames:
            self._frame_writer.accept_protocol_frame(frame)
            self._configuration_session.accept_protocol_frame(frame)
            self.control.accept_protocol_frame(frame)
        self.telemetry.handle_protocol_notification(sender, data)

    async def async_start_cleaning(self) -> None:
        """Connect, then start Eco without changing device configuration."""
        await self.async_start_program("eco")

    async def async_start_program(self, program: str) -> None:
        """Connect, then start the selected automatic program."""
        lease = await self._async_prepare_control_connection(ConnectionReason.CLEANING)
        try:
            await self.control.async_start_program(program)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._release_control_hold(lease)

    async def async_reboot(self) -> None:
        """Connect and request a reboot; Bluetooth disconnection is expected."""
        lease = await self._async_prepare_control_connection()
        try:
            await self.control.async_reboot()
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._release_control_hold(lease)

    async def async_stop_cleaning(self) -> None:
        """Connect, then delegate Stop to the shared control engine."""
        lease = await self._async_prepare_control_connection()
        try:
            await self.control.async_stop_cleaning()
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._release_control_hold(lease)

    async def async_manual_control(
        self,
        *,
        channel: str,
        direction: str,
        latch: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Connect, then delegate a typed manual command."""
        _LOGGER.debug(
            "%s: manual action received channel=%s direction=%s latch=%s "
            "timeout=%s connected=%s (%s)",
            self.title,
            channel,
            direction,
            latch,
            timeout,
            self.connected,
            self._connection_manager.describe(),
        )
        lease = await self._async_prepare_control_connection()
        try:
            _LOGGER.debug(
                "%s: manual action ready channel=%s direction=%s latch=%s "
                "timeout=%s state=%s",
                self.title,
                channel,
                direction,
                latch,
                timeout,
                self.manual.snapshot,
            )
            await self.control.async_manual_control(
                channel=channel,
                direction=direction,
                latch=latch,
                timeout=timeout,
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._release_control_hold(lease)

    async def async_manual_control_raw(
        self,
        *,
        right_speed: int,
        left_speed: int,
        front_speed: int,
        timeout: float = 1.0,
    ) -> None:
        """Connect, then delegate an exact bounded manual command."""
        lease = await self._async_prepare_control_connection()
        try:
            await self.control.async_manual_control_raw(
                right_speed=right_speed,
                left_speed=left_speed,
                front_speed=front_speed,
                timeout=timeout,
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._release_control_hold(lease)

    async def async_pickup_control(self, *, action: str) -> None:
        """Connect, then delegate one semantic pickup action."""
        self._pickup_pending = True
        lease: ConnectionLease | None = None
        self.async_update_listeners()
        try:
            lease = await self._async_prepare_control_connection()
            await self.control.async_pickup_control(action=action)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except Exception as err:
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(str(err)) from err
        finally:
            self._pickup_pending = False
            self._release_control_hold(lease)

    async def _async_prepare_control_connection(
        self, reason: ConnectionReason = ConnectionReason.CONTROL_PENDING
    ) -> ConnectionLease:
        """Connect on demand and return this operation's private ownership."""
        control_lease = await self._connection_manager.async_acquire(reason)
        self._control_leases.append(control_lease)
        if self.connected:
            if self.short_connection_mode:
                self._control_hold = True
                self.async_update_listeners()
            # The first caller may still be bringing this connection up. Do
            # not let later joystick updates bypass its initial status gate.
            try:
                await self._async_wait_for_system_status()
            except BaseException as err:
                await self._async_finish_failed_control_preparation(
                    control_lease, err
                )
                raise
            return control_lease
        self._control_hold = self.short_connection_mode
        self.async_update_listeners()
        self._clear_temporary_disconnect()
        self._cancel_poll_interval()
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if service_info is None:
            self._release_control_lease(control_lease)
            self._control_hold = self.short_connection_mode and bool(
                self._control_leases
            )
            self.async_update_listeners()
            raise HomeAssistantError("No current Skimmi advertisement is available")
        self._last_service_info = service_info
        if self.short_connection_mode:
            self._probe_ready = True
        self._snapshot_requested_at = self.hass.loop.time()
        try:
            await self._async_poll_device(service_info)
            if not self.connected:
                raise HomeAssistantError("Could not connect to Skimmi")
            await self._async_wait_for_system_status()
        except BaseException as err:
            await self._async_finish_failed_control_preparation(control_lease, err)
            raise
        return control_lease

    async def _async_finish_failed_control_preparation(
        self, lease: ConnectionLease, err: BaseException
    ) -> None:
        """Release a failed preparation and reset a silent status session."""
        self._release_control_lease(lease)
        self._control_hold = self.short_connection_mode and bool(self._control_leases)
        self.async_update_listeners()

        if (
            isinstance(err, ControlAckTimeout)
            and not self._system_status_updated.is_set()
            and self.connected
            and not self._control_leases
        ):
            try:
                await self._async_reset_control_transport("initial_status_timeout")
            except Exception:
                _LOGGER.exception(
                    "%s: failed to reset Bluetooth after initial status timeout",
                    self.title,
                )
            return

        self._evaluate_snapshot_connection()

    async def _async_wait_for_system_status(self) -> None:
        """Wait for the initial HASS telemetry snapshot status."""
        if self._system_status_updated.is_set():
            return
        try:
            async with asyncio.timeout(ACK_TIMEOUT_SECONDS):
                await self._system_status_updated.wait()
        except TimeoutError as err:
            raise ControlAckTimeout(
                "Timed out waiting for Skimmi system status"
            ) from err

    @callback
    def _log_connection_leases(self) -> None:
        """Log ownership periodically without generating device traffic."""
        if self._lease_log_timer is not None:
            self._lease_log_timer.cancel()
            self._lease_log_timer = None
        if self._shutdown_started or not self.connected:
            return
        _LOGGER.debug(
            "%s: connection leases reason=%s (%s) leases=[%s]",
            self.title,
            self.connection_reason,
            self._connection_manager.describe(),
            self._connection_manager.describe_leases(),
        )
        self._lease_log_timer = self.hass.loop.call_later(
            CONNECTION_LEASE_LOG_INTERVAL_SECONDS, self._log_connection_leases
        )

    @callback
    def _handle_connection_lease_released(self) -> None:
        """Reevaluate idle teardown after the owning operation has completed."""
        if not self._shutdown_started:
            self.hass.loop.call_soon(self._publish_connection_lease_release)

    @callback
    def _publish_connection_lease_release(self) -> None:
        """Publish ownership after response callbacks finish updating state."""
        if self._shutdown_started:
            return
        self._evaluate_snapshot_connection()
        self.async_update_listeners()

    @callback
    def _release_control_hold(self, lease: ConnectionLease | None) -> None:
        if lease is not None:
            self._release_control_lease(lease)
        if not self.short_connection_mode:
            return
        self._control_hold = bool(self._control_leases)
        self.async_update_listeners()
        self._evaluate_snapshot_connection()

    @callback
    def _release_control_lease(self, lease: ConnectionLease) -> None:
        """Release one failed or completed control preparation lease."""
        try:
            self._control_leases.remove(lease)
        except ValueError:
            pass
        lease.release()

    @callback
    def _handle_control_change(self) -> None:
        self._sync_connection_leases()
        self._evaluate_snapshot_connection()
        self.async_update_listeners()

    @callback
    def _handle_manual_cleanup_change(self, active: bool) -> None:
        self._manual_cleanup_active = active
        self._sync_connection_leases()

    @callback
    def _handle_debug_message(self, record: DebugLogMessage) -> None:
        """Expose received firmware messages for user-defined automations."""
        registry = dr.async_get(self.hass)
        connection = (dr.CONNECTION_BLUETOOTH, self.configured_address)
        device = next(
            (
                device
                for device in dr.async_entries_for_config_entry(
                    registry, self._config_entry_id
                )
                if connection in device.connections
            ),
            None,
        )
        self.hass.bus.async_fire(
            EVENT_DEBUG_MESSAGE,
            {
                "device_id": device.id if device is not None else None,
                "address": self.configured_address,
                "severity": {"I": "info", "W": "warning", "E": "error"}[
                    record.severity
                ],
                "firmware_timestamp_ms": record.firmware_timestamp_ms,
                "facility": record.facility,
                "message": record.message,
            },
        )

    @callback
    def _handle_sensor_update(self, _update: SensorUpdate) -> None:
        """Refresh HA telemetry entities after a shared-engine publication."""
        if _update.key in CURRENT_SENSOR_KEYS:
            if _update.available and self.connected:
                self._current_samples_this_connection.add(_update.key)
            elif not _update.available:
                self._current_samples_this_connection.discard(_update.key)
        self.async_update_listeners()

    @callback
    def _handle_system_status(
        self, status: SystemStatus, response_latency: float | None = None
    ) -> None:
        """Forward status to control, then update HASS connection policy."""
        self._track_post_activity_hold(status)
        self.control.accept_system_status(status)
        self._sync_connection_leases()
        self._record_scheduled_state_freshness()
        self._system_status_updated.set()
        if self.short_connection_mode:
            self._snapshot_status_received = True
            received_at = self.telemetry._wall_clock()
            if response_latency is not None:
                _LOGGER.debug(
                    "%s: status response after %.3f seconds",
                    self.title,
                    response_latency,
                )
            self._cycle_poll_status = (status, received_at)
            self._complete_cycle_poll()
        self._evaluate_snapshot_connection()
        self._sync_connection_leases()
        self.async_update_listeners()

    @callback
    def _track_post_activity_hold(self, status: SystemStatus) -> None:
        """Hold this link once after observed robot activity returns to idle."""
        if (
            not self.short_connection_mode
            or not self.connected
            or self._shutdown_started
            or self._temporary_disconnect_until is not None
        ):
            return
        if status.operating_mode in {"manual", "pickup", "cleaning"}:
            self._activity_seen = True
            self._clear_post_activity_hold()
        elif status.operating_mode == "idle" and self._activity_seen:
            self._activity_seen = False
            if not self._post_activity_hold_seconds:
                return
            self._post_activity_lease = self._connection_manager.acquire(
                ConnectionReason.POST_ACTIVITY
            )
            self._post_activity_cancel = async_call_later(
                self.hass, self._post_activity_hold_seconds, self._expire_post_activity_hold
            )
            _LOGGER.info("%s: holding connection after activity ended", self.title)

    @callback
    def _expire_post_activity_hold(self, _now: datetime) -> None:
        self._post_activity_cancel = None
        self._clear_post_activity_hold()
        _LOGGER.info("%s: post-activity connection hold complete", self.title)

    @callback
    def _clear_post_activity_hold(self) -> None:
        if self._post_activity_cancel is not None:
            self._post_activity_cancel()
            self._post_activity_cancel = None
        if self._post_activity_lease is not None:
            self._post_activity_lease.release()
            self._post_activity_lease = None

    def _begin_cycle_poll(self) -> None:
        """Advance attempts, including failures, independently of poll duration."""
        self._previous_cycle_poll = self._completed_cycle_poll
        self._completed_cycle_poll = None
        self._cycle_poll_status = None
        self._cycle_poll_counter = None
        self._snapshot_battery_received = False
        self._snapshot_status_received = False

    @callback
    def _handle_cycle_poll_counter(self, info: DeviceInfoTelemetry) -> None:
        """Use a fresh counter reply from this poll, regardless of reply order."""
        if self.short_connection_mode:
            self._cycle_poll_counter = info.cleaning_cycle_counter
            self._complete_cycle_poll()

    def _complete_cycle_poll(self) -> None:
        """Infer a start only across two consecutive complete poll attempts."""
        if (
            not self.short_connection_mode
            or self._completed_cycle_poll is not None
            or self._cycle_poll_status is None
            or self._cycle_poll_counter is None
            or not self._snapshot_battery_received
            or self._snapshot_waiting_for_full_update
        ):
            return
        status, received_at = self._cycle_poll_status
        counter = self._cycle_poll_counter
        self._completed_cycle_poll = (status, counter, received_at)
        previous = self._previous_cycle_poll
        if previous is None:
            return
        previous_status, previous_counter, previous_at = previous
        if (
            previous_status.operating_mode == "idle"
            and status.operating_mode == "cleaning"
            and status.cleaning_program == "eco"
            and counter == previous_counter + 1
        ):
            midpoint = previous_at + (received_at - previous_at) / 2
            self.telemetry.seed_estimated_cycle_completion(status, midpoint)

    async def _async_reset_control_transport(
        self, reason: str = "control_ack_timeout"
    ) -> None:
        _LOGGER.warning(
            "%s: resetting Bluetooth after control transport failure (%s; %s)",
            self.title,
            reason,
            self._connection_manager.describe(),
        )
        client = self._client
        self._client = None
        self._stay_connected_override_pending = False
        self._clear_stay_connected_override()
        self._quick_update_pending = False
        self._full_update_pending = False
        self._poll_pending = False
        self._current_samples_this_connection.clear()
        self.control.notify_transport_lost()
        self._connection_manager.notify_transport_lost()
        self._sync_connection_leases()
        await self.telemetry.session_stopped(
            preserve_snapshot_values=True,
            preserve_current_values=self.scheduled_polling,
            preserve_uptime=self._preserve_disconnected_periodic_full_update_values,
            preserve_pv_voltage=self._preserve_disconnected_periodic_full_update_values,
        )
        if client is not None:
            try:
                await self._disconnect_client(client)
            except BleakError:
                _LOGGER.debug(
                    "%s: error resetting control transport", self.title, exc_info=True
                )
        self.async_update_listeners()
        if self.short_connection_mode:
            self._schedule_poll_interval()
        else:
            self._schedule_reconnect_retry()

    async def _async_reset_from_telemetry(self, reason: ResetReason) -> None:
        """Drop a stale BLE connection and let the coordinator reconnect."""
        if reason == "log_timeout" and (
            self._connection_manager.manual_held
            or self.manual.snapshot.active
            or self.control.manual_status_observed
        ):
            _LOGGER.warning(
                "%s: battery log telemetry is stale; keeping the manual Bluetooth "
                "session connected (%s)",
                self.title,
                self._connection_manager.describe(),
            )
            return
        if reason == "log_timeout":
            _LOGGER.warning(
                "%s: battery log telemetry is stale; resetting Bluetooth connection once",
                self.title,
            )
        else:
            _LOGGER.warning(
                "%s: telemetry poll responses are stale; resetting Bluetooth connection",
                self.title,
            )
        client = self._client
        self._client = None
        self._stay_connected_override_pending = False
        self._clear_stay_connected_override()
        self._quick_update_pending = False
        self._full_update_pending = False
        self._poll_pending = False
        self._current_samples_this_connection.clear()
        self.control.notify_transport_lost()
        self._connection_manager.notify_transport_lost()
        self._sync_connection_leases()
        await self.telemetry.session_stopped(
            preserve_snapshot_values=self.short_connection_mode,
            preserve_current_values=self.scheduled_polling,
            preserve_uptime=(
                self._preserve_disconnected_periodic_full_update_values
                and reason != "log_timeout"
            ),
            preserve_pv_voltage=(
                self._preserve_disconnected_periodic_full_update_values
                and reason != "log_timeout"
            ),
        )
        try:
            if client is not None:
                try:
                    await self._disconnect_client(client)
                except (BleakError, TimeoutError):
                    _LOGGER.debug(
                        "%s: error while resetting stale connection",
                        self.title,
                        exc_info=True,
                    )
        finally:
            self.async_update_listeners()
            if self.short_connection_mode:
                self._schedule_poll_interval()
            else:
                self._schedule_reconnect_retry()

    async def async_shutdown(self) -> None:
        """Stop Bluetooth callbacks and disconnect the robot."""
        if self._shutdown_started:
            return
        self._shutdown_started = True
        if self._lease_log_timer is not None:
            self._lease_log_timer.cancel()
            self._lease_log_timer = None
        await self._connection_manager.async_cancel_pending()
        if self._advertisement_rssi_stale_cancel is not None:
            self._advertisement_rssi_stale_cancel()
            self._advertisement_rssi_stale_cancel = None
        self._advertisement_rssi_available = False
        self._cancel_reconnect_retry()
        self._cancel_poll_interval()
        self._cancel_probe_timeout()
        if self._scheduled_state_stale_cancel is not None:
            self._scheduled_state_stale_cancel()
            self._scheduled_state_stale_cancel = None
        if self._temporary_disconnect_cancel is not None:
            self._temporary_disconnect_cancel()
            self._temporary_disconnect_cancel = None
        self._temporary_disconnect_until = None
        self._stay_connected_override_pending = False
        self._clear_stay_connected_override()
        self._quick_update_pending = False
        self._full_update_pending = False
        self._manual_full_update_requested = False
        self._pickup_pending = False
        self._poll_pending = False
        self._async_stop()
        if self._address_recovery_scan_task is not None:
            self._address_recovery_scan_task.cancel()
            await asyncio.gather(self._address_recovery_scan_task, return_exceptions=True)
            self._address_recovery_scan_task = None
        if self._snapshot_disconnect_task is not None:
            self._snapshot_disconnect_task.cancel()
            await asyncio.gather(self._snapshot_disconnect_task, return_exceptions=True)
            self._snapshot_disconnect_task = None
        await self.control.async_shutdown()
        await self.telemetry.session_stopped()
        client = self._client
        self._client = None
        self._current_samples_this_connection.clear()
        if client is not None:
            try:
                await self._disconnect_client(client)
            except BleakError:
                _LOGGER.debug(
                    "%s: error while disconnecting", self.title, exc_info=True
                )
