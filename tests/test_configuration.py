"""Tests for the Home Assistant configuration-number representation."""

import pytest

from custom_components.dolphin_skimmi.configuration import (
    CONFIGURATION_SETTINGS,
    MAX_WHOLE_MINUTES,
    minutes_to_seconds,
    seconds_to_minutes,
)


@pytest.mark.parametrize(
    ("setting_index", "minutes", "expected_seconds"),
    [
        (0, 1, 60),
        (0, MAX_WHOLE_MINUTES, MAX_WHOLE_MINUTES * 60),
        (1, 0, 0),
        (2, 1, 60),
    ],
)
def test_minutes_convert_to_unsigned_seconds(
    setting_index: int, minutes: int, expected_seconds: int
) -> None:
    assert minutes_to_seconds(CONFIGURATION_SETTINGS[setting_index], minutes) == (
        expected_seconds
    )


@pytest.mark.parametrize(
    ("setting_index", "minutes"),
    [
        (0, 0),
        (0, 1.5),
        (1, -1),
        (2, MAX_WHOLE_MINUTES + 1),
        (1, float("nan")),
    ],
)
def test_minutes_reject_values_outside_whole_minute_ranges(
    setting_index: int, minutes: float
) -> None:
    with pytest.raises(ValueError):
        minutes_to_seconds(CONFIGURATION_SETTINGS[setting_index], minutes)


def test_readback_converts_without_rounding_and_keeps_u16_bounds() -> None:
    assert seconds_to_minutes(601) == 601 / 60
    assert seconds_to_minutes(0xFFFF) == 0xFFFF / 60
    with pytest.raises(ValueError, match="unsigned 16-bit"):
        seconds_to_minutes(0x10000)
