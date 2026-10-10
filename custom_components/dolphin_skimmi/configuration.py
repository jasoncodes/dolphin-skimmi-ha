"""Home Assistant-facing configuration setting definitions."""

import math
from dataclasses import dataclass

MAX_WHOLE_MINUTES = 0xFFFF // 60

ECO_CLEANING_DURATION = "eco_cleaning_duration"
ECO_DAYTIME_DELAY = "eco_daytime_delay"
ECO_NIGHTTIME_DELAY = "eco_nighttime_delay"


@dataclass(frozen=True)
class ConfigurationSetting:
    """One 16-bit setting exposed as a whole-minute number entity."""

    key: str
    group: int
    parameter: int
    minimum_minutes: int


CONFIGURATION_SETTINGS: tuple[ConfigurationSetting, ...] = (
    ConfigurationSetting(ECO_CLEANING_DURATION, 0x15, 0x01, 1),
    ConfigurationSetting(ECO_DAYTIME_DELAY, 0x15, 0x02, 0),
    ConfigurationSetting(ECO_NIGHTTIME_DELAY, 0x13, 0x02, 0),
)
CONFIGURATION_SETTING_BY_KEY = {
    setting.key: setting for setting in CONFIGURATION_SETTINGS
}


def minutes_to_seconds(setting: ConfigurationSetting, minutes: float) -> int:
    """Validate a number entity value and convert whole minutes to seconds."""
    try:
        numeric_minutes = float(minutes)
    except (TypeError, ValueError, OverflowError) as err:
        raise ValueError("configuration values must be finite whole minutes") from err
    if not math.isfinite(numeric_minutes) or not numeric_minutes.is_integer():
        raise ValueError("configuration values must be whole minutes")
    whole_minutes = int(numeric_minutes)
    if not setting.minimum_minutes <= whole_minutes <= MAX_WHOLE_MINUTES:
        raise ValueError(
            f"{setting.key} must be between {setting.minimum_minutes} and "
            f"{MAX_WHOLE_MINUTES} minutes"
        )
    return whole_minutes * 60


def seconds_to_minutes(seconds: int) -> float:
    """Convert an exact protocol readback to minutes without rounding."""
    if not 0 <= seconds <= 0xFFFF:
        raise ValueError("configuration values must fit in unsigned 16-bit seconds")
    return seconds / 60
