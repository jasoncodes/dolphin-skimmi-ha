"""Dependency-free serialized transport helpers for Dolphin Skimmi."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from .connection_manager import (
    ConnectionLease,
    ConnectionLifecycleManager,
    ConnectionReason,
)


class SerializedFrameWriter:
    """Serialize complete protocol-frame writes through one adapter callback."""

    def __init__(
        self,
        write_frame: Callable[[bytes], Awaitable[None]],
        *,
        acquire_lease: Callable[[ConnectionReason], ConnectionLease] | None = None,
    ) -> None:
        """Initialize the writer with the concrete transport write operation."""
        self._write_frame = write_frame
        self._lock = asyncio.Lock()
        self._acquire_lease = acquire_lease or ConnectionLifecycleManager().acquire

    async def write(self, frame: bytes) -> None:
        """Write one complete frame without interleaving another frame."""
        with self._acquire_lease(ConnectionReason.WRITE):
            async with self._lock:
                await self._write_frame(frame)
