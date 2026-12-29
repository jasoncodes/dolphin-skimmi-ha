"""Dependency-free Skimmi telemetry models, parsers, and update engine."""

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from .connection_manager import (
    ConnectionLease,
    ConnectionLifecycleManager,
    ConnectionReason,
)

_LOGGER = logging.getLogger("dolphin_skimmi")


AUTOMATIC_CLEANING_PROGRAMS = frozenset(
    {"edge_free", "eco", "leaves", "edge"}
)


BATTERY_LOG_RE = re.compile(
    r"Bat:\s+v\s+(?P<voltage>-?\d+),\s+curr\s+(?P<current>-?\d+),\s+"
    r"temp\s+(?P<temperature>-?\d+),\s+soc\s+(?P<soc>-?\d+),\s+"
    r"pv\s+(?P<pv>-?\d+),\s+chgCur\s+(?P<charge_current>-?\d+)"
)


@dataclass(frozen=True)
class BatteryTelemetry:
    """Battery values parsed from a plaintext Skimmi debug line."""

    voltage_v: float
    consumption_current_a: float
    temperature_c: float
    soc_percent: int
    pv_voltage_v: float | None
    charge_current_a: float | None

    @property
    def battery_voltage(self) -> float:
        """Return the battery voltage in volts."""
        return self.voltage_v

    @property
    def consumption_current(self) -> float:
        """Return the reported consumption current in amperes."""
        return self.consumption_current_a

    @property
    def battery_temperature(self) -> float:
        """Return the battery temperature in degrees Celsius."""
        return self.temperature_c

    @property
    def battery_soc(self) -> int:
        """Return the battery state of charge in percent."""
        return self.soc_percent

    @property
    def pv_voltage(self) -> float | None:
        """Return the PV/input voltage in volts."""
        return self.pv_voltage_v

    @property
    def charge_current(self) -> float | None:
        """Return the charge current in amperes."""
        return self.charge_current_a


@dataclass(frozen=True)
class DeviceInfoTelemetry:
    """Counters decoded from a ``0x0013`` device-information response."""

    pcb_operating_hours: int
    pcb_operating_minutes: int
    cleaning_cycle_counter: int
    charging_counter: int
    software_version_major: int | None = None
    software_version_minor: int | None = None

    @property
    def software_version(self) -> str | None:
        """Return the cleaner software version reported by the device."""
        if self.software_version_major is None or self.software_version_minor is None:
            return None
        return f"{self.software_version_major}.{self.software_version_minor:02d}"


@dataclass(frozen=True)
class DebugLogMessage:
    """One checksum-valid structured firmware log record."""

    severity: Literal["I", "W", "E"]
    firmware_timestamp_ms: int
    facility: str
    message: str


@dataclass(frozen=True)
class SystemStatus:
    """Fields decoded from a strict ``0x0107`` response."""

    main_state: int
    charge_flags: int
    cycle_duration_minutes: int
    cycle_type: int
    operation_type: int
    error_code: int
    reported_soc: int

    @property
    def operating_state(self) -> str:
        """Return the stable user-facing main-state label."""
        return {
            0: "initializing",
            2: "active",
            4: "finishing",
            7: "idle",
        }.get(self.main_state, f"unknown_{self.main_state}")

    @property
    def charge_source(self) -> str:
        """Return the charge source represented by the status flags."""
        source_bits = self.charge_flags & 0x06
        if source_bits == 0:
            return "not_charging"
        if source_bits == 0x02:
            return "ac_adapter"
        if source_bits == 0x04:
            return "solar"
        return f"unknown_0x{self.charge_flags:02x}"

    @property
    def cleaning_program(self) -> str:
        """Return the best-known cleaning-program label."""
        if self.cycle_type == 5:
            return "pickup"
        if self.cycle_type == 8:
            return "manual"
        return {
            0: "edge_free",
            0x11: "eco",
            0x20: "leaves",
            0x21: "edge",
        }.get(
            self.operation_type,
            f"unknown_cycle_0x{self.cycle_type:02x}_operation_0x{self.operation_type:02x}",
        )

    @property
    def automatic_cleaning_program(self) -> str | None:
        """Return an automatic program, excluding manual control contexts."""
        program = self.cleaning_program
        if program in AUTOMATIC_CLEANING_PROGRAMS:
            return program
        return None

    @property
    def is_automatic_program(self) -> bool:
        """Return whether this status represents an automatic program."""
        return self.automatic_cleaning_program is not None

    @property
    def operating_mode(self) -> str | None:
        """Return the high-level operating mode for frontend presentation."""
        if self.cleaning_program == "manual":
            return "manual"
        if self.cleaning_program == "pickup":
            return "pickup"
        if not self.is_automatic_program:
            return None
        if self.operating_state == "idle":
            return "idle"
        if self.operating_state in {"initializing", "active", "finishing"}:
            return "cleaning"
        return None


@dataclass(frozen=True)
class _CycleContinuity:
    """Cycle estimate retained across a transient telemetry disconnect."""

    completion_time: datetime
    duration_minutes: int
    cleaning_cycle_counter: int


class SensorKey:
    """Stable keys shared by the CLI and Home Assistant frontends."""

    BATTERY_VOLTAGE = "battery_voltage"
    CONSUMPTION_CURRENT = "consumption_current"
    BATTERY_TEMPERATURE = "battery_temperature"
    BATTERY_SOC = "battery_soc"
    PV_VOLTAGE = "pv_voltage"
    CHARGE_CURRENT = "charge_current"
    DEVICE_UPTIME = "device_uptime"
    OPERATING_STATE = "operating_state"
    OPERATING_MODE = "operating_mode"
    CHARGE_SOURCE = "charge_source"
    CYCLE_DURATION = "cycle_duration"
    CYCLE_COMPLETION_TIME = "cycle_completion_time"
    CLEANING_PROGRAM = "cleaning_program"
    ERROR_CODE = "error_code"
    LAST_QUICK_UPDATE = "last_quick_update"
    LAST_FULL_UPDATE = "last_full_update"
    SOFTWARE_VERSION = "software_version"
    PCB_OPERATING_HOURS = "pcb_operating_hours"
    CLEANING_CYCLE_COUNTER = "cleaning_cycle_counter"
    CHARGING_COUNTER = "charging_counter"
    MOTOR_FAULT_RATE = "motor_fault_rate"


ResetReason = Literal["log_timeout", "poll_timeout"]
RequestOrigin = Literal["snapshot", "full_update", "status_event", "direct"]
PendingRequest = tuple[float, int, RequestOrigin]

_SNAPSHOT_OPCODES = ("1300", "0701", "0d00")


@dataclass(frozen=True)
class SensorUpdate:
    """A sensor state or availability publication from the engine."""

    key: str
    value: object | None
    previous_value: object | None
    available: bool
    previously_available: bool
    source: Literal["log", "poll"]
    received_at: datetime


_SENSOR_KEYS = (
    SensorKey.BATTERY_VOLTAGE,
    SensorKey.CONSUMPTION_CURRENT,
    SensorKey.BATTERY_TEMPERATURE,
    SensorKey.BATTERY_SOC,
    SensorKey.PV_VOLTAGE,
    SensorKey.CHARGE_CURRENT,
    SensorKey.DEVICE_UPTIME,
    SensorKey.OPERATING_STATE,
    SensorKey.OPERATING_MODE,
    SensorKey.CHARGE_SOURCE,
    SensorKey.CYCLE_DURATION,
    SensorKey.CYCLE_COMPLETION_TIME,
    SensorKey.CLEANING_PROGRAM,
    SensorKey.ERROR_CODE,
    SensorKey.LAST_QUICK_UPDATE,
    SensorKey.LAST_FULL_UPDATE,
    SensorKey.SOFTWARE_VERSION,
    SensorKey.PCB_OPERATING_HOURS,
    SensorKey.CLEANING_CYCLE_COUNTER,
    SensorKey.CHARGING_COUNTER,
    SensorKey.MOTOR_FAULT_RATE,
)

LOG_BATTERY_SENSOR_KEYS = frozenset(
    {
        SensorKey.BATTERY_VOLTAGE,
        SensorKey.CONSUMPTION_CURRENT,
        SensorKey.BATTERY_TEMPERATURE,
        SensorKey.BATTERY_SOC,
        SensorKey.PV_VOLTAGE,
        SensorKey.CHARGE_CURRENT,
        SensorKey.DEVICE_UPTIME,
    }
)

CURRENT_SENSOR_KEYS = frozenset(
    {SensorKey.CONSUMPTION_CURRENT, SensorKey.CHARGE_CURRENT}
)

DISCONNECTED_SNAPSHOT_SENSOR_KEYS = frozenset(
    {
        SensorKey.BATTERY_VOLTAGE,
        SensorKey.BATTERY_TEMPERATURE,
        SensorKey.BATTERY_SOC,
        SensorKey.OPERATING_STATE,
        SensorKey.OPERATING_MODE,
        SensorKey.CHARGE_SOURCE,
        SensorKey.CYCLE_DURATION,
        SensorKey.CYCLE_COMPLETION_TIME,
        SensorKey.CLEANING_PROGRAM,
        SensorKey.ERROR_CODE,
        SensorKey.LAST_QUICK_UPDATE,
        SensorKey.LAST_FULL_UPDATE,
        SensorKey.SOFTWARE_VERSION,
        SensorKey.PCB_OPERATING_HOURS,
        SensorKey.CLEANING_CYCLE_COUNTER,
        SensorKey.CHARGING_COUNTER,
    }
)


def parse_battery_message(message: str) -> BatteryTelemetry | None:
    """Parse only a complete six-field battery message."""
    match = BATTERY_LOG_RE.fullmatch(message)
    if match is None:
        return None
    return BatteryTelemetry(
        voltage_v=int(match["voltage"]) / 1000,
        consumption_current_a=int(match["current"]) / 1000,
        temperature_c=int(match["temperature"]) / 10,
        soc_percent=int(match["soc"]),
        pv_voltage_v=int(match["pv"]) / 1000,
        charge_current_a=int(match["charge_current"]) / 1000,
    )


class TelemetryEngine:
    """Consume Skimmi notifications and publish frontend-neutral updates."""

    FALLBACK_SECONDS = 60.0
    STALE_SECONDS = 120.0
    RECOVERY_SECONDS = 300.0
    RECOVERY_RETRY_SECONDS = 30.0
    MOTOR_FAULT_WINDOW_SECONDS = 10.0

    def __init__(
        self,
        *,
        send_frame: Callable[[bytes], Awaitable[None]],
        reset_connection: Callable[[ResetReason], Awaitable[None]],
        on_sensor_update: Callable[[SensorUpdate], None] | None = None,
        on_debug_message: Callable[[DebugLogMessage], None] | None = None,
        on_system_status: Callable[[SystemStatus, float | None], None] | None = None,
        on_battery_log: Callable[[], None] | None = None,
        on_device_info: Callable[[DeviceInfoTelemetry], None] | None = None,
        on_battery_snapshot: (
            Callable[[BatteryTelemetry, float | None], None] | None
        ) = None,
        on_status_request: Callable[[], None] | None = None,
        on_recovery_change: Callable[[], None] | None = None,
        should_refresh_after_battery_log: Callable[[], bool] | None = None,
        on_session_stopped: Callable[[bool], Awaitable[None]] | None = None,
        acquire_lease: Callable[[ConnectionReason], ConnectionLease] | None = None,
        monotonic: Callable[[], float] | None = None,
        wall_clock: Callable[[], datetime] | None = None,
        title: str = "Skimmi",
    ) -> None:
        """Initialize the engine with transport and presentation callbacks."""
        self._send_frame = send_frame
        self._reset_connection = reset_connection
        self._on_sensor_update = on_sensor_update
        self._on_debug_message = on_debug_message
        self._on_system_status = on_system_status
        self._on_device_info = on_device_info
        self._on_battery_log = on_battery_log
        self._should_refresh_after_battery_log = should_refresh_after_battery_log
        self._on_battery_snapshot = on_battery_snapshot
        self._on_status_request = on_status_request
        self._on_recovery_change = on_recovery_change
        self._on_session_stopped = on_session_stopped
        self._title = title
        self._acquire_lease = acquire_lease or ConnectionLifecycleManager().acquire
        self._request_leases: dict[int, tuple[ConnectionLease, asyncio.TimerHandle]] = {}
        self._monotonic = monotonic or time.monotonic
        self._wall_clock = wall_clock or (lambda: datetime.now(UTC))
        self._values: dict[str, object | None] = {key: None for key in _SENSOR_KEYS}
        self._available: dict[str, bool] = {key: False for key in _SENSOR_KEYS}
        self._sources: dict[str, str] = {}
        self._debug_decoder = None
        self._protocol_buffer = bytearray()
        self._started_at: float | None = None
        self._last_snapshot_at: float | None = None
        self._last_battery_log_at: float | None = None
        self._last_fallback_at: float | None = None
        self._debug_generation = 0
        self._session_id = 0
        self._pending: dict[str, list[PendingRequest]] = {
            "0d00": [], "0701": [], "1300": []
        }
        self._reset_requested = False
        self._recovery_lease: ConnectionLease | None = None
        self._recovery_started_at: float | None = None
        self._recovery_reason: ResetReason = "poll_timeout"
        self._recovery_missing: set[str] = set()
        self._recovery_last_request: dict[str, float] = {}
        self._reset_tasks: set[asyncio.Task[None]] = set()
        self._log_recovery_attempted = False
        self._scheduler_task: asyncio.Task[None] | None = None
        self._previous_operating_state: str | None = None
        self._previous_cycle_duration: int | None = None
        self._cycle_estimate_valid = False
        self._cycle_active_seen = False
        self._saved_completion: tuple[datetime, int] | None = None
        self.cycle_completion_counter: int | None = None
        self._cycle_continuity: _CycleContinuity | None = None
        self._reconnect_status: SystemStatus | None = None
        self._reconnect_cleaning_cycle_counter: int | None = None
        self._log_only = False
        self._motor_fault_times: deque[float] = deque()

    @property
    def recovering(self) -> bool:
        """Return whether the current transport is being given time to recover."""
        return self._recovery_lease is not None

    def start_recovery(self, trigger: str, reason: ResetReason = "poll_timeout") -> None:
        """Hold this session for a bounded recovery window, without extending it."""
        if self._started_at is None or self._log_only or self.recovering:
            return
        self._recovery_lease = self._acquire_lease(ConnectionReason.RECOVERY)
        self._recovery_started_at = self._monotonic()
        self._recovery_reason = reason
        self._reset_requested = True
        self._recovery_missing = {"0d00", "0701", "1300"}
        self._recovery_last_request.clear()
        self.expire_pending_requests()
        _LOGGER.warning(
            "%s: recovery hold started trigger=%s deadline=%.0fs retry=%.0fs",
            self._title, trigger, self.RECOVERY_SECONDS, self.RECOVERY_RETRY_SECONDS,
        )
        if self._on_recovery_change is not None:
            self._on_recovery_change()

    def _end_recovery(self, outcome: str) -> None:
        if not self.recovering:
            return
        lease = self._recovery_lease
        assert lease is not None and self._recovery_started_at is not None
        elapsed = self._monotonic() - self._recovery_started_at
        missing = ",".join(sorted(self._recovery_missing)) or "none"
        self._recovery_lease = None
        self._recovery_started_at = None
        self._recovery_missing.clear()
        self._recovery_last_request.clear()
        _LOGGER.info(
            "%s: recovery hold ended outcome=%s elapsed=%.1fs missing=%s",
            self._title, outcome, elapsed, missing,
        )
        lease.release()
        if self._on_recovery_change is not None:
            self._on_recovery_change()

    def _recovery_response(self, opcode: str, *, valid: bool = True) -> None:
        if not self.recovering:
            return
        if valid:
            self._recovery_missing.discard(opcode)
        else:
            self._recovery_missing.add(opcode)
        if not self._recovery_missing:
            self._reset_requested = False
            self._last_snapshot_at = self._monotonic()
            self._end_recovery("valid telemetry restored")

    @staticmethod
    def _plausible_battery(battery: BatteryTelemetry) -> bool:
        # Treat zero SoC as suspect too: hold the link for observation, even
        # though a genuinely exhausted battery can also report zero.
        return 8.0 <= battery.voltage_v <= 15.0 and 0 < battery.soc_percent <= 100

    @property
    def values(self) -> dict[str, object | None]:
        """Return a copy of the current native sensor values."""
        return dict(self._values)

    @property
    def availability(self) -> dict[str, bool]:
        """Return a copy of current entity availability."""
        return dict(self._available)

    def invalidate_robot_state(
        self, *, preserve_keys: frozenset[str] = frozenset()
    ) -> None:
        """Mark robot-derived values unavailable without discarding them."""
        received_at = self._wall_clock()
        for key in _SENSOR_KEYS:
            if key in preserve_keys or not self._available[key]:
                continue
            self._available[key] = False
            if self._on_sensor_update is not None:
                value = self._values[key]
                self._on_sensor_update(
                    SensorUpdate(
                        key=key,
                        value=value,
                        previous_value=value,
                        available=False,
                        previously_available=True,
                        source="poll",
                        received_at=received_at,
                    )
                )

    async def session_started(self, *, log_only: bool = False) -> None:
        """Start a fresh normal or debug-log-only telemetry session."""
        from .protocol import DebugEnvelopeDecoder

        self._end_recovery("session replaced")
        self._motor_fault_times.clear()
        self._session_id += 1
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        self._debug_decoder = DebugEnvelopeDecoder()
        self._protocol_buffer.clear()
        self._started_at = self._monotonic()
        self._last_snapshot_at = None
        self._last_battery_log_at = None
        self._last_fallback_at = None
        self._debug_generation = 0
        self._release_request_leases()
        self._pending = {"0d00": [], "0701": [], "1300": []}
        self._reset_requested = False
        self._previous_operating_state = None
        self._previous_cycle_duration = None
        self._cycle_estimate_valid = False
        self._cycle_active_seen = False
        self._reconnect_status = None
        self._reconnect_cleaning_cycle_counter = None
        self._log_only = log_only
        self._publish_motor_fault_count()
        if not log_only:
            await self._request_snapshot()
        self._scheduler_task = asyncio.create_task(self._schedule_deadlines())

    async def session_stopped(
        self,
        *,
        preserve_log_values: bool = False,
        preserve_snapshot_values: bool = False,
        preserve_current_values: bool = False,
        preserve_uptime: bool = False,
        preserve_pv_voltage: bool = False,
    ) -> None:
        """Stop scheduling and optionally retain sampled telemetry values."""
        completion_time = self._values.get(SensorKey.CYCLE_COMPLETION_TIME)
        cleaning_cycle_counter = self._values.get(SensorKey.CLEANING_CYCLE_COUNTER)
        if (
            self._cycle_estimate_valid
            and self._previous_operating_state in {"active", "finishing"}
            and isinstance(completion_time, datetime)
            and isinstance(self._previous_cycle_duration, int)
            and isinstance(cleaning_cycle_counter, int)
        ):
            self._cycle_continuity = _CycleContinuity(
                completion_time=completion_time,
                duration_minutes=self._previous_cycle_duration,
                cleaning_cycle_counter=cleaning_cycle_counter,
            )
        else:
            self._cycle_continuity = None
        self._session_id += 1
        self._started_at = None
        self._end_recovery("transport stopped")
        self._last_battery_log_at = None
        self._last_fallback_at = None
        self._release_request_leases()
        self._pending = {"0d00": [], "0701": [], "1300": []}
        self._protocol_buffer.clear()
        self._debug_decoder = None
        self._previous_operating_state = None
        self._previous_cycle_duration = None
        self._cycle_estimate_valid = False
        self._cycle_active_seen = False
        self._log_only = False
        self._last_snapshot_at = None
        current_task = asyncio.current_task()
        reset_tasks = [task for task in self._reset_tasks if task is not current_task]
        for task in reset_tasks:
            task.cancel()
        if reset_tasks:
            await asyncio.gather(*reset_tasks, return_exceptions=True)
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
            self._scheduler_task = None
        now = self._wall_clock()
        for key in _SENSOR_KEYS:
            if preserve_log_values and key in LOG_BATTERY_SENSOR_KEYS:
                continue
            if preserve_snapshot_values and key in DISCONNECTED_SNAPSHOT_SENSOR_KEYS:
                continue
            if preserve_current_values and key in CURRENT_SENSOR_KEYS:
                continue
            if preserve_uptime and key == SensorKey.DEVICE_UPTIME:
                continue
            if preserve_pv_voltage and key == SensorKey.PV_VOLTAGE:
                continue
            self._publish(key, None, available=False, source="poll", received_at=now)
        if self._on_session_stopped is not None:
            await self._on_session_stopped(preserve_snapshot_values)

    def handle_debug_notification(self, _sender: object, data: bytes | bytearray) -> None:
        """Consume a debug notification from the BLE callback."""
        from .protocol import decode_debug_notification, decode_structured_debug_message

        raw = bytes(data)
        _LOGGER.debug(
            "%s: debug notify raw=%s text=%r",
            self._title,
            raw.hex(),
            decode_debug_notification(raw),
        )
        if self._debug_decoder is None:
            _LOGGER.debug("Ignoring debug notification outside an active session")
            return

        for payload in self._debug_decoder.feed(data):
            received_at = self._wall_clock()
            _LOGGER.debug(
                "%s: debug payload raw=%s text=%r",
                self._title,
                payload.hex(),
                decode_debug_notification(payload),
            )
            record = decode_structured_debug_message(payload)
            if record is None:
                _LOGGER.debug(
                    "%s: checksum-valid debug payload was not structured: %r",
                    self._title,
                    payload,
                )
                continue
            _LOGGER.debug(
                "%s: firmware %s timestamp=%s facility=%s message=%s",
                self._title,
                record.severity,
                record.firmware_timestamp_ms,
                record.facility,
                record.message,
            )
            if self._on_debug_message is not None:
                self._on_debug_message(record)
            if record.facility == "Detection" and re.fullmatch(
                r"Motor fault motor index \d+ with fault \d+", record.message
            ):
                now = self._monotonic()
                self._motor_fault_times.append(now)
                self._publish_motor_fault_count()
            if record.severity != "I" or record.facility != "Manager":
                continue
            battery = parse_battery_message(record.message)
            if battery is None:
                continue
            self._accept_debug_battery(
                battery, record.firmware_timestamp_ms, received_at
            )

    def handle_protocol_notification(self, _sender: object, data: bytes | bytearray) -> None:
        """Consume binary notifications and apply telemetry responses."""
        raw = bytes(data)
        _LOGGER.debug("%s: protocol notify raw=%s", self._title, raw.hex())
        if self._started_at is None:
            _LOGGER.debug("Ignoring protocol notification outside an active session")
            return
        from .protocol import (
            format_protocol_frame,
            parse_battery_response,
            parse_device_info_response,
            parse_frames,
            parse_system_status,
        )

        self._protocol_buffer.extend(data)
        frames, remaining = parse_frames(bytes(self._protocol_buffer))
        self._protocol_buffer = bytearray(remaining)
        if not frames:
            return
        for frame in frames:
            _LOGGER.debug(format_protocol_frame(self._title, frame))
            if frame.opcode == "0d00":
                battery = parse_battery_response(frame)
                if battery is None:
                    _LOGGER.debug(
                        "%s: rejected 0x000D response during decoding",
                        self._title,
                    )
                    continue
                _LOGGER.debug(
                    "%s: decoded 0x000D battery=%r",
                    self._title,
                    battery,
                )
                request = self._take_pending("0d00")
                if request is None:
                    _LOGGER.debug("Ignoring unsolicited 0x000D response")
                    continue
                self._accept_polled_battery(
                    battery,
                    request[1],
                    max(0.0, self._monotonic() - request[0]),
                )
            elif frame.opcode == "1300":
                info = parse_device_info_response(frame)
                if info is None:
                    continue
                request = self._take_pending("1300")
                if request is not None:
                    self._accept_device_info(info)
            elif frame.opcode == "0701":
                status = parse_system_status(frame)
                if status is None:
                    _LOGGER.debug(
                        "%s: rejected 0x0107 response during decoding",
                        self._title,
                    )
                    continue
                _LOGGER.debug(
                    "%s: decoded 0x0107 status=%r operating_state=%s "
                    "charge_source=%s cleaning_program=%s",
                    self._title,
                    status,
                    status.operating_state,
                    status.charge_source,
                    status.cleaning_program,
                )
                # The robot also emits status when a physical control changes
                # its state, so every valid report is authoritative telemetry.
                request = self._take_pending("0701")
                response_latency = (
                    None
                    if request is None
                    else max(0.0, self._monotonic() - request[0])
                )
                self._accept_system_status(status, response_latency)
                self._recovery_response("0701", valid=0 < status.reported_soc <= 100)
                if request is None or request[2] not in {
                    "snapshot",
                    "full_update",
                }:
                    self._ensure_battery_request()

    def _publish_motor_fault_count(self) -> None:
        """Expire observed faults even when no new fault records arrive."""
        now = self._monotonic()
        while self._motor_fault_times and (
            now - self._motor_fault_times[0] >= self.MOTOR_FAULT_WINDOW_SECONDS
        ):
            self._motor_fault_times.popleft()
        count = len(self._motor_fault_times)
        if (
            self._available[SensorKey.MOTOR_FAULT_RATE]
            and self._values[SensorKey.MOTOR_FAULT_RATE] == count
        ):
            return
        self._publish(
            SensorKey.MOTOR_FAULT_RATE,
            count,
            available=True,
            source="log",
            received_at=self._wall_clock(),
        )

    async def process_deadlines(self) -> None:
        """Process fallback and stale deadlines; exposed for deterministic tests."""
        if self._started_at is None:
            return
        self._publish_motor_fault_count()
        if self._log_only:
            return
        now = self._monotonic()
        if self.recovering:
            assert self._recovery_started_at is not None
            if now - self._recovery_started_at >= self.RECOVERY_SECONDS:
                reason = self._recovery_reason
                self._end_recovery("deadline expired; resetting Bluetooth")
                self._reset_requested = True
                self._schedule_reset(reason, immediate=True)
                return
            # Retry unanswered reads as well as answered ones, without retaining
            # stale request leases across retry intervals.
            for opcode, requests in self._pending.items():
                for request in tuple(requests):
                    if now - request[0] >= self.RECOVERY_RETRY_SECONDS:
                        self._remove_pending_request(opcode, request)
                        self._release_request_lease(request)
            await self._request_snapshot()
            return
        snapshot_requested = False
        if (
            self._last_snapshot_at is None
            or now - self._last_snapshot_at >= self.FALLBACK_SECONDS
        ):
            await self._request_snapshot()
            snapshot_requested = True
        last_activity = (
            self._started_at
            if self._last_battery_log_at is None
            else self._last_battery_log_at
        )
        if now - last_activity >= self.FALLBACK_SECONDS and (
            self._last_fallback_at is None
            or now - self._last_fallback_at >= self.FALLBACK_SECONDS
        ):
            if not self._log_recovery_attempted:
                self._log_recovery_attempted = True
                self._reset_requested = True
                self._schedule_reset("log_timeout")
                return
            self._last_fallback_at = now
            received_at = self._wall_clock()
            self._publish(
                SensorKey.PV_VOLTAGE,
                None,
                available=True,
                source="poll",
                received_at=received_at,
            )
            self._publish(
                SensorKey.CHARGE_CURRENT,
                None,
                available=True,
                source="poll",
                received_at=received_at,
            )
            if not snapshot_requested:
                await self._request_snapshot()

        stale_commands = [
            opcode
            for opcode, requests in self._pending.items()
            if requests and now - requests[0][0] >= self.STALE_SECONDS
        ]
        if stale_commands and not self._reset_requested:
            self._reset_requested = True
            for opcode in stale_commands:
                received_at = self._wall_clock()
                if opcode == "0d00":
                    keys = (
                        SensorKey.BATTERY_VOLTAGE,
                        SensorKey.CONSUMPTION_CURRENT,
                        SensorKey.BATTERY_TEMPERATURE,
                        SensorKey.BATTERY_SOC,
                    )
                elif opcode == "0701":
                    keys = (
                        SensorKey.OPERATING_STATE,
                        SensorKey.OPERATING_MODE,
                        SensorKey.CHARGE_SOURCE,
                        SensorKey.CYCLE_DURATION,
                        SensorKey.CYCLE_COMPLETION_TIME,
                        SensorKey.CLEANING_PROGRAM,
                        SensorKey.ERROR_CODE,
                    )
                else:
                    keys = (
                        SensorKey.SOFTWARE_VERSION,
                        SensorKey.PCB_OPERATING_HOURS,
                        SensorKey.CLEANING_CYCLE_COUNTER,
                        SensorKey.CHARGING_COUNTER,
                    )
                for key in keys:
                    self._publish(key, None, available=False, source="poll", received_at=received_at)
            self._schedule_reset("poll_timeout")

    async def _schedule_deadlines(self) -> None:
        """Run deadline processing from one monotonic scheduler."""
        while self._started_at is not None:
            await asyncio.sleep(1.0)
            await self.process_deadlines()

    async def _request(
        self,
        opcode: str,
        session_id: int | None = None,
        *,
        origin: RequestOrigin = "direct",
    ) -> bool:
        from .protocol import build_frame

        if self._started_at is None or self._log_only or (
            session_id is not None and session_id != self._session_id
        ):
            return False
        if self.recovering:
            now = self._monotonic()
            previous = self._recovery_last_request.get(opcode)
            if previous is not None and now - previous < self.RECOVERY_RETRY_SECONDS:
                return False
            self._recovery_last_request[opcode] = now
        if origin != "direct" and self._pending[opcode]:
            _LOGGER.debug(
                "%s: coalescing telemetry request %s origin=%s pending=%d",
                self._title, opcode, origin, len(self._pending[opcode]),
            )
            return False
        generation = self._debug_generation
        request = (self._monotonic(), generation, origin)
        lease = self._acquire_lease(ConnectionReason.TELEMETRY)
        timer = asyncio.get_running_loop().call_later(
            self.STALE_SECONDS, self._expire_request, opcode, request
        )
        self._request_leases[id(request)] = (lease, timer)
        self._pending[opcode].append(request)
        frame = build_frame(opcode)
        try:
            await self._send_frame(frame)
        except (Exception, asyncio.CancelledError) as err:
            self._release_request_lease(request)
            self._remove_pending_request(opcode, request)
            if isinstance(err, asyncio.CancelledError):
                raise
            _LOGGER.debug(
                "%s: failed to send telemetry request %s",
                self._title,
                opcode,
                exc_info=True,
            )
            if not self._reset_requested:
                self._reset_requested = True
                self._schedule_reset("poll_timeout", immediate=True)
            return False
        if opcode == "0701" and origin == "direct" and self._on_status_request is not None:
            self._on_status_request()
        return True

    async def request(self, opcode: str) -> None:
        """Send a tracked telemetry request."""
        if opcode not in self._pending:
            raise ValueError(f"unsupported telemetry opcode {opcode}")
        await self._request(opcode, self._session_id)

    async def request_snapshot(self) -> None:
        """Send one tracked snapshot of all polled telemetry."""
        await self._request_snapshot()

    async def _request_snapshot(
        self,
        *,
        origin: RequestOrigin = "snapshot",
        update_snapshot_clock: bool = True,
        session_id: int | None = None,
    ) -> None:
        """Request every protocol response that makes up a telemetry snapshot."""
        if update_snapshot_clock:
            self._last_snapshot_at = self._monotonic()
        if session_id is None:
            session_id = self._session_id
        status_sent = False
        for opcode in _SNAPSHOT_OPCODES:
            sent = await self._request(opcode, session_id, origin=origin)
            if opcode == "0701":
                status_sent = sent
        # Keep configuration reads behind all three snapshot writes.
        if status_sent and session_id == self._session_id and self._on_status_request:
            self._on_status_request()

    def _schedule_snapshot(self, *, origin: RequestOrigin) -> None:
        """Schedule the shared snapshot request plan from a callback."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _LOGGER.debug("Cannot schedule snapshot requests without an event loop")
            return
        lease = self._acquire_lease(ConnectionReason.TELEMETRY)
        task = loop.create_task(
            self._request_snapshot(
                origin=origin,
                update_snapshot_clock=False,
                session_id=self._session_id,
            )
        )
        task.add_done_callback(lambda _task: lease.release())

    def restore_cycle_completion(self, completion: datetime, counter: int) -> None:
        """Wait for device info unless it arrived during entity setup."""
        self._saved_completion = (completion, counter)
        current = self._values.get(SensorKey.CLEANING_CYCLE_COUNTER)
        if isinstance(current, int):
            self._check_saved_completion(current)

    def _check_saved_completion(self, counter: int) -> None:
        if self._saved_completion is None:
            return
        completion, saved_counter = self._saved_completion
        self._saved_completion = None
        if counter != saved_counter or self._values.get(SensorKey.CYCLE_COMPLETION_TIME):
            return
        self._publish(
            SensorKey.CYCLE_COMPLETION_TIME,
            completion,
            available=True,
            source="poll",
            received_at=self._wall_clock(),
        )

    def _accept_device_info(self, info: DeviceInfoTelemetry) -> None:
        received_at = self._wall_clock()
        for key, value in {
            SensorKey.SOFTWARE_VERSION: info.software_version,
            SensorKey.PCB_OPERATING_HOURS: (
                info.pcb_operating_hours + info.pcb_operating_minutes / 60
            ),
            SensorKey.CLEANING_CYCLE_COUNTER: info.cleaning_cycle_counter,
            SensorKey.CHARGING_COUNTER: info.charging_counter,
        }.items():
            self._publish(key, value, available=True, source="poll", received_at=received_at)
        if self._cycle_continuity is not None:
            self._reconnect_cleaning_cycle_counter = info.cleaning_cycle_counter
            self._reconcile_cycle_continuity()
        self._check_saved_completion(info.cleaning_cycle_counter)
        if (
            self._cycle_estimate_valid
            and self._previous_operating_state in {"initializing", "active", "finishing"}
            and self._values.get(SensorKey.CYCLE_COMPLETION_TIME) is not None
        ):
            self.cycle_completion_counter = info.cleaning_cycle_counter
        self._recovery_response("1300")
        if self._on_device_info is not None:
            self._on_device_info(info)

    def _release_request_lease(self, request: PendingRequest) -> None:
        owned = self._request_leases.pop(id(request), None)
        if owned is not None:
            lease, timer = owned
            timer.cancel()
            lease.release()

    def _release_request_leases(self) -> None:
        for lease, timer in tuple(self._request_leases.values()):
            timer.cancel()
            lease.release()
        self._request_leases.clear()

    def expire_pending_requests(self) -> None:
        """End telemetry requests when their enclosing snapshot deadline expires."""
        self._release_request_leases()
        self._pending = {"0d00": [], "0701": [], "1300": []}

    def _remove_pending_request(self, opcode: str, request: PendingRequest) -> bool:
        for index, item in enumerate(self._pending[opcode]):
            if item is request:
                self._pending[opcode].pop(index)
                return True
        return False

    def _expire_request(self, opcode: str, request: PendingRequest) -> None:
        self._release_request_lease(request)
        if not self._remove_pending_request(opcode, request):
            return
        if not self._reset_requested:
            self._reset_requested = True
            self._schedule_reset("poll_timeout")

    def _take_pending(self, opcode: str) -> PendingRequest | None:
        requests = self._pending[opcode]
        request = requests.pop(0) if requests else None
        if request is not None:
            self._release_request_lease(request)
        return request

    def _accept_debug_battery(
        self,
        battery: BatteryTelemetry,
        firmware_timestamp_ms: int,
        received_at: datetime,
    ) -> None:
        if not self._plausible_battery(battery):
            self.start_recovery("implausible debug battery")
            self._recovery_response("0d00", valid=False)
        self._debug_generation += 1
        self._last_battery_log_at = self._monotonic()
        self._last_fallback_at = None
        self._log_recovery_attempted = False
        values = {
            SensorKey.BATTERY_VOLTAGE: battery.voltage_v,
            SensorKey.CONSUMPTION_CURRENT: battery.consumption_current_a,
            SensorKey.BATTERY_TEMPERATURE: battery.temperature_c,
            SensorKey.BATTERY_SOC: battery.soc_percent,
            SensorKey.PV_VOLTAGE: battery.pv_voltage_v,
            SensorKey.CHARGE_CURRENT: battery.charge_current_a,
            SensorKey.DEVICE_UPTIME: firmware_timestamp_ms / 1000,
            SensorKey.LAST_FULL_UPDATE: received_at,
        }
        for key, value in values.items():
            self._publish(key, value, available=True, source="log", received_at=received_at)
        if self._on_battery_log is not None:
            self._on_battery_log()
        if not self._log_only and not self.recovering:
            if (
                self._should_refresh_after_battery_log is not None
                and not self._should_refresh_after_battery_log()
            ):
                _LOGGER.debug("%s: skipping battery-log snapshot during teardown", self._title)
                return
            self._schedule_snapshot(origin="full_update")

    def _accept_polled_battery(
        self,
        battery: BatteryTelemetry,
        generation: int,
        response_latency: float | None = None,
    ) -> None:
        received_at = self._wall_clock()
        if generation != self._debug_generation:
            _LOGGER.debug("Ignoring late 0x000D values superseded by debug telemetry")
            return
        if not self._plausible_battery(battery):
            self.start_recovery("implausible battery reply")
        self._recovery_response("0d00", valid=self._plausible_battery(battery))
        self._publish(SensorKey.BATTERY_VOLTAGE, battery.voltage_v, available=True, source="poll", received_at=received_at)
        self._publish(SensorKey.CONSUMPTION_CURRENT, battery.consumption_current_a, available=True, source="poll", received_at=received_at)
        self._publish(SensorKey.BATTERY_TEMPERATURE, battery.temperature_c, available=True, source="poll", received_at=received_at)
        self._publish(SensorKey.BATTERY_SOC, battery.soc_percent, available=True, source="poll", received_at=received_at)
        if self._on_battery_snapshot is not None:
            self._on_battery_snapshot(battery, response_latency)

    def _accept_system_status(
        self, status: SystemStatus, response_latency: float | None = None
    ) -> None:
        received_at = self._wall_clock()
        values = {
            SensorKey.LAST_QUICK_UPDATE: received_at,
            SensorKey.OPERATING_STATE: status.operating_state,
            SensorKey.OPERATING_MODE: status.operating_mode,
            SensorKey.CHARGE_SOURCE: status.charge_source,
            SensorKey.CYCLE_DURATION: status.cycle_duration_minutes,
        }
        if status.automatic_cleaning_program is not None:
            values[SensorKey.CLEANING_PROGRAM] = status.automatic_cleaning_program
        values[SensorKey.ERROR_CODE] = f"0x{status.error_code:02x}"
        for key, value in values.items():
            self._publish(key, value, available=True, source="poll", received_at=received_at)
        if self._cycle_continuity is not None and self._previous_operating_state is None:
            self._reconnect_status = status
            self._reconcile_cycle_continuity()
        else:
            self._update_cycle_completion(status, received_at)
        if self._on_system_status is not None:
            self._on_system_status(status, response_latency)

    def _reconcile_cycle_continuity(self) -> None:
        """Reconcile a retained estimate after the first reconnect snapshot."""
        status = self._reconnect_status
        counter = self._reconnect_cleaning_cycle_counter
        continuity = self._cycle_continuity
        if status is None or counter is None or continuity is None:
            return

        received_at = self._wall_clock()
        same_cycle = (
            status.cleaning_program == "eco"
            and status.operating_mode == "cleaning"
            and status.operating_state in {"active", "finishing"}
            and status.cycle_duration_minutes == continuity.duration_minutes
            and counter == continuity.cleaning_cycle_counter
        )
        if status.cleaning_program == "eco" and (
            same_cycle
            or (
                status.operating_mode == "idle"
                and continuity.completion_time <= received_at
            )
        ):
            self._publish(
                SensorKey.CYCLE_COMPLETION_TIME,
                continuity.completion_time,
                available=True,
                source="poll",
                received_at=received_at,
            )
            self._cycle_estimate_valid = True
            self._cycle_active_seen = same_cycle
        else:
            self._invalidate_cycle_completion(received_at)

        self._previous_operating_state = status.operating_state
        self._previous_cycle_duration = status.cycle_duration_minutes
        self._cycle_continuity = None
        self._reconnect_status = None
        self._reconnect_cleaning_cycle_counter = None

    def _update_cycle_completion(
        self, status: SystemStatus, received_at: datetime
    ) -> None:
        """Update the cycle completion estimate from an observed state edge."""
        state = status.operating_state
        previous_state = self._previous_operating_state

        # Only Eco has a duration-backed completion estimate. Edge-free, Edge,
        # and Leaves Capture can report the same active/finishing state values,
        # but they do not have a meaningful completion ETA. Reset the edge
        # tracker so leaving any of those modes cannot create an estimate.
        if status.cleaning_program in {"manual", "pickup"}:
            # Manual driving and pickup are control contexts, not cycle
            # program changes. Preserve the last observed cycle completion.
            self._cycle_estimate_valid = False
            self._cycle_active_seen = False
            # Do not interpret the end of manual motion as the end of an Eco
            # cycle when the next status reports the restored Eco program.
            self._previous_operating_state = None
            self._previous_cycle_duration = status.cycle_duration_minutes
            return

        if status.cleaning_program != "eco":
            self._invalidate_cycle_completion(received_at)
            self._previous_operating_state = state
            self._previous_cycle_duration = status.cycle_duration_minutes
            return

        if state.startswith("unknown_"):
            self._invalidate_cycle_completion(received_at)
        elif previous_state is None:
            # A first active report may be a reconnect snapshot; its leading
            # edge was not observed and cannot seed an estimate.
            if state == "active" and self._values.get(SensorKey.CYCLE_COMPLETION_TIME) is None:
                self._invalidate_cycle_completion(received_at)
        elif previous_state == state:
            pass
        elif previous_state == "idle" and state in {"initializing", "active"}:
            self._seed_cycle_completion(status, received_at)
            self._cycle_active_seen = state == "active"
        elif previous_state == "initializing" and state == "active":
            self._seed_cycle_completion(status, received_at)
            self._cycle_active_seen = True
        elif previous_state in {"active", "finishing"} and state == "finishing":
            pass
        elif previous_state in {"active", "finishing"} and state == "idle":
            if self._cycle_estimate_valid and self._cycle_active_seen:
                self._publish(
                    SensorKey.CYCLE_COMPLETION_TIME,
                    received_at,
                    available=True,
                    source="poll",
                    received_at=received_at,
                )
            else:
                self._invalidate_cycle_completion(received_at)
        elif previous_state == "initializing" and state == "idle":
            self._invalidate_cycle_completion(received_at)
        else:
            self._invalidate_cycle_completion(received_at)

        self._previous_operating_state = state
        self._previous_cycle_duration = status.cycle_duration_minutes

    def _seed_cycle_completion(
        self, status: SystemStatus, received_at: datetime
    ) -> None:
        """Seed an ETA from the duration observed at a start edge."""
        if status.cycle_duration_minutes <= 0:
            self._invalidate_cycle_completion(received_at)
            return
        self._publish(
            SensorKey.CYCLE_COMPLETION_TIME,
            received_at + timedelta(minutes=status.cycle_duration_minutes),
            available=True,
            source="poll",
            received_at=received_at,
        )
        self._cycle_estimate_valid = True

    def seed_estimated_cycle_completion(
        self, status: SystemStatus, started_at: datetime
    ) -> None:
        """Publish a midpoint ETA after a qualified polling start edge."""
        if status.cleaning_program != "eco" or status.cycle_duration_minutes <= 0:
            return
        received_at = self._wall_clock()
        self._publish(
            SensorKey.CYCLE_COMPLETION_TIME,
            started_at + timedelta(minutes=status.cycle_duration_minutes),
            available=True,
            source="poll",
            received_at=received_at,
        )
        self._cycle_estimate_valid = True
        self._cycle_active_seen = True

    def _invalidate_cycle_completion(self, received_at: datetime) -> None:
        """Clear an estimate while keeping the connected sensor available."""
        self._cycle_estimate_valid = False
        self._cycle_active_seen = False
        self._publish(
            SensorKey.CYCLE_COMPLETION_TIME,
            None,
            available=True,
            source="poll",
            received_at=received_at,
        )

    def _ensure_battery_request(self) -> None:
        """Refresh battery telemetry after a non-battery-log status update."""
        if self._pending["0d00"]:
            return
        self._schedule_request("0d00", origin="status_event")

    def _schedule_request(
        self, opcode: str, *, origin: RequestOrigin = "direct"
    ) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _LOGGER.debug("Cannot schedule %s request without an event loop", opcode)
            return
        lease = self._acquire_lease(ConnectionReason.TELEMETRY)
        task = loop.create_task(
            self._request(opcode, self._session_id, origin=origin)
        )
        task.add_done_callback(lambda _task: lease.release())

    def _schedule_reset(self, reason: ResetReason, *, immediate: bool = False) -> None:
        """Schedule a reset tied to the current telemetry session."""
        if not immediate:
            self.start_recovery(reason, reason)
            return
        session_id = self._session_id

        async def reset_current_session() -> None:
            if self._started_at is None or session_id != self._session_id:
                return
            await self._reset_connection(reason)

        task = asyncio.create_task(reset_current_session())
        self._reset_tasks.add(task)
        task.add_done_callback(self._reset_tasks.discard)

    def _publish(
        self,
        key: str,
        value: object | None,
        *,
        available: bool,
        source: Literal["log", "poll"],
        received_at: datetime,
    ) -> None:
        previous_value = self._values[key]
        previously_available = self._available[key]
        if key == SensorKey.CYCLE_COMPLETION_TIME:
            counter = self._values.get(SensorKey.CLEANING_CYCLE_COUNTER)
            self.cycle_completion_counter = (
                counter if value is not None and isinstance(counter, int) else None
            )
            if value is not None:
                self._saved_completion = None
        self._values[key] = value
        self._available[key] = available
        self._sources[key] = source
        if self._on_sensor_update is not None:
            self._on_sensor_update(
                SensorUpdate(
                    key=key,
                    value=value,
                    previous_value=previous_value,
                    available=available,
                    previously_available=previously_available,
                    source=source,
                    received_at=received_at,
                )
            )


def parse_battery_telemetry(text: str) -> BatteryTelemetry | None:
    """Parse a Manager battery message when present."""
    match = BATTERY_LOG_RE.search(text)
    if match is None:
        return None
    return BatteryTelemetry(
        voltage_v=int(match["voltage"]) / 1000,
        consumption_current_a=int(match["current"]) / 1000,
        temperature_c=int(match["temperature"]) / 10,
        soc_percent=int(match["soc"]),
        pv_voltage_v=int(match["pv"]) / 1000,
        charge_current_a=int(match["charge_current"]) / 1000,
    )
