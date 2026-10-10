"""Dependency-free manual motor control state for Dolphin Skimmi."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

_LOGGER = logging.getLogger("dolphin_skimmi")


DRIVE_DIRECTIONS = frozenset(
    {
        "forward",
        "backward",
        "turn_left",
        "turn_right",
        "steer_left",
        "steer_right",
        "release",
        "stop",
    }
)
FRONT_DIRECTIONS = frozenset({"forward", "reverse", "release", "stop"})
DRIVE_LATCH_DIRECTIONS = frozenset({"forward", "backward", "turn_left", "turn_right"})
FRONT_LATCH_DIRECTIONS = frozenset({"forward", "reverse"})
MIN_TIMEOUT_SECONDS = 0.1
MAX_TIMEOUT_SECONDS = 30.0

FULL_SPEED = 100
STEERING_INNER_SPEED_PERCENT = 20
FRONT_SPEED = 10


@dataclass(frozen=True)
class ManualControlSnapshot:
    """Current logical and effective manual-control state."""

    drive_command: str
    front_command: str
    drive_latch: str | None
    front_latch: str | None
    drive_deadline: float | None
    front_deadline: float | None
    raw_deadline: float | None
    raw_speeds: tuple[int, int, int] | None

    @property
    def active(self) -> bool:
        """Return whether the integration remembers any active motor state."""
        return (
            self.drive_command != "stopped"
            or self.front_command != "stopped"
            or self.drive_latch is not None
            or self.front_latch is not None
            or self.raw_speeds is not None
        )


class ManualControlStateMachine:
    """Compose high-level manual actions into safe four-byte motor bodies."""

    def __init__(
        self,
        *,
        send_motor: Callable[[tuple[int, int, int]], Awaitable[None]],
        safety_stop: Callable[[BaseException | None], Awaitable[None]],
        on_change: Callable[[ManualControlSnapshot], None] | None = None,
        monotonic: Callable[[], float],
    ) -> None:
        """Initialize the state machine with transport callbacks."""
        self._send_motor = send_motor
        self._safety_stop = safety_stop
        self._on_change = on_change
        self._monotonic = monotonic
        self.drive_speed = FULL_SPEED
        self._drive_latch: str | None = None
        self._front_latch: str | None = None
        self._drive_override: str | None = None
        self._front_override: str | None = None
        self._raw_speeds: tuple[int, int, int] | None = None
        self._deadlines: dict[str, float | None] = {
            "drive": None,
            "front": None,
            "raw": None,
        }
        self._generations = {"drive": 0, "front": 0, "raw": 0}
        self._tasks: dict[str, asyncio.Task[None] | None] = {
            "drive": None,
            "front": None,
            "raw": None,
        }

    @property
    def snapshot(self) -> ManualControlSnapshot:
        """Return an immutable view of the current effective state."""
        if self._raw_speeds is not None:
            drive_command = front_command = "raw"
        else:
            drive_command = self._drive_override or self._drive_latch or "stopped"
            front_command = self._front_override or self._front_latch or "stopped"
        return ManualControlSnapshot(
            drive_command=drive_command,
            front_command=front_command,
            drive_latch=self._drive_latch,
            front_latch=self._front_latch,
            drive_deadline=self._deadlines["drive"],
            front_deadline=self._deadlines["front"],
            raw_deadline=self._deadlines["raw"],
            raw_speeds=self._raw_speeds,
        )

    def clear(self, *, reason: str = "unspecified") -> None:
        """Clear remembered state and deadlines without sending a command."""
        _LOGGER.debug(
            "Clearing manual state reason=%s before=%s", reason, self.snapshot
        )
        for channel in self._tasks:
            self._cancel_deadline(channel)
        self.drive_speed = FULL_SPEED
        self._drive_latch = None
        self._front_latch = None
        self._drive_override = None
        self._front_override = None
        self._raw_speeds = None
        self._notify_change()

    def apply_control(
        self,
        *,
        channel: str,
        direction: str,
        latch: bool = False,
        timeout: float | None = None,
    ) -> tuple[int, int, int]:
        """Apply logical state and return the resulting motor body.

        The caller is responsible for sending the returned body and arming a
        momentary deadline after that send is acknowledged.  Keeping state
        application separate lets the control engine collapse queued commands
        without losing stateful latch changes.
        """
        self._validate_control(channel, direction, latch, timeout)
        self._clear_raw()

        if direction == "release":
            self._cancel_deadline(channel)
            self._set_override(channel, None)
        elif direction == "stop":
            self._cancel_deadline(channel)
            self._set_override(channel, None)
            self._set_latch(channel, None)
        elif latch:
            override = self._get_override(channel)
            if override is None:
                self._cancel_deadline(channel)
            self._set_latch(channel, direction)
        else:
            # A new momentary command replaces the previous lease before its
            # frame is sent, so an old timer cannot race that frame.
            self._cancel_deadline(channel)
            self._set_override(channel, direction)

        self._notify_change()
        return self._effective_speeds()

    def arm_deadline(self, channel: str, timeout: float) -> None:
        """Arm a momentary lease after the effective body was acknowledged."""
        self._set_deadline(channel, timeout)
        self._notify_change()

    def cancel_deadline(self, channel: str) -> None:
        """Cancel one channel's momentary lease."""
        self._cancel_deadline(channel)
        self._notify_change()

    def has_override(self, channel: str) -> bool:
        """Return whether a channel has a non-latched command override."""
        return self._get_override(channel) is not None

    def current_speeds(self) -> tuple[int, int, int]:
        """Return the motor body for the current logical state."""
        return self._effective_speeds()

    async def async_control(
        self,
        *,
        channel: str,
        direction: str,
        latch: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Apply a validated high-level channel command and send its motor body."""
        self.apply_control(
            channel=channel,
            direction=direction,
            latch=latch,
            timeout=timeout,
        )
        try:
            await self._send_motor(self._effective_speeds())
            if not latch and direction not in {"release", "stop"}:
                assert timeout is not None
                self.arm_deadline(channel, timeout)
        except BaseException as err:
            self.clear(reason="manual_send_failed")
            await self._safety_stop(err)
            raise

    async def async_raw(
        self,
        *,
        right_speed: int,
        left_speed: int,
        front_speed: int,
        timeout: float,
    ) -> None:
        """Send an exact bounded motor command and clear high-level state."""
        speeds = (right_speed, left_speed, front_speed)
        if any(speed < -128 or speed > 127 for speed in speeds):
            raise ValueError("manual motor speeds must be between -128 and 127")
        self._validate_timeout(timeout)
        self.clear(reason="raw_manual_command")
        self._raw_speeds = speeds
        self._notify_change()
        try:
            await self._send_motor(speeds)
            self._set_deadline("raw", timeout)
            self._notify_change()
        except BaseException as err:
            self.clear(reason="raw_manual_send_failed")
            await self._safety_stop(err)
            raise

    def _validate_control(
        self,
        channel: str,
        direction: str,
        latch: bool,
        timeout: float | None,
    ) -> None:
        if channel not in {"drive", "front"}:
            raise ValueError("channel must be drive or front")
        allowed = DRIVE_DIRECTIONS if channel == "drive" else FRONT_DIRECTIONS
        if direction not in allowed:
            raise ValueError(f"direction {direction!r} is invalid for {channel}")
        if direction in {"release", "stop"}:
            if latch or timeout is not None:
                raise ValueError("release and stop do not accept latch or timeout")
            return
        latch_directions = (
            DRIVE_LATCH_DIRECTIONS if channel == "drive" else FRONT_LATCH_DIRECTIONS
        )
        if latch:
            if direction not in latch_directions:
                raise ValueError(f"{direction} cannot be latched on {channel}")
            if timeout is not None:
                raise ValueError("latched movement does not accept timeout")
            return
        if timeout is None:
            raise ValueError("non-latched movement requires timeout")
        self._validate_timeout(timeout)

    @staticmethod
    def _validate_timeout(timeout: float) -> None:
        if timeout < MIN_TIMEOUT_SECONDS or timeout > MAX_TIMEOUT_SECONDS:
            raise ValueError(
                f"timeout must be between {MIN_TIMEOUT_SECONDS} and "
                f"{MAX_TIMEOUT_SECONDS} seconds"
            )

    def _effective_speeds(self) -> tuple[int, int, int]:
        if self._raw_speeds is not None:
            return self._raw_speeds
        drive = self._drive_override or self._drive_latch or "stopped"
        front = self._front_override or self._front_latch or "stopped"
        right, left = self._drive_speeds(drive)
        front_speed = {
            "stopped": 0,
            "forward": -FRONT_SPEED,
            "reverse": FRONT_SPEED,
        }[front]
        return right, left, front_speed

    def _drive_speeds(self, command: str) -> tuple[int, int]:
        if command == "stopped":
            return 0, 0
        if command == "forward":
            return -self.drive_speed, -self.drive_speed
        if command == "backward":
            return self.drive_speed, self.drive_speed
        if command == "turn_left":
            return -self.drive_speed, self.drive_speed
        if command == "turn_right":
            return self.drive_speed, -self.drive_speed
        if command in {"steer_left", "steer_right"}:
            latch = self._drive_latch
            if latch == "forward":
                return (
                    (
                        -self.drive_speed,
                        -round(self.drive_speed * STEERING_INNER_SPEED_PERCENT / 100),
                    )
                    if command == "steer_left"
                    else (
                        -round(self.drive_speed * STEERING_INNER_SPEED_PERCENT / 100),
                        -self.drive_speed,
                    )
                )
            if latch == "backward":
                return (
                    (
                        self.drive_speed,
                        round(self.drive_speed * STEERING_INNER_SPEED_PERCENT / 100),
                    )
                    if command == "steer_left"
                    else (
                        round(self.drive_speed * STEERING_INNER_SPEED_PERCENT / 100),
                        self.drive_speed,
                    )
                )
            return (
                (-self.drive_speed, self.drive_speed)
                if command == "steer_left"
                else (self.drive_speed, -self.drive_speed)
            )
        raise ValueError(f"unsupported effective drive command {command}")

    def _set_latch(self, channel: str, value: str | None) -> None:
        if channel == "drive":
            self._drive_latch = value
        else:
            self._front_latch = value

    def _set_override(self, channel: str, value: str | None) -> None:
        if channel == "drive":
            self._drive_override = value
        else:
            self._front_override = value

    def _get_override(self, channel: str) -> str | None:
        if channel == "drive":
            return self._drive_override
        return self._front_override

    def _clear_raw(self) -> None:
        if self._raw_speeds is None:
            return
        self._cancel_deadline("raw")
        self._raw_speeds = None

    def _set_deadline(self, channel: str, timeout: float) -> None:
        self._cancel_deadline(channel)
        self._deadlines[channel] = self._monotonic() + timeout
        generation = self._generations[channel]
        self._tasks[channel] = asyncio.create_task(
            self._async_expire(channel, generation, timeout)
        )

    def _cancel_deadline(self, channel: str) -> None:
        self._generations[channel] += 1
        task = self._tasks[channel]
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self._tasks[channel] = None
        self._deadlines[channel] = None

    async def _async_expire(
        self, channel: str, generation: int, timeout: float
    ) -> None:
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            return
        if generation != self._generations[channel]:
            return
        self.clear(reason=f"{channel}_deadline_expired")
        await self._safety_stop(None)

    def _notify_change(self) -> None:
        if self._on_change is not None:
            self._on_change(self.snapshot)
