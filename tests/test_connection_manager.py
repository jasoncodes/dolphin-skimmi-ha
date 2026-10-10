import asyncio

import pytest

from custom_components.dolphin_skimmi.connection_manager import (
    ConnectionLifecycleManager,
    ConnectionReason,
)


def test_manual_lease_is_reasoned_and_idempotent() -> None:
    manager = ConnectionLifecycleManager()
    lease = manager.acquire(ConnectionReason.MANUAL)

    assert manager.held
    assert manager.manual_held
    assert manager.reasons == (ConnectionReason.MANUAL,)
    assert not manager.can_disconnect()

    lease.release()
    lease.release()

    assert not manager.held
    assert manager.can_disconnect()


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_connection_setup() -> None:
    manager = ConnectionLifecycleManager()
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def setup() -> None:
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()

    tasks = [
        asyncio.create_task(manager.run_shared(setup))
        for _ in range(4)
    ]
    await started.wait()
    assert calls == 1

    finish.set()
    await asyncio.gather(*tasks)
    assert manager.session_id == 1


@pytest.mark.asyncio
async def test_failed_shared_setup_is_seen_by_all_callers() -> None:
    manager = ConnectionLifecycleManager()
    error = RuntimeError("setup failed")

    async def setup() -> None:
        raise error

    results = await asyncio.gather(
        *(manager.run_shared(setup) for _ in range(3)),
        return_exceptions=True,
    )

    assert results == [error, error, error]
    assert manager.session_id == 1


@pytest.mark.asyncio
async def test_cancel_pending_stops_shared_connection_setup() -> None:
    manager = ConnectionLifecycleManager()
    started = asyncio.Event()

    async def setup() -> None:
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(manager.run_shared(setup))
    await started.wait()

    await manager.async_cancel_pending()
    await asyncio.gather(task, return_exceptions=True)

    assert task.done()


def test_lease_diagnostics_distinguish_same_reason_and_remove_released_tokens(monkeypatch):
    monkeypatch.setattr("custom_components.dolphin_skimmi.connection_manager.time.monotonic", lambda: 100.0)
    manager = ConnectionLifecycleManager()
    first = manager.acquire(ConnectionReason.TELEMETRY)
    second = manager.acquire(ConnectionReason.TELEMETRY)
    monkeypatch.setattr("custom_components.dolphin_skimmi.connection_manager.time.monotonic", lambda: 112.5)
    description = manager.describe_leases()
    assert "token=1 reason=telemetry age=12.5s owner=callback" in description
    assert "token=2 reason=telemetry age=12.5s owner=callback" in description
    first.release()
    assert "token=1 " not in manager.describe_leases()
    assert "token=2 " in manager.describe_leases()
    second.release()
    assert manager.describe_leases() == "none"
    assert manager._lease_details == {}


@pytest.mark.parametrize("fail", [False, True])
async def test_cancelled_waiter_does_not_cache_completed_setup(fail: bool) -> None:
    released = asyncio.Event()
    manager = ConnectionLifecycleManager(on_release=released.set)
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def setup() -> None:
        calls.append("first")
        started.set()
        await finish.wait()
        if fail:
            raise ConnectionError("first setup failed")

    async def retry() -> None:
        calls.append("retry")

    waiter = asyncio.create_task(manager.run_shared(setup))
    await started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert manager.held
    finish.set()
    await asyncio.wait_for(released.wait(), timeout=1)
    assert not manager.held
    await manager.run_shared(retry)
    assert calls == ["first", "retry"]
    assert not manager.held
