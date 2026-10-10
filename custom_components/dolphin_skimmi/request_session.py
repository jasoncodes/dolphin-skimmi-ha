"""Dependency-free request correlation for Dolphin Skimmi protocol frames."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Generic, TypeVar

from .connection_manager import (
    ConnectionLease,
    ConnectionLifecycleManager,
    ConnectionReason,
)
from .protocol import (
    SUCCESS_ACK_BODY,
    ConfigurationReadError,
    ConfigurationReadResponse,
    ConfigurationWriteError,
    ConfigurationWriteResponse,
    ProtocolFrame,
    build_command_frame,
    build_configuration_read_body,
    build_configuration_write_body,
    parse_configuration_read_error,
    parse_configuration_read_response,
    parse_configuration_write_response,
)

T = TypeVar("T")


@dataclass
class PendingResponse(Generic[T]):
    """One registered response waiter and its correlation key."""

    key: Hashable
    future: asyncio.Future[T]


class ResponseRouter(Generic[T]):
    """Correlate FIFO responses by key with an oldest-request fallback."""

    def __init__(self) -> None:
        """Initialize an empty response router."""
        self._by_key: dict[Hashable, deque[PendingResponse[T]]] = {}
        self._order: deque[PendingResponse[T]] = deque()

    def register(self, key: Hashable) -> PendingResponse[T]:
        """Register and return a FIFO waiter for one response key."""
        pending = PendingResponse(
            key=key,
            future=asyncio.get_running_loop().create_future(),
        )
        self._by_key.setdefault(key, deque()).append(pending)
        self._order.append(pending)
        return pending

    def resolve(self, key: Hashable, value: T) -> bool:
        """Resolve the oldest pending response for ``key``."""
        queue = self._by_key.get(key)
        if not queue:
            return False
        pending = queue.popleft()
        if not queue:
            del self._by_key[key]
        self._remove_from_order(pending)
        if not pending.future.done():
            pending.future.set_result(value)
        return True

    def reject_oldest(self, error: BaseException) -> bool:
        """Reject the oldest pending request, regardless of its key."""
        while self._order:
            pending = self._order.popleft()
            queue = self._by_key.get(pending.key)
            if queue is None:
                continue
            try:
                queue.remove(pending)
            except ValueError:
                continue
            if not queue:
                del self._by_key[pending.key]
            if not pending.future.done():
                pending.future.set_exception(error)
            return True
        return False

    def remove(self, pending: PendingResponse[T]) -> None:
        """Remove a waiter that completed, timed out, or was cancelled."""
        queue = self._by_key.get(pending.key)
        if queue is not None:
            try:
                queue.remove(pending)
            except ValueError:
                pass
            if not queue:
                del self._by_key[pending.key]
        self._remove_from_order(pending)

        if not pending.future.done():
            pending.future.cancel()
        elif not pending.future.cancelled():
            # A write can fail while transport-loss handling has already failed
            # its response future. Consume that error even if no wait was reached.
            pending.future.exception()

    def fail(self, error: BaseException) -> None:
        """Fail and remove every pending request."""
        pending = list(self._order)
        self._by_key.clear()
        self._order.clear()
        for item in pending:
            if not item.future.done():
                item.future.set_exception(error)

    def _remove_from_order(self, pending: PendingResponse[T]) -> None:
        try:
            self._order.remove(pending)
        except ValueError:
            pass


@dataclass(frozen=True)
class ConfigurationPollResult:
    """One structured result emitted by bounded configuration polling."""

    timestamp: datetime
    sample: int
    group: int
    parameter: int
    result: ConfigurationReadResponse | ConfigurationReadError | Exception


class ConfigurationRequestSession:
    """Send and correlate ``0x0201`` writes and ``0x0202`` reads."""

    def __init__(
        self,
        *,
        send_frame: Callable[[bytes], Awaitable[None]],
        acquire_lease: Callable[[ConnectionReason], ConnectionLease] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        """Initialize the session with a serialized frame writer callback."""
        self._send_frame = send_frame
        self._acquire_lease = acquire_lease or ConnectionLifecycleManager().acquire
        self._monotonic = monotonic or time.monotonic
        self._responses: ResponseRouter[ConfigurationReadResponse] = ResponseRouter()
        self._write_responses: ResponseRouter[ConfigurationWriteResponse] = (
            ResponseRouter()
        )
        self._write_lock = asyncio.Lock()

    def accept_protocol_frame(self, frame: ProtocolFrame) -> None:
        """Resolve one configuration response or rejection."""
        write_response = parse_configuration_write_response(frame)
        if write_response is not None:
            self._write_responses.resolve(0x0201, write_response)
            return
        response = parse_configuration_read_response(frame)
        if response is not None:
            if not self._responses.resolve(
                (response.group, response.parameter), response
            ):
                return
            return
        error = parse_configuration_read_error(frame)
        if error is not None:
            self._responses.reject_oldest(error)

    def fail_pending(self, error: BaseException) -> None:
        """Fail outstanding reads and writes when the transport is stopped."""
        self._responses.fail(error)
        self._write_responses.fail(error)

    async def read_config(
        self, group: int, parameter: int, *, timeout: float = 5.0
    ) -> ConfigurationReadResponse:
        """Send one read-only configuration request and await its response."""
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        key = (group, parameter)
        lease = self._acquire_lease(ConnectionReason.SNAPSHOT)
        pending = self._responses.register(key)
        try:
            await self._send_frame(
                build_command_frame(0x0202, build_configuration_read_body(group, parameter))
            )
            return await asyncio.wait_for(pending.future, timeout=timeout)
        finally:
            self._responses.remove(pending)
            lease.release()

    async def write_config(
        self,
        group: int,
        parameter: int,
        value: int,
        *,
        timeout: float = 10.0,
    ) -> ConfigurationWriteResponse:
        """Write one configuration value and require its success ACK."""
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        body = build_configuration_write_body(group, parameter, value)
        with self._acquire_lease(ConnectionReason.CONFIG):
            async with self._write_lock:
                pending = self._write_responses.register(0x0201)
                try:
                    await self._send_frame(build_command_frame(0x0201, body))
                    response = await asyncio.wait_for(pending.future, timeout=timeout)
                    if response.body != SUCCESS_ACK_BODY:
                        raise ConfigurationWriteError(response)
                    return response
                finally:
                    self._write_responses.remove(pending)

    async def read_config_many(
        self,
        probes: list[tuple[int, int]],
        *,
        timeout: float = 5.0,
        max_in_flight: int = 4,
    ) -> list[ConfigurationReadResponse | Exception]:
        """Read several configuration pairs with bounded concurrency."""
        if not probes:
            raise ValueError("at least one configuration probe is required")
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if not 1 <= max_in_flight <= 8:
            raise ValueError("max_in_flight must be between 1 and 8")

        semaphore = asyncio.Semaphore(max_in_flight)

        async def read_one(group: int, parameter: int) -> ConfigurationReadResponse:
            async with semaphore:
                return await self.read_config(
                    group,
                    parameter,
                    timeout=min(5.0, timeout),
                )

        tasks = [
            asyncio.create_task(read_one(group, parameter))
            for group, parameter in probes
        ]
        try:
            done, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        results: list[ConfigurationReadResponse | Exception] = []
        for task in tasks:
            if task not in done:
                results.append(TimeoutError())
                continue
            error = task.exception()
            if isinstance(error, Exception):
                results.append(error)
            else:
                results.append(task.result())
        return results

    async def poll_config(
        self,
        probes: list[tuple[int, int]],
        seconds: float,
        interval: float,
        max_in_flight: int,
    ) -> AsyncIterator[ConfigurationPollResult]:
        """Yield bounded configuration samples without presentation side effects."""
        if seconds <= 0 or interval <= 0:
            raise ValueError("seconds and interval must be greater than zero")
        if not probes:
            raise ValueError("at least one configuration probe is required")
        if not 1 <= max_in_flight <= 8:
            raise ValueError("max_in_flight must be between 1 and 8")

        deadline = self._monotonic() + seconds
        sample = 0
        while self._monotonic() < deadline:
            sample += 1
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            waves = (len(probes) + max_in_flight - 1) // max_in_flight
            round_timeout = min(remaining, max(5.0, waves * 5.0))
            timestamp = datetime.now(UTC)
            results = await self.read_config_many(
                probes,
                timeout=round_timeout,
                max_in_flight=max_in_flight,
            )
            for (group, parameter), result in zip(probes, results):
                yield ConfigurationPollResult(
                    timestamp=timestamp,
                    sample=sample,
                    group=group,
                    parameter=parameter,
                    result=result,
                )
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))
