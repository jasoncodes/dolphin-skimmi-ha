"""Dependency-free sensor metadata shared by the integration frontends."""

from .telemetry import SensorKey

# Home Assistant uses these values as translation keys.  Keep them outside
# sensor.py so the standalone CLI can use the same sensor inventory without
# importing Home Assistant itself.
SENSOR_TRANSLATION_KEYS: dict[str, str] = {
    SensorKey.BATTERY_VOLTAGE: "battery_voltage",
    SensorKey.CONSUMPTION_CURRENT: "consumption_current",
    SensorKey.BATTERY_TEMPERATURE: "battery_temperature",
    SensorKey.BATTERY_SOC: "battery_soc",
    SensorKey.PV_VOLTAGE: "pv_voltage",
    SensorKey.CHARGE_CURRENT: "charge_current",
    SensorKey.DEVICE_UPTIME: "device_uptime",
    SensorKey.OPERATING_STATE: "operating_state",
    SensorKey.OPERATING_MODE: "operating_mode",
    SensorKey.CHARGE_SOURCE: "charge_source",
    SensorKey.CYCLE_DURATION: "cycle_duration",
    SensorKey.CYCLE_COMPLETION_TIME: "cycle_completion_time",
    SensorKey.LAST_QUICK_UPDATE: "last_quick_update",
    SensorKey.LAST_FULL_UPDATE: "last_full_update",
    SensorKey.SOFTWARE_VERSION: "software_version",
    SensorKey.CLEANING_PROGRAM: "cleaning_program",
    SensorKey.ERROR_CODE: "error_code",
    SensorKey.PCB_OPERATING_HOURS: "pcb_operating_hours",
    SensorKey.CLEANING_CYCLE_COUNTER: "cleaning_cycle_counter",
    SensorKey.CHARGING_COUNTER: "charging_counter",
    SensorKey.MOTOR_FAULT_RATE: "motor_fault_rate",
}


# English names mirror strings.json and are used only for standalone CLI
# output.  Home Assistant remains responsible for localized entity names.
SENSOR_LABELS: dict[str, str] = {
    SensorKey.BATTERY_VOLTAGE: "Battery voltage",
    SensorKey.CONSUMPTION_CURRENT: "Consumption current",
    SensorKey.BATTERY_TEMPERATURE: "Battery temperature",
    SensorKey.BATTERY_SOC: "Battery SoC",
    SensorKey.PV_VOLTAGE: "PV voltage",
    SensorKey.CHARGE_CURRENT: "Charge current",
    SensorKey.DEVICE_UPTIME: "Device uptime",
    SensorKey.OPERATING_STATE: "Operating state",
    SensorKey.OPERATING_MODE: "Operating mode",
    SensorKey.CHARGE_SOURCE: "Charge source",
    SensorKey.CYCLE_DURATION: "Cycle duration",
    SensorKey.CYCLE_COMPLETION_TIME: "Cycle completion time",
    SensorKey.LAST_QUICK_UPDATE: "Last quick update",
    SensorKey.LAST_FULL_UPDATE: "Last full update",
    SensorKey.SOFTWARE_VERSION: "Software version",
    SensorKey.CLEANING_PROGRAM: "Cleaning program",
    SensorKey.ERROR_CODE: "Error code",
    SensorKey.PCB_OPERATING_HOURS: "PCB operating hours",
    SensorKey.CLEANING_CYCLE_COUNTER: "Cleaning cycle counter",
    SensorKey.CHARGING_COUNTER: "Charging counter",
    SensorKey.MOTOR_FAULT_RATE: "Motor faults in last 10 seconds",
}
