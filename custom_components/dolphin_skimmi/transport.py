"""Dependency-free serialized transport helpers for Dolphin Skimmi."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from .connection_manager import (
    ConnectionLease,
    ConnectionLifecycleManager,
    ConnectionReason,
)
from .protocol import (
    ProtocolFrame,
    parse_battery_response,
    parse_configuration_read_error,
    parse_configuration_read_response,
    parse_device_info_response,
    parse_frames,
    parse_system_status,
)

_LOGGER = logging.getLogger("dolphin_skimmi")


class SerializedFrameWriter:
    """Serialize complete protocol-frame writes through one adapter callback."""

    READ_TIMEOUT_SECONDS = 10.0

    def __init__(
        self,
        write_frame: Callable[[bytes], Awaitable[None]],
        *,
        acquire_lease: Callable[[ConnectionReason], ConnectionLease] | None = None,
        serialize_reads: bool = False,
    ) -> None:
        """Initialize the writer with the concrete transport write operation."""
        self._write_frame = write_frame
        self._lock = asyncio.Lock()
        self._serialize_reads = serialize_reads
        self._read_lock = asyncio.Lock()
        self._read_pending: (
            tuple[object, asyncio.Future[None], asyncio.TimerHandle, float] | None
        ) = None
        self._generation = 0
        self._acquire_lease = acquire_lease or ConnectionLifecycleManager().acquire

    async def write(self, frame: bytes) -> None:
        """Write one complete frame without interleaving another frame."""
        with self._acquire_lease(ConnectionReason.WRITE):
            frames, _ = parse_frames(frame)
            key = None
            if self._serialize_reads and len(frames) == 1:
                request = frames[0]
                if request.opcode in {"0d00", "0701", "1300"}:
                    key = request.opcode
                elif request.opcode == "0202" and len(request.body) >= 2:
                    key = (request.opcode, request.body[0], request.body[1])
            if key is None:
                # Controls share only the short write lock, never the reply wait.
                async with self._lock:
                    await self._write_frame(frame)
                return
            generation = self._generation
            async with self._read_lock:
                if self._read_pending is not None:
                    await asyncio.shield(self._read_pending[1])
                if generation != self._generation:
                    raise ConnectionError("Skimmi read session stopped")
                future = asyncio.get_running_loop().create_future()
                timer = asyncio.get_running_loop().call_later(
                    self.READ_TIMEOUT_SECONDS, self._finish_read, "timeout"
                )
                self._read_pending = (key, future, timer, time.monotonic())
                try:
                    async with self._lock:
                        await self._write_frame(frame)
                except BaseException:
                    self._finish_read("write interrupted")
                    raise

    def accept_protocol_frame(self, frame: ProtocolFrame) -> None:
        """Allow the next read only after a valid matching response."""
        if self._read_pending is None:
            return
        key = self._read_pending[0]
        if frame.opcode == "0202":
            response = parse_configuration_read_response(frame)
            if response is not None and key == (
                "0202", response.group, response.parameter
            ):
                self._finish_read("response")
            elif (
                isinstance(key, tuple)
                and parse_configuration_read_error(frame) is not None
            ):
                self._finish_read("rejection")
        elif frame.opcode == key:
            parser = {
                "0d00": parse_battery_response,
                "0701": parse_system_status,
                "1300": parse_device_info_response,
            }.get(frame.opcode)
            if parser is not None and parser(frame) is not None:
                self._finish_read("response")

    def _finish_read(self, outcome: str) -> None:
        pending = self._read_pending
        if pending is None:
            return
        self._read_pending = None
        key, future, timer, started = pending
        timer.cancel()
        _LOGGER.debug(
            "Serialized poll read %s ended %s after %.3fs",
            key, outcome, time.monotonic() - started,
        )
        if not future.done():
            future.set_result(None)

    def reset(self) -> None:
        """Invalidate queued reads and release transport-bound reply waiting."""
        self._generation += 1
        self._finish_read("transport stopped")
