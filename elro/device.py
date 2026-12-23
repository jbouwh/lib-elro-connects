"""Elro device class models."""

from __future__ import annotations

from enum import Enum


class DeviceType(Enum):
    """The DeviceType defines which kind of Elro device this is."""

    CO_ALARM = "0000", "1000", "2000", "0008", "1008", "2008", "000E", "100E", "200E"
    GAS_ALARM = "0002", "1002", "2002", "1006", "000A", "100A", "200A"
    SMOKE_ALARM = "0001", "1001", "2001", "0009", "1009", "2009"
    WATER_ALARM = "0004", "1004", "2004", "000C", "100C", "200C", "0012", "1012", "2012"
    HEAT_ALARM = "0003", "1003", "2003", "000B", "100B", "200B", "0011", "1011", "2011"
    FIRE_ALARM = "0005", "1109", "2109", "000D", "100D", "200D", "0013", "1013", "2013"

    GUARD = "0210", "1210", "2210"  # access control
    TEMPERATURE_SENSOR = "0102", "1102", "2102"  # TH_CHECK
    DOOR_WINDOW_SENSOR = "0101", "1101", "2101"  # DOOR_CHECK

    LOCK = "1213"
    MODE_BUTTON = "0305"
    BUTTON = "0301", "1301", "2301"
    LAMP = "020A", "120A", "220A"
    SOCKET = "0200", "1200", "2200"
    TWO_SOCKET = "0201", "1201", "2201"
    VALVE = "0208", "1208", "2208"
    CURTAIN = "0209", "1209", "2209"
    TEMP_CONTROL = "0215", "1215", "2215"
    DIMMING_MODULE = "0214", "1214", "2214"

    SOS_KEY = "0300", "1300", "2300"
    PIR_CHECK = "0100", "1100", "2100"

    def __new__(cls, *values):
        """Register every code of a type as an alias of the member."""
        obj = object.__new__(cls)
        # first value is canonical value
        obj._value_ = values[0]
        for other_value in values[1:]:
            cls._value2member_map_[other_value] = obj  # pylint: disable=maybe-no-member
        obj._all_values = values
        return obj

    def __repr__(self):
        """Show the member with all its codes."""
        return (
            f"<{self.__class__.__name__}.{self._name_}: "  # pylint: disable=maybe-no-member
            f"{', '.join([repr(v) for v in self._all_values])}>"
        )


# The last three characters identify the model, the first one the generation
_TYPE_CODES = {
    code[-3:]: device_type.name
    for device_type in DeviceType
    for code in device_type._all_values  # type: ignore[attr-defined]  # pylint: disable=no-member
}


def device_type_name(code: str) -> str | None:
    """Return the device type of a three or four character type code."""
    return _TYPE_CODES.get(code[-3:].upper())


# Represent alarm device types
ALARM_CO = "CO_ALARM"
ALARM_FIRE = "FIRE_ALARM"
ALARM_HEAT = "HEAT_ALARM"
ALARM_SMOKE = "SMOKE_ALARM"
ALARM_WATER = "WATER_ALARM"
DOOR_WINDOW_SENSOR = "DOOR_WINDOW_SENSOR"
SOCKET = "SOCKET"

# Represent device state attributes
ATTR_BATTERY_LEVEL = "battery"
ATTR_CO2 = "co2"
ATTR_NAME = "name"
ATTR_DEVICE_TYPE = "device_type"
ATTR_DEVICE_STATE = "device_state"
ATTR_DEVICE_VALUE = "device_value"
ATTR_HUMIDITY = "humidity"
ATTR_SIGNAL = "signal"
ATTR_TEMPERATURE = "temperature"

STATE_ALARM = "ALARM"
STATE_FAULT = "FAULT"
STATE_FIRE_ALARM = "FIRE ALARM"
STATE_LOW_BATTERY = "LOW BATTERY"
STATE_CLOSED = "CLOSED"
STATE_OPEN = "OPEN"
STATE_NORMAL = "NORMAL"
STATE_OFFLINE = "OFFLINE"
STATE_SILENCE = "SILENCE"
STATE_TEMPERATURE_ALARM = "TEMPERATURE ALARM"
STATE_TEST_ALARM = "TEST ALARM"
STATE_UNKNOWN = "UNKNOWN"

STATES_ON = (STATE_ALARM, STATE_FIRE_ALARM, STATE_TEST_ALARM, STATE_TEMPERATURE_ALARM)
STATES_OFFLINE = (STATE_OFFLINE,)

DEVICE_VALUE_OFF = "off"
DEVICE_VALUE_ON = "on"

# Represent the state of a device.
DEVICE_STATE = {
    "01": STATE_NORMAL,
    "11": STATE_FAULT,
    "12": STATE_FAULT,
    "13": STATE_LOW_BATTERY,
    "15": STATE_SILENCE,
    "17": STATE_TEST_ALARM,
    "18": STATE_TEMPERATURE_ALARM,
    "19": STATE_FIRE_ALARM,
    "22": STATE_FIRE_ALARM,
    "66": STATE_OPEN,  # OPEN windows sensor
    "50": STATE_SILENCE,  # K2
    "A0": STATE_OPEN,  # K2 door sensor
    "1B": STATE_SILENCE,
    "BB": STATE_TEST_ALARM,
    "55": STATE_ALARM,  # OPEN window sensor
    "AA": STATE_CLOSED,  # CLOSED window sensor
    "FE": STATE_UNKNOWN,
    "FF": STATE_OFFLINE,
}

DEVICE_VALUE = {
    0: DEVICE_VALUE_OFF,
    1: DEVICE_VALUE_ON,
}
