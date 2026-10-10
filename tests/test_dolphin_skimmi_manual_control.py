"""Tests for the dependency-free Skimmi manual-control state machine."""

import asyncio

import pytest

from custom_components.dolphin_skimmi.manual_control import ManualControlStateMachine


class Harness:
    """Capture motor writes, fail-safe calls, and state changes."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, int, int]] = []
        self.safety_errors: list[BaseException | None] = []
        self.snapshots = []
        self.fail_send: BaseException | None = None
        loop = asyncio.get_running_loop()
        self.machine = ManualControlStateMachine(
            send_motor=self.send_motor,
            safety_stop=self.safety_stop,
            on_change=self.snapshots.append,
            monotonic=loop.time,
        )

    async def send_motor(self, speeds: tuple[int, int, int]) -> None:
        self.sent.append(speeds)
        if self.fail_send is not None:
            raise self.fail_send

    async def safety_stop(self, error: BaseException | None) -> None:
        self.safety_errors.append(error)


async def test_independent_latches_and_release_restore_composed_body() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction="forward", latch=True
    )
    await harness.machine.async_control(
        channel="front", direction="forward", latch=True
    )
    await harness.machine.async_control(
        channel="drive", direction="steer_left", timeout=5
    )
    await harness.machine.async_control(channel="drive", direction="release")

    assert harness.sent == [
        (-100, -100, 0),
        (-100, -100, -10),
        (-100, -20, -10),
        (-100, -100, -10),
    ]
    assert harness.machine.snapshot.drive_latch == "forward"
    assert harness.machine.snapshot.front_latch == "forward"
    harness.machine.clear()


async def test_reverse_steering_preserves_left_and_right_motor_sides() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction="backward", latch=True
    )
    await harness.machine.async_control(
        channel="drive", direction="steer_left", timeout=5
    )
    await harness.machine.async_control(
        channel="drive", direction="turn_right", timeout=5
    )

    assert harness.sent == [
        (100, 100, 0),
        (100, 20, 0),
        (100, -100, 0),
    ]
    harness.machine.clear()


async def test_steering_without_latch_rotates_in_place() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction="steer_right", timeout=5
    )
    assert harness.sent == [(100, -100, 0)]
    harness.machine.clear()


@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("forward", (-100, -100, 0)),
        ("backward", (100, 100, 0)),
        ("turn_left", (-100, 100, 0)),
        ("turn_right", (100, -100, 0)),
        ("steer_left", (-100, 100, 0)),
        ("steer_right", (100, -100, 0)),
    ],
)
async def test_every_unlatched_drive_direction_has_an_exact_motor_tuple(
    direction: str, expected: tuple[int, int, int]
) -> None:
    harness = Harness()
    await harness.machine.async_control(channel="drive", direction=direction, timeout=5)
    assert harness.sent == [expected]
    harness.machine.clear()


@pytest.mark.parametrize(
    ("latch", "steering", "expected"),
    [
        ("forward", "steer_left", (-100, -20, 0)),
        ("forward", "steer_right", (-20, -100, 0)),
        ("backward", "steer_left", (100, 20, 0)),
        ("backward", "steer_right", (20, 100, 0)),
    ],
)
async def test_curved_steering_composes_symmetrically_with_travel_latch(
    latch: str, steering: str, expected: tuple[int, int, int]
) -> None:
    harness = Harness()
    await harness.machine.async_control(channel="drive", direction=latch, latch=True)
    await harness.machine.async_control(channel="drive", direction=steering, timeout=5)
    assert harness.sent[-1] == expected
    harness.machine.clear()


@pytest.mark.parametrize(
    ("steering", "expected_after_latch_change"),
    [
        ("steer_left", (100, 20, 0)),
        ("steer_right", (20, 100, 0)),
    ],
)
async def test_changing_travel_latch_preserves_active_steering(
    steering: str, expected_after_latch_change: tuple[int, int, int]
) -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction="forward", latch=True
    )
    await harness.machine.async_control(channel="drive", direction=steering, timeout=5)
    await harness.machine.async_control(
        channel="drive", direction="backward", latch=True
    )

    assert harness.sent == [
        (-100, -100, 0),
        ((-100, -20, 0) if steering == "steer_left" else (-20, -100, 0)),
        expected_after_latch_change,
    ]
    assert harness.machine.snapshot.drive_command == steering
    assert harness.machine.snapshot.drive_latch == "backward"
    assert harness.machine.snapshot.drive_deadline is not None

    await harness.machine.async_control(channel="drive", direction="release")
    assert harness.sent[-1] == (100, 100, 0)
    harness.machine.clear()


async def test_front_reverse_release_restores_forward_latch() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="front", direction="forward", latch=True
    )
    await harness.machine.async_control(channel="front", direction="reverse", timeout=5)
    await harness.machine.async_control(channel="front", direction="release")
    await harness.machine.async_control(channel="front", direction="stop")

    assert harness.sent == [
        (0, 0, -10),
        (0, 0, 10),
        (0, 0, -10),
        (0, 0, 0),
    ]
    assert harness.machine.snapshot.front_latch is None


async def test_momentary_expiry_clears_both_channels_and_fails_safe() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="front", direction="forward", latch=True
    )
    await harness.machine.async_control(
        channel="drive", direction="forward", timeout=0.1
    )
    await asyncio.sleep(0.12)

    assert harness.machine.snapshot.drive_command == "stopped"
    assert harness.machine.snapshot.front_command == "stopped"
    assert harness.safety_errors == [None]


async def test_repeated_momentary_command_replaces_stale_deadline() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction="forward", timeout=0.1
    )
    await asyncio.sleep(0.06)
    await harness.machine.async_control(
        channel="drive", direction="forward", timeout=0.1
    )
    await asyncio.sleep(0.06)
    assert harness.safety_errors == []
    await asyncio.sleep(0.06)
    assert harness.safety_errors == [None]


async def test_momentary_deadline_starts_after_motor_send_ack() -> None:
    sent = asyncio.Event()
    release = asyncio.Event()
    safety_errors: list[BaseException | None] = []

    async def send_motor(_speeds: tuple[int, int, int]) -> None:
        sent.set()
        await release.wait()

    async def safety_stop(error: BaseException | None) -> None:
        safety_errors.append(error)

    machine = ManualControlStateMachine(
        send_motor=send_motor,
        safety_stop=safety_stop,
        monotonic=asyncio.get_running_loop().time,
    )
    action = asyncio.create_task(
        machine.async_control(channel="drive", direction="forward", timeout=0.1)
    )
    await sent.wait()
    assert machine.snapshot.drive_deadline is None
    release.set()
    await action
    assert machine.snapshot.drive_deadline is not None
    await asyncio.sleep(0.12)
    assert safety_errors == [None]


async def test_new_momentary_send_cancels_previous_lease_before_waiting() -> None:
    sent = asyncio.Event()
    release = asyncio.Event()
    safety_errors: list[BaseException | None] = []
    send_count = 0

    async def send_motor(_speeds: tuple[int, int, int]) -> None:
        nonlocal send_count
        send_count += 1
        if send_count == 2:
            sent.set()
            await release.wait()

    async def safety_stop(error: BaseException | None) -> None:
        safety_errors.append(error)

    machine = ManualControlStateMachine(
        send_motor=send_motor,
        safety_stop=safety_stop,
        monotonic=asyncio.get_running_loop().time,
    )
    await machine.async_control(channel="drive", direction="forward", timeout=0.1)
    await asyncio.sleep(0.06)
    action = asyncio.create_task(
        machine.async_control(channel="drive", direction="backward", timeout=1)
    )
    await sent.wait()
    await asyncio.sleep(0.06)

    assert safety_errors == []
    release.set()
    await action
    machine.clear()


async def test_raw_clears_latches_reports_exact_tuple_and_expires() -> None:
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction="forward", latch=True
    )
    await harness.machine.async_raw(
        right_speed=-128,
        left_speed=127,
        front_speed=10,
        timeout=0.1,
    )

    assert harness.sent[-1] == (-128, 127, 10)
    assert harness.machine.snapshot.drive_command == "raw"
    assert harness.machine.snapshot.drive_latch is None
    await asyncio.sleep(0.12)
    assert harness.machine.snapshot.raw_speeds is None
    assert harness.safety_errors == [None]


async def test_send_failure_clears_state_and_passes_error_to_safety_stop() -> None:
    harness = Harness()
    error = RuntimeError("write failed")
    harness.fail_send = error
    with pytest.raises(RuntimeError, match="write failed"):
        await harness.machine.async_control(
            channel="drive", direction="forward", latch=True
        )
    assert not harness.machine.snapshot.active
    assert harness.safety_errors == [error]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        (
            {"channel": "front", "direction": "turn_left", "timeout": 5},
            "invalid for front",
        ),
        (
            {"channel": "drive", "direction": "steer_left", "latch": True},
            "cannot be latched",
        ),
        (
            {"channel": "drive", "direction": "forward"},
            "requires timeout",
        ),
        (
            {"channel": "drive", "direction": "stop", "timeout": 5},
            "do not accept",
        ),
        (
            {"channel": "drive", "direction": "forward", "timeout": 31},
            "between 0.1 and 30.0",
        ),
    ],
)
async def test_high_level_validation(kwargs: dict[str, object], message: str) -> None:
    harness = Harness()
    with pytest.raises(ValueError, match=message):
        await harness.machine.async_control(**kwargs)  # type: ignore[arg-type]


async def test_raw_validation_rejects_out_of_range_speed() -> None:
    harness = Harness()
    with pytest.raises(ValueError, match="between -128 and 127"):
        await harness.machine.async_raw(
            right_speed=128, left_speed=0, front_speed=0, timeout=5
        )


@pytest.mark.parametrize("timeout", [0.09, 30.01])
async def test_raw_validation_rejects_out_of_range_timeout(timeout: float) -> None:
    harness = Harness()
    with pytest.raises(ValueError, match="between 0.1 and 30.0"):
        await harness.machine.async_raw(
            right_speed=0, left_speed=0, front_speed=0, timeout=timeout
        )


@pytest.mark.parametrize(
    "direction,speeds", [("turn_left", (-100, 100, 0)), ("turn_right", (100, -100, 0))]
)
async def test_turn_latches_survive_release(direction, speeds):
    harness = Harness()
    await harness.machine.async_control(
        channel="drive", direction=direction, latch=True
    )
    await harness.machine.async_control(channel="drive", direction="release")
    assert harness.machine.snapshot.drive_latch == direction
    assert harness.machine.current_speeds() == speeds
    await harness.machine.async_control(channel="drive", direction="stop")
    assert harness.machine.current_speeds() == (0, 0, 0)
    harness.machine.clear()
