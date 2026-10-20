"""Dependency-free cleaning control orchestration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass

from .connection_manager import (
    ConnectionLease,
    ConnectionLifecycleManager,
    ConnectionReason,
)
from .manual_control import ManualControlSnapshot, ManualControlStateMachine
from .protocol import (
    START_BODIES,
    SUCCESS_ACK_BODY,
    ProtocolFrame,
    build_command_frame,
    build_manual_body,
)
from .request_session import PendingResponse, ResponseRouter
from .telemetry import AUTOMATIC_CLEANING_PROGRAMS, SystemStatus
from .transport import SerializedFrameWriter

ACK_TIMEOUT_SECONDS = 10.0
MANUAL_REPEAT_SECONDS = 1.0
MANUAL_DIRECTION_CHANGE_SECONDS = 0.25
MANUAL_ACK_SILENCE_SECONDS = 5.0
PICKUP_MODE_SETTLE_SECONDS = 0.2
MANUAL_SESSION_IDLE_SECONDS = 20.0
MANUAL_DEADLINE_EXIT_GRACE_SECONDS = 0.25
PICKUP_ACTIONS = frozenset({"spin", "come_over", "stop"})

_LOGGER = logging.getLogger("dolphin_skimmi")


class ControlError(Exception):
    """Base class for dependency-free control failures."""


class ControlAckTimeout(ControlError):
    """A control command did not receive a correlatable response in time."""


class ControlTransportLost(ControlError):
    """A control operation was interrupted by Bluetooth transport loss."""


class ControlCommandRejected(ControlError):
    """A control command returned a non-success response marker."""


class ControlShutdown(ControlError):
    """A control operation was interrupted by engine shutdown."""


SendFrame = Callable[[bytes], Awaitable[None]]
RequestStatus = Callable[[], Awaitable[None]]
ResetTransport = Callable[[str], Awaitable[None]]
ManualCleanupChange = Callable[[bool], None]

# HA allows ten seconds for unload callbacks. Reserve time for both safety ACKs
# and transport teardown within that budget.
SHUTDOWN_ACK_TIMEOUT_SECONDS = 4.0


@dataclass
class _ManualRequest:
    """One caller's logical manual request awaiting a collapsed send."""

    sequence: int
    channel: str
    direction: str
    latch: bool
    timeout: float | None
    generation: int
    future: asyncio.Future[None]


class ControlEngine:
    """Own control sequencing and manual safety state."""

    def __init__(
        self,
        *,
        send_frame: SendFrame | None = None,
        request_status: RequestStatus | None = None,
        reset_transport: ResetTransport | None = None,
        acquire_lease: Callable[[ConnectionReason], ConnectionLease] | None = None,
        monotonic: Callable[[], float] | None = None,
        on_change: Callable[[], None] | None = None,
        on_manual_cleanup: ManualCleanupChange | None = None,
        title: str = "Skimmi",
    ) -> None:
        """Initialize the engine with transport-neutral callbacks."""
        self._send_frame = SerializedFrameWriter(
            send_frame or self._missing_send_frame, acquire_lease=acquire_lease
        ).write
        self._request_status = request_status or self._missing_request_status
        self._reset_transport = reset_transport or self._missing_reset_transport
        self._acquire_lease = acquire_lease or ConnectionLifecycleManager().acquire
        self._monotonic = monotonic or time.monotonic
        self._on_change = on_change
        self._on_manual_cleanup = on_manual_cleanup
        self._title = title

        self._last_system_status: SystemStatus | None = None
        self._status_generation = 0
        self._status_event = asyncio.Event()
        self._manual_status_observed = False
        self._reconnect_cleanup_pending = False
        self._reconnect_cleanup_task: asyncio.Task[None] | None = None
        self._shutting_down = False
        self._raw_manual_shutdown_armed = False
        self._manual_stream_task: asyncio.Task[None] | None = None
        self._manual_stream_lease = None
        self._manual_ack_at = 0.0
        self._manual_sent_at = 0.0
        self._manual_stream_body = bytes(4)
        self._pickup_action: str | None = None
        self._operation_lock = asyncio.Lock()
        self._operation_depth = 0
        self._responses: ResponseRouter[bytes] = ResponseRouter()
        self._manual_request_sequence = 0
        self._manual_generation = 0
        self._manual_idle_exit_task: asyncio.Task[None] | None = None
        self._manual_pending: _ManualRequest | None = None
        self._manual_worker_task: asyncio.Task[None] | None = None
        self._manual_transport_generation = 0
        self._manual_deadline_intents: dict[str, float | None] = {
            "drive": None,
            "front": None,
        }
        self._manual_deadline_dirty = {"drive": False, "front": False}

        self.manual = ManualControlStateMachine(
            send_motor=self._async_send_manual_speeds,
            safety_stop=self._async_manual_safety_stop,
            on_change=self._notify_change,
            monotonic=self._monotonic,
        )

    @property
    def last_system_status(self) -> SystemStatus | None:
        """Return the newest accepted system status."""
        return self._last_system_status

    @property
    def manual_status_observed(self) -> bool:
        """Return whether the robot most recently reported manual mode."""
        return self._manual_status_observed

    @property
    def reconnect_cleanup_pending(self) -> bool:
        """Return whether motion cleanup is pending after a reconnect."""
        return self._reconnect_cleanup_pending

    @property
    def manual_snapshot(self) -> ManualControlSnapshot:
        """Return the current manual-control snapshot."""
        return self.manual.snapshot

    @property
    def pickup_action(self) -> str | None:
        """Return the pickup action associated with the current manual latch."""
        return self._pickup_action

    def accept_protocol_frame(self, frame: ProtocolFrame) -> None:
        """Route one valid protocol response to a pending control ACK waiter."""
        if not frame.valid_crc or frame.destination != 0x6E or frame.source != 0x64:
            return
        if frame.opcode_value == 0x0109 and frame.body == SUCCESS_ACK_BODY:
            self._manual_ack_at = self._monotonic()
        self._responses.resolve(frame.opcode_value, frame.body)

    def accept_system_status(self, status: SystemStatus) -> None:
        """Accept status and reconcile manual mode."""
        self._last_system_status = status
        self._status_generation += 1
        self._status_event.set()

        if (
            self._manual_status_observed
            and status.cleaning_program != "manual"
            and not (
                self._pickup_action is not None and status.cleaning_program == "pickup"
            )
        ):
            self._stop_manual_stream()

        if status.operating_state == "idle" and self._pickup_action is not None:
            _LOGGER.debug(
                "%s: clearing pickup latch after device reported idle",
                self._title,
            )
            self._stop_manual_stream()
            self._clear_pickup()
            self.manual.clear(reason="pickup_device_idle")

        if status.cleaning_program == "manual":
            self._manual_status_observed = True
            if (
                self._reconnect_cleanup_pending
                and self._reconnect_cleanup_task is None
                and not self._shutting_down
            ):
                self._reconnect_cleanup_task = asyncio.create_task(
                    self._cleanup_reconnected_manual()
                )
        elif status.cleaning_program == "pickup":
            self._cancel_manual_idle_exit()
            if (
                self._reconnect_cleanup_pending
                and self._reconnect_cleanup_task is None
                and not self._shutting_down
            ):
                self._reconnect_cleanup_task = asyncio.create_task(
                    self._cleanup_reconnected_manual()
                )
            if self._manual_status_observed and self._pickup_action is None:
                self.manual.clear(reason="status_changed_to_pickup")
            self._manual_status_observed = False
        else:
            self._cancel_manual_idle_exit()
            if self._manual_status_observed:
                self.manual.clear(reason="status_left_manual")
            self._manual_status_observed = False
            self._reconnect_cleanup_pending = False

        self._notify_change()

    def notify_transport_lost(self) -> None:
        """Arm cleanup if a transport loss may have left motion active."""
        self._reconnect_cleanup_pending = (
            self._reconnect_cleanup_pending
            or self.manual.snapshot.active
            or self._pickup_action is not None
            or self._manual_status_observed
            or (
                self._last_system_status is not None
                and self._last_system_status.cleaning_program == "manual"
            )
        )
        self._stop_manual_stream()
        self._cancel_manual_idle_exit()
        self._manual_transport_generation += 1
        self._drop_manual_pending()
        self._manual_deadline_intents = {"drive": None, "front": None}
        self._manual_deadline_dirty = {"drive": False, "front": False}
        self._responses.fail(
            ControlTransportLost("Skimmi Bluetooth transport was lost")
        )
        self._clear_pickup()
        self.manual.clear(reason="transport_lost")
        self._manual_status_observed = False
        self._last_system_status = None
        self._status_event.set()
        self._notify_change()

    async def async_start_cleaning(self) -> None:
        """Start Eco without changing any device configuration."""
        await self.async_start_program("eco")

    async def async_start_program(self, program: str) -> None:
        """Start one supported automatic cleaning program."""
        try:
            start_body = START_BODIES[program]
        except KeyError as err:
            raise ValueError(f"unsupported cleaning program {program!r}") from err

        async with self._operation(ConnectionReason.CLEANING):
            self._cancel_manual_idle_exit()
            pickup_active = self._pickup_action is not None
            self._clear_pickup()
            if pickup_active:
                await self._all_off_once()
            if self._manual_status_observed or self.manual.snapshot.active:
                await self._exit_manual_mode()
            await self._send_control_command(0x0300, start_body)
            await self._request_fresh_status()

    async def async_reboot(self) -> None:
        """Request one reboot without retrying or polling the restarting device."""
        async with self._operation():
            self._stop_manual_stream()
            self._cancel_manual_idle_exit()
            await self._send_tracked(0x0317)

    async def async_stop_cleaning(self) -> None:
        """Exit manual mode or stop the current automatic cleaning cycle."""
        async with self._operation():
            self._cancel_manual_idle_exit()
            if (
                self.manual.snapshot.active
                or self._manual_status_observed
                or (
                    self._last_system_status is not None
                    and self._last_system_status.cleaning_program == "manual"
                )
            ):
                await self._exit_manual_mode()
                return
            pickup_active = self._pickup_action is not None
            self._clear_pickup()
            if pickup_active:
                await self._all_off_once()
            if (
                self._last_system_status is not None
                and self._last_system_status.operating_state == "idle"
            ):
                if pickup_active:
                    self._notify_change()
                return
            await self._send_control_command(0x0301)
            await self._request_fresh_status()

    async def async_manual_control(
        self,
        *,
        channel: str,
        direction: str,
        latch: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Apply one high-level manual command using latest-wins scheduling."""
        if (
            channel == "drive"
            and direction == "stop"
            and self._pickup_action is not None
        ):
            await self.async_pickup_control(action="stop")
            return
        with self._acquire_lease(ConnectionReason.CONTROL_PENDING):
            self._check_running()
            before = self.manual.snapshot
            self.manual.apply_control(
                channel=channel,
                direction=direction,
                latch=latch,
                timeout=timeout,
            )
            self._cancel_manual_idle_exit()
            self._record_manual_deadline_intent(
                channel=channel,
                direction=direction,
                latch=latch,
                timeout=timeout,
            )
            self._manual_generation += 1
            self._manual_request_sequence += 1
            _LOGGER.debug(
                "%s: manual request %d applied channel=%s direction=%s latch=%s "
                "timeout=%s before=%s after=%s speeds=%s",
                self._title,
                self._manual_request_sequence,
                channel,
                direction,
                latch,
                timeout,
                before,
                self.manual.snapshot,
                self.manual.current_speeds(),
            )
            lease = self._acquire_lease(ConnectionReason.CONTROL_PENDING)
            future = asyncio.get_running_loop().create_future()
            future.add_done_callback(lambda _future: lease.release())
            request = _ManualRequest(
                sequence=self._manual_request_sequence,
                channel=channel,
                direction=direction,
                latch=latch,
                timeout=timeout,
                generation=self._manual_generation,
                future=future,
            )
            previous = self._manual_pending
            if previous is not None:
                self._manual_pending = None
                if not previous.future.done():
                    previous.future.set_result(None)
                _LOGGER.debug(
                    "%s: manual request %d superseded pending request %d",
                    self._title,
                    request.sequence,
                    previous.sequence,
                )
            self._manual_pending = request
            if self._manual_worker_task is None:
                self._manual_worker_task = asyncio.create_task(
                    self._async_run_manual_queue()
                )
            await asyncio.shield(future)

    async def async_manual_control_raw(
        self,
        *,
        right_speed: int,
        left_speed: int,
        front_speed: int,
        timeout: float = 1.0,
    ) -> None:
        """Apply one bounded raw motor command with shared safety handling."""
        async with self._operation():
            self._drop_manual_pending()
            self._manual_generation += 1
            self._manual_deadline_intents = {"drive": None, "front": None}
            self._manual_deadline_dirty = {"drive": False, "front": False}
            self._clear_pickup()
            speeds = (right_speed, left_speed, front_speed)
            if speeds == (0, 0, 0):
                self.manual.clear(reason="raw_manual_stop")
                if self._manual_status_observed or (
                    self._last_system_status is not None
                    and self._last_system_status.cleaning_program == "manual"
                ):
                    await self._exit_manual_mode()
                else:
                    await self._all_off_once()
                return
            await self.manual.async_raw(
                right_speed=right_speed,
                left_speed=left_speed,
                front_speed=front_speed,
                timeout=timeout,
            )
            self._arm_manual_idle_exit()

    async def async_pickup_control(self, *, action: str) -> None:
        """Enable pickup behavior around the shared manual latch state."""
        if action not in PICKUP_ACTIONS:
            raise ValueError("pickup action must be one of spin, come_over, or stop")
        async with self._operation():
            self._cancel_manual_idle_exit()
            self._stop_manual_stream()
            pickup_active = self._pickup_action is not None
            if action == "stop":
                self._clear_pickup()
                self.manual.clear(reason="pickup_stop")
                await self._all_off_once()
                await self._exit_manual_mode()
                return
            try:
                if not pickup_active:
                    await self._prepare_pickup()
                    await self._send_control_command(0x010C, recover_on_timeout=False)
                    await asyncio.sleep(PICKUP_MODE_SETTLE_SECONDS)
                self.manual.clear(reason="pickup_latch")
                self.manual.drive_speed = 90 if action == "come_over" else 30
                self.manual.apply_control(
                    channel="drive",
                    direction="forward" if action == "come_over" else "turn_left",
                    latch=True,
                )
                self._pickup_action = action
                self._manual_generation += 1
                await self._async_send_manual_speeds(self.manual.current_speeds())
                self._notify_change()
            except Exception as err:
                self._clear_pickup()
                self.manual.clear(reason="pickup_failed")
                await self._send_best_effort_all_off()
                if isinstance(err, ControlAckTimeout):
                    await self._reset_transport("control_ack_timeout")
                raise

    async def async_send_command(self, opcode: int | str, body: bytes = b"") -> None:
        """Send a canonical command and await its matching protocol response."""
        async with self._operation():
            self._check_running()
            opcode_value = self._opcode_value(opcode)
            if opcode_value == 0x0109:
                self._clear_pickup()
            if opcode_value == 0x0109 and len(body) == 4:
                self._raw_manual_shutdown_armed = True
            await self._send_tracked(opcode_value, body, require_success=False)

    async def async_shutdown(self) -> None:
        """Interrupt control, perform best-effort all-off, and clear local state."""
        if self._shutting_down:
            return
        self._stop_manual_stream()
        self._shutting_down = True
        needs_all_off = (
            self.manual.snapshot.active
            or self._pickup_action is not None
            or self._manual_status_observed
            or (
                self._last_system_status is not None
                and self._last_system_status.cleaning_program == "manual"
            )
            or self._raw_manual_shutdown_armed
        )
        self._responses.fail(ControlShutdown("Skimmi control engine is shutting down"))
        self._cancel_manual_idle_exit()
        self._drop_manual_pending()
        self._manual_generation += 1
        self._manual_deadline_intents = {"drive": None, "front": None}
        self._manual_deadline_dirty = {"drive": False, "front": False}
        self._status_event.set()
        self._cancel_task(self._reconnect_cleanup_task)
        self._clear_pickup()
        self._reconnect_cleanup_task = None
        needs_manual_exit = self._manual_status_observed or (
            self._last_system_status is not None
            and self._last_system_status.cleaning_program == "manual"
        )
        cleanup_lease = (
            self._acquire_lease(ConnectionReason.CONTROL_PENDING)
            if needs_all_off or needs_manual_exit
            else nullcontext()
        )
        with cleanup_lease:
            await self._operation_lock.acquire()
            try:
                if needs_all_off:
                    try:
                        await self._send_best_effort_all_off()
                    except Exception:
                        _LOGGER.debug(
                            "%s: failed best-effort all-off during shutdown",
                            self._title,
                            exc_info=True,
                        )
                if needs_manual_exit:
                    try:
                        await self._send_best_effort_command(0x010A)
                    except Exception:
                        _LOGGER.debug(
                            "%s: failed best-effort manual exit during shutdown",
                            self._title,
                            exc_info=True,
                        )
                self.manual.clear(reason="shutdown")
                self._manual_status_observed = False
                self._last_system_status = None
                self._raw_manual_shutdown_armed = False
                self._notify_change()
            finally:
                self._operation_lock.release()

    async def _exit_manual_mode(self) -> None:
        """Safely leave manual drive with the explicit protocol exit command."""
        self._cancel_manual_idle_exit()
        self._clear_pickup()
        generation = self._manual_generation
        # The official app exits manual mode with 0x010A alone. A separate
        # all-off 0x0109 is unnecessary here and diverges from that sequence.
        await self._send_control_command(0x010A)
        if generation == self._manual_generation:
            self.manual.clear(reason="manual_exit")
        self._manual_status_observed = False
        await self._request_fresh_status()
        if (
            self._last_system_status is None
            or self._last_system_status.cleaning_program == "manual"
        ):
            raise ControlAckTimeout("Skimmi remained in manual mode after exit")

    async def _prepare_pickup(self) -> bool:
        """Prepare pickup, returning whether this is a manual-mode handoff."""
        if self._last_system_status is None:
            await self._request_fresh_status()
        status = self._last_system_status
        if status is None:
            raise ControlAckTimeout("Skimmi status is unavailable before pickup")

        manual_active = (
            self.manual.snapshot.active
            or self._manual_status_observed
            or status.cleaning_program == "manual"
        )
        if manual_active:
            # The official app switches directly from manual to pickup mode:
            # all-off followed by 0x010C. Sending 0x010A here exits manual
            # control, after which this firmware rejects the pickup request.
            self._drop_manual_pending()
            self._manual_generation += 1
            self._manual_transport_generation += 1
            self._manual_deadline_intents = {"drive": None, "front": None}
            self._manual_deadline_dirty = {"drive": False, "front": False}
            await self._all_off_once(recover_on_timeout=False)
            self.manual.clear(reason="manual_to_pickup")

        if not manual_active and (
            status.cleaning_program in AUTOMATIC_CLEANING_PROGRAMS
            and status.operating_state != "idle"
        ):
            await self._send_control_command(0x0301, recover_on_timeout=False)
            await self._wait_for_idle_status()

        if not manual_active:
            self.manual.clear(reason="prepare_pickup")
            await self._all_off_once(recover_on_timeout=False)
        return manual_active

    async def _wait_for_idle_status(self) -> None:
        """Poll status until an automatic cycle reports the idle state."""
        deadline = self._monotonic() + ACK_TIMEOUT_SECONDS
        while True:
            await self._request_fresh_status()
            status = self._last_system_status
            if status is not None and status.operating_state == "idle":
                return
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise ControlAckTimeout(
                    "Skimmi did not report idle status before pickup"
                )
            await asyncio.sleep(min(0.2, remaining))

    def _clear_pickup(self) -> None:
        """Clear the pickup feature associated with manual motion."""
        self._pickup_action = None

    async def _async_run_manual_queue(self) -> None:
        """Send the newest logical manual state one transaction at a time."""
        current_task = asyncio.current_task()
        try:
            while True:
                request = self._manual_pending
                self._manual_pending = None
                if request is None:
                    return

                _LOGGER.debug(
                    "%s: sending manual request %d at generation %d state=%s",
                    self._title,
                    request.sequence,
                    request.generation,
                    self.manual.snapshot,
                )
                try:
                    async with self._operation():
                        if request.generation != self._manual_generation:
                            if not request.future.done():
                                request.future.set_result(None)
                            continue
                        try:
                            await self._async_send_manual_speeds(
                                self.manual.current_speeds()
                            )
                        except BaseException as err:
                            self.manual.clear(reason="manual_send_failed")
                            await self._async_manual_safety_stop(err)
                            raise
                except asyncio.CancelledError:
                    if not request.future.done():
                        request.future.cancel()
                    raise
                except Exception as err:
                    _LOGGER.debug("%s: manual command failed", self._title, exc_info=True)
                    if not request.future.done():
                        request.future.set_exception(err)
                    self._drop_manual_pending()
                    return

                if request.generation == self._manual_generation:
                    self._arm_manual_deadlines()
                    self._arm_manual_idle_exit()
                if not request.future.done():
                    request.future.set_result(None)
        finally:
            if self._manual_worker_task is current_task:
                self._manual_worker_task = None

    def _record_manual_deadline_intent(
        self,
        *,
        channel: str,
        direction: str,
        latch: bool,
        timeout: float | None,
    ) -> None:
        """Track deadlines until the collapsed effective body is sent."""
        self._manual_deadline_dirty[channel] = True
        if direction in {"release", "stop"}:
            self._manual_deadline_intents[channel] = None
        elif latch:
            if not self.manual.has_override(channel):
                self._manual_deadline_intents[channel] = None
        else:
            assert timeout is not None
            self._manual_deadline_intents[channel] = timeout

    def _arm_manual_deadlines(self) -> None:
        """Arm only leases whose effective state was included in the send."""
        for channel, dirty in self._manual_deadline_dirty.items():
            if not dirty:
                continue
            timeout = self._manual_deadline_intents[channel]
            if timeout is None:
                self.manual.cancel_deadline(channel)
            else:
                self.manual.arm_deadline(channel, timeout)
            self._manual_deadline_dirty[channel] = False

    def _drop_manual_pending(self) -> None:
        """Resolve and discard a request that will not reach the transport."""
        request = self._manual_pending
        self._manual_pending = None
        if request is not None and not request.future.done():
            request.future.set_result(None)

    async def _async_send_manual_speeds(self, speeds: tuple[int, int, int]) -> None:
        """Send current motor intent without pairing indistinguishable ACKs."""
        previous = tuple(
            int.from_bytes(bytes([value]), "little", signed=True)
            for value in self._manual_stream_body[:2]
        )
        reversing = self._manual_stream_task is not None and any(
            before * after < 0 for before, after in zip(previous, speeds[:2])
        )
        if reversing:
            generation = self._manual_generation
            transport_generation = self._manual_transport_generation
            stream_task = self._manual_stream_task
            # Repeats must also carry stopped drive motors during the pause.
            self._manual_stream_body = build_manual_body(0, 0, speeds[2])
            await self._send_frame(
                build_command_frame(0x0109, self._manual_stream_body)
            )
            self._manual_sent_at = self._monotonic()
            await asyncio.sleep(MANUAL_DIRECTION_CHANGE_SECONDS)
            if (
                generation != self._manual_generation
                or transport_generation != self._manual_transport_generation
                or stream_task is not self._manual_stream_task
                or self._shutting_down
                or self.manual.current_speeds() != speeds
            ):
                return
        self._manual_status_observed = True
        self._manual_stream_body = build_manual_body(*speeds)
        if self._manual_stream_task is None:
            self._manual_ack_at = self._monotonic()
            self._manual_stream_lease = self._acquire_lease(
                ConnectionReason.CONTROL_PENDING
            )
            self._manual_stream_task = asyncio.create_task(self._async_manual_stream())
        await self._send_frame(build_command_frame(0x0109, self._manual_stream_body))
        self._manual_sent_at = self._monotonic()

    def _stop_manual_stream(self) -> None:
        """Stop repeats before mode changes or transport cleanup."""
        self._cancel_task(self._manual_stream_task)
        self._manual_stream_task = None
        if self._manual_stream_lease is not None:
            self._manual_stream_lease.release()
            self._manual_stream_lease = None

    async def _async_manual_stream(self) -> None:
        try:
            while True:
                await asyncio.sleep(MANUAL_REPEAT_SECONDS)
                async with self._operation():
                    if (
                        self._monotonic() - self._manual_ack_at
                        >= MANUAL_ACK_SILENCE_SECONDS
                    ):
                        raise ControlAckTimeout(
                            "Manual motor ACK silence exceeded five seconds"
                        )
                    if (
                        self._monotonic() - self._manual_sent_at
                        >= MANUAL_REPEAT_SECONDS
                    ):
                        await self._send_frame(
                            build_command_frame(0x0109, self._manual_stream_body)
                        )
                        self._manual_sent_at = self._monotonic()
        except asyncio.CancelledError:
            return
        except Exception as err:
            self._stop_manual_stream()
            self.manual.clear(reason="manual_ack_silence")
            _LOGGER.warning("%s: manual control heartbeat failed", self._title, exc_info=True)
            await self._async_manual_safety_stop(err)

    async def _async_manual_safety_stop(self, error: BaseException | None) -> None:
        """Fail safe after an expired or failed manual command."""
        self._set_manual_cleanup(True)
        try:
            if error is not None and self._operation_depth:
                await self._manual_safety_stop(error)
                return
            generation = self._manual_transport_generation
            async with self._operation():
                if error is None and (
                    generation != self._manual_transport_generation
                    or self.manual.snapshot.active
                ):
                    return
                await self._manual_safety_stop(error)
        finally:
            self._set_manual_cleanup(False)

    async def _manual_safety_stop(self, error: BaseException | None) -> None:
        """Perform safety cleanup while the operation lock is held."""
        if self._shutting_down:
            return
        if isinstance(error, ControlTransportLost):
            return
        if isinstance(error, ControlAckTimeout):
            await self._send_best_effort_all_off()
            await self._reset_transport("control_ack_timeout")
            return
        try:
            await self._all_off_once()
            if error is not None and self._manual_status_observed:
                await self._send_control_command(0x010A)
                self.manual.clear(reason="manual_safety_stop")
                self._manual_status_observed = False
                await self._request_fresh_status()
        except Exception:
            _LOGGER.warning(
                "%s: manual safety cleanup was not acknowledged",
                self._title,
                exc_info=True,
            )

    async def _all_off_once(self, *, recover_on_timeout: bool = True) -> None:
        """Send and ACK-check one all-off command."""
        self._stop_manual_stream()
        try:
            await self._send_tracked(0x0109, build_manual_body(0, 0, 0))
        except ControlAckTimeout:
            if recover_on_timeout:
                await self._reset_transport("control_ack_timeout")
            raise

    async def _send_best_effort_all_off(self) -> None:
        """Attempt all-off with bounded ACK ownership even during shutdown."""
        await self._send_best_effort_command(0x0109, build_manual_body(0, 0, 0))

    async def _send_best_effort_command(self, opcode: int, body: bytes = b"") -> None:
        """Keep recovery alive through its ACK, but do not block later cleanup."""
        try:
            await self._send_tracked(
                opcode,
                body,
                allow_shutdown=True,
                timeout=(
                    min(ACK_TIMEOUT_SECONDS, SHUTDOWN_ACK_TIMEOUT_SECONDS)
                    if self._shutting_down
                    else ACK_TIMEOUT_SECONDS
                ),
            )
        except Exception:
            _LOGGER.debug(
                "%s: best-effort command 0x%04X failed",
                self._title,
                opcode,
                exc_info=True,
            )

    async def _send_control_command(
        self,
        opcode: int,
        body: bytes = b"",
        *,
        recover_on_timeout: bool = True,
    ) -> None:
        """Send a tracked command with optional timeout recovery."""
        self._stop_manual_stream()
        try:
            await self._send_tracked(opcode, body)
        except ControlAckTimeout:
            if recover_on_timeout:
                await self._send_best_effort_all_off()
                await self._reset_transport("control_ack_timeout")
            raise

    async def _send_tracked(
        self,
        opcode: int,
        body: bytes = b"",
        *,
        require_success: bool = True,
        allow_shutdown: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Retain private ownership until a matching response or bounded failure."""
        if not allow_shutdown:
            self._check_running()
        lease = self._acquire_lease(ConnectionReason.CONTROL_PENDING)
        pending: PendingResponse[bytes] = self._responses.register(opcode)
        try:
            await self._send_frame(build_command_frame(opcode, body))
            try:
                response = await asyncio.wait_for(
                    pending.future,
                    ACK_TIMEOUT_SECONDS if timeout is None else timeout,
                )
            except TimeoutError as err:
                raise ControlAckTimeout(
                    f"Timed out waiting for Skimmi command 0x{opcode:04X} ACK"
                ) from err
            if require_success and response != SUCCESS_ACK_BODY:
                raise ControlCommandRejected(
                    f"Skimmi rejected command response with body {response.hex()}"
                )
        finally:
            self._responses.remove(pending)
            lease.release()

    async def _request_fresh_status(self) -> None:
        """Request and await a status newer than the request's starting generation."""
        with self._acquire_lease(ConnectionReason.CONTROL_PENDING):
            generation = self._status_generation
            self._check_running()
            await self._request_status()
            try:
                async with asyncio.timeout(ACK_TIMEOUT_SECONDS):
                    while self._status_generation <= generation:
                        self._status_event.clear()
                        if self._status_generation > generation:
                            break
                        await self._status_event.wait()
            except TimeoutError as err:
                raise ControlAckTimeout(
                    "Timed out waiting for Skimmi system status"
                ) from err
            self._check_running()

    async def _cleanup_reconnected_manual(self) -> None:
        """Clear motion observed after a reconnect."""
        try:
            async with self._operation():
                if self._shutting_down:
                    return
                status = self._last_system_status
                if status is not None and status.cleaning_program == "manual":
                    await self._exit_manual_mode()
                else:
                    await self._all_off_once()
                    self.manual.clear(reason="reconnect_cleanup")
                    await self._request_status()
        except Exception:
            _LOGGER.warning(
                "%s: failed to clear motion after reconnect",
                self._title,
                exc_info=True,
            )
        finally:
            self._reconnect_cleanup_pending = False
            self._reconnect_cleanup_task = None
            self._notify_change()

    def _arm_manual_idle_exit(self) -> None:
        """Exit manual mode before the firmware's inactivity watchdog fires."""
        self._cancel_manual_idle_exit()
        if (
            not self._manual_status_observed
            or self.manual.snapshot.drive_latch is not None
            or self.manual.snapshot.front_latch is not None
        ):
            return

        now = self._monotonic()
        active_deadlines = (
            self.manual.snapshot.drive_deadline,
            self.manual.snapshot.front_deadline,
            self.manual.snapshot.raw_deadline,
        )
        remaining = max(
            (deadline - now for deadline in active_deadlines if deadline is not None),
            default=0.0,
        )
        delay = max(
            MANUAL_SESSION_IDLE_SECONDS,
            remaining + MANUAL_DEADLINE_EXIT_GRACE_SECONDS,
        )
        self._manual_idle_exit_task = asyncio.create_task(
            self._async_manual_idle_exit(self._manual_generation, delay)
        )

    def _cancel_manual_idle_exit(self) -> None:
        """Cancel the manual inactivity cleanup when new work takes ownership."""
        task = self._manual_idle_exit_task
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        self._manual_idle_exit_task = None

    async def _async_manual_idle_exit(self, generation: int, delay: float) -> None:
        """Stop and exit a manual session before Skimmi's own 32-second timeout."""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        current_task = asyncio.current_task()
        try:
            async with self._operation():
                if (
                    self._shutting_down
                    or generation != self._manual_generation
                    or not self._manual_status_observed
                ):
                    return
                self._manual_idle_exit_task = None
                _LOGGER.debug(
                    "%s: manual control idle for %.1f seconds; exiting manual mode",
                    self._title,
                    delay,
                )
                await self._exit_manual_mode()
        except asyncio.CancelledError:
            return
        except Exception:
            _LOGGER.warning(
                "%s: failed to exit idle manual session",
                self._title,
                exc_info=True,
            )
        finally:
            if self._manual_idle_exit_task is current_task:
                self._manual_idle_exit_task = None

    async def _missing_send_frame(self, _frame: bytes) -> None:
        raise RuntimeError("control engine has no frame writer")

    async def _missing_request_status(self) -> None:
        raise RuntimeError("control engine has no status requester")

    async def _missing_reset_transport(self, _reason: str) -> None:
        raise RuntimeError("control engine has no transport reset callback")

    def _check_running(self) -> None:
        if self._shutting_down:
            raise ControlShutdown("Skimmi control engine is shutting down")

    def _notify_change(self, _snapshot: ManualControlSnapshot | None = None) -> None:
        if self._on_change is not None:
            self._on_change()

    def _set_manual_cleanup(self, active: bool) -> None:
        if self._on_manual_cleanup is not None:
            self._on_manual_cleanup(active)

    def _operation(self, reason: ConnectionReason = ConnectionReason.CONTROL_PENDING):
        return _OperationGuard(self, reason)

    @staticmethod
    def _cancel_task(task: asyncio.Task[None] | None) -> None:
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    @staticmethod
    def _opcode_value(opcode: int | str) -> int:
        if isinstance(opcode, str):
            try:
                opcode = int(opcode, 16)
            except ValueError as err:
                raise ValueError(f"invalid hexadecimal opcode {opcode!r}") from err
        if not 0 <= opcode <= 0xFFFF:
            raise ValueError("opcode must be between 0x0000 and 0xffff")
        return opcode


class _OperationGuard:
    """Async context manager for one serialized mutating operation."""

    def __init__(self, engine: ControlEngine, reason: ConnectionReason) -> None:
        self._engine = engine
        self._reason = reason
        self._lease: ConnectionLease | None = None

    async def __aenter__(self) -> None:
        self._lease = self._engine._acquire_lease(self._reason)
        acquired = False
        try:
            await self._engine._operation_lock.acquire()
            acquired = True
            self._engine._check_running()
        except BaseException:
            if acquired:
                self._engine._operation_lock.release()
            self._lease.release()
            raise
        self._engine._operation_depth += 1

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        self._engine._operation_depth -= 1
        self._engine._operation_lock.release()
        if self._lease is not None:
            self._lease.release()
