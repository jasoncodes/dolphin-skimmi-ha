"""Connection ownership and shared connection setup for Dolphin Skimmi."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Self


class ConnectionReason(StrEnum):
    """Reasons that may keep a short-mode connection alive."""

    SNAPSHOT = "snapshot"
    CONTROL_PENDING = "control_pending"
    CLEANING = "cleaning"
    CONFIG = "config"
    TELEMETRY = "telemetry"
    WRITE = "write"
    MANUAL = "manual"
    MANUAL_CLEANUP = "manual_cleanup"
    PICKUP = "pickup"
    ADAPTIVE = "adaptive"
    TEMPORARY_OVERRIDE = "temporary_override"
    RECONNECT_CLEANUP = "reconnect_cleanup"
    RECOVERY = "recovery"
    POST_ACTIVITY = "post_activity"


@dataclass(slots=True)
class ConnectionLease:
    """An idempotent assertion that owns the connection lifecycle."""

    _manager: ConnectionLifecycleManager
    token: int
    reason: ConnectionReason
    _released: bool = False

    def release(self) -> None:
        """Release this assertion once."""
        if self._released:
            return
        self._released = True
        self._manager._release(self.token)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class ConnectionLifecycleManager:
    """Track connection assertions and share one setup operation."""

    def __init__(self, on_release: Callable[[], None] | None = None) -> None:
        """Initialize an empty connection lifecycle."""
        self._leases: dict[int, ConnectionReason] = {}
        self._lease_details: dict[int, tuple[float, str]] = {}
        self._next_token = 0
        self._connect_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._session_id = 0
        self._transport_generation = 0
        self._on_release = on_release
        self._open = asyncio.Event()
        self._open.set()

    @property
    def connecting(self) -> bool:
        """Return whether a shared connection setup is in progress."""
        return self._connect_task is not None and not self._connect_task.done()

    @property
    def session_id(self) -> int:
        """Return the current shared setup session identifier."""
        return self._session_id

    @property
    def transport_generation(self) -> int:
        """Return the generation of the current transport state."""
        return self._transport_generation

    @property
    def reasons(self) -> tuple[ConnectionReason, ...]:
        """Return active assertion reasons in stable order."""
        return tuple(sorted(set(self._leases.values()), key=str))

    @property
    def held(self) -> bool:
        """Return whether any assertion is active."""
        return bool(self._leases)

    @property
    def persistent_held(self) -> bool:
        """Return whether activity, rather than a finite request, holds the session."""
        return any(
            reason
            not in {
                ConnectionReason.SNAPSHOT,
                ConnectionReason.CONFIG,
                ConnectionReason.TELEMETRY,
                ConnectionReason.WRITE,
            }
            for reason in self._leases.values()
        )

    @property
    def manual_held(self) -> bool:
        """Return whether manual/control work owns the connection."""
        return any(
            reason
            in {
                ConnectionReason.CONTROL_PENDING,
                ConnectionReason.MANUAL,
                ConnectionReason.MANUAL_CLEANUP,
                ConnectionReason.RECONNECT_CLEANUP,
            }
            for reason in self._leases.values()
        )

    def acquire(self, reason: ConnectionReason) -> ConnectionLease:
        """Acquire a reasoned connection assertion."""
        if not self._open.is_set():
            raise ConnectionError("Skimmi connection is closing")
        self._next_token += 1
        self._leases[self._next_token] = reason
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        owner = "callback" if task is None else (
            f"{task.get_name()}:{task.get_coro().__qualname__}"
        )
        self._lease_details[self._next_token] = (time.monotonic(), owner)
        return ConnectionLease(self, self._next_token, reason)

    def _release(self, token: int) -> None:
        self._lease_details.pop(token, None)
        if self._leases.pop(token, None) is not None and self._on_release is not None:
            self._on_release()

    async def wait_until_open(self) -> None:
        """Wait until graceful teardown has finished before acquiring ownership."""
        await self._open.wait()

    async def async_acquire(self, reason: ConnectionReason) -> ConnectionLease:
        """Acquire after closing, rechecking the event when a waiter resumes."""
        while True:
            await self._open.wait()
            if self._open.is_set():
                return self.acquire(reason)

    def begin_close(self) -> bool:
        """Atomically reserve idle teardown against new acquisitions."""
        if not self._open.is_set() or not self.can_disconnect():
            return False
        self._open.clear()
        return True

    def finish_close(self) -> None:
        """Allow acquisitions after the old transport has been removed."""
        self._open.set()

    async def run_shared(self, operation: Callable[[], Awaitable[None]]) -> None:
        """Run one connection setup operation shared by concurrent callers."""
        async with self._connect_lock:
            task = self._connect_task
            if task is None or task.done():
                self._session_id += 1
                lease = self.acquire(ConnectionReason.SNAPSHOT)
                task = asyncio.create_task(operation())
                self._connect_task = task

                def finish(completed: asyncio.Task[None]) -> None:
                    # The last waiter may have gone away before setup finished.
                    if self._connect_task is completed:
                        self._connect_task = None
                    lease.release()
                    if not completed.cancelled():
                        completed.exception()

                task.add_done_callback(finish)

        # Cancelling a waiter must leave setup running for other callers.
        await asyncio.wait({task})
        task.result()

    async def async_cancel_pending(self) -> None:
        """Cancel and await the shared connection setup, if any."""
        async with self._connect_lock:
            task = self._connect_task
            if task is None:
                return
            if not task.done():
                task.cancel()

        await asyncio.gather(task, return_exceptions=True)

        async with self._connect_lock:
            if self._connect_task is task:
                self._connect_task = None

    def notify_transport_lost(self) -> None:
        """Invalidate transport-bound work after a natural or forced loss."""
        self._transport_generation += 1

    def can_disconnect(self) -> bool:
        """Return whether a snapshot teardown may close the session."""
        return not self.held

    def describe(self) -> str:
        """Return compact lifecycle state for diagnostics."""
        reasons = ",".join(reason.value for reason in self.reasons) or "none"
        return (
            f"session={self._session_id} generation={self._transport_generation} "
            f"holds={reasons}"
        )

    def describe_leases(self) -> str:
        """Describe each live token without retaining its acquiring task."""
        now = time.monotonic()
        entries = []
        for token, reason in self._leases.items():
            acquired, owner = self._lease_details[token]
            entries.append(
                f"token={token} reason={reason.value} "
                f"age={max(0.0, now - acquired):.1f}s owner={owner}"
            )
        return "; ".join(entries) or "none"
