"""Utilities to support Elro Connects hubs."""

from __future__ import annotations

import collections
import json
import logging
import re
from typing import Any, NamedTuple

from elro.device import (
    ATTR_DEVICE_STATE,
    ATTR_HUMIDITY,
    ATTR_TEMPERATURE,
    DEVICE_STATE,
    DEVICE_VALUE,
    STATE_NORMAL,
    STATE_OFFLINE,
    DeviceType,
)

_LOGGER = logging.getLogger(__name__)

# From the ByteUtil class, needed by CRC_maker
AUCHCRCHI = (
    b"\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x00\xc1"
    b"\x81@\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1\x81@\x00\xc1\x81@\x01"
    b"\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A"
    b"\x00\xc1\x81@\x00\xc1\x81@\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x01\xc0"
    b"\x80A\x00\xc1\x81@\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1\x81@\x01"
    b"\xc0\x80A\x00\xc1\x81@\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1\x81@"
    b"\x00\xc1\x81@\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1"
    b"\x81@\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x00"
    b"\xc1\x81@\x00\xc1\x81@\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x01\xc0\x80A"
    b"\x00\xc1\x81@\x01\xc0\x80A\x00\xc1\x81@\x00\xc1\x81@\x01\xc0\x80A\x01\xc0"
    b"\x80A\x00\xc1\x81@\x00\xc1\x81@\x01\xc0\x80A\x00\xc1\x81@\x01\xc0\x80A\x01"
    b"\xc0\x80A\x00\xc1\x81@"
)
# From the ByteUtil class, needed by CRC_maker
AUCHCRCLO = (
    b"\x00\xc0\xc1\x01\xc3\x03\x02\xc2\xc6\x06\x07\xc7\x05\xc5\xc4\x04\xcc\x0c\r"
    b"\xcd\x0f\xcf\xce\x0e\n\xca\xcb\x0b\xc9\t\x08\xc8\xd8\x18\x19\xd9\x1b\xdb\xda"
    b"\x1a\x1e\xde\xdf\x1f\xdd\x1d\x1c\xdc\x14\xd4\xd5\x15\xd7\x17\x16\xd6\xd2\x12"
    b"\x13\xd3\x11\xd1\xd0\x10\xf001\xf13\xf3\xf226\xf6\xf77\xf554\xf4<\xfc\xfd="
    b"\xff?>\xfe\xfa:;\xfb9\xf9\xf88(\xe8\xe9)\xeb+*\xea\xee./\xef-\xed\xec,\xe4$%"
    b"\xe5'\xe7\xe6&\"\xe2\xe3#\xe1! \xe0\xa0`a\xa1c\xa3\xa2bf\xa6\xa7g\xa5ed\xa4l"
    b"\xac\xadm\xafon\xae\xaajk\xabi\xa9\xa8hx\xb8\xb9y\xbb{z\xba\xbe~\x7f\xbf}\xbd"
    b"\xbc|\xb4tu\xb5w\xb7\xb6vr\xb2\xb3s\xb1qp\xb0P\x90\x91Q\x93SR\x92\x96VW\x97U"
    b"\x95\x94T\x9c\\]\x9d_\x9f\x9e^Z\x9a\x9b[\x99YX\x98\x88HI\x89K\x8b\x8aJN\x8e"
    b"\x8fO\x8dML\x8cD\x84\x85E\x87GF\x86\x82BC\x83A\x81\x80@"
)


def decode_name(name_hex: str) -> str:
    """Decode a GBK name field, padded with "@" and terminated with "$"."""
    name = bytes.fromhex(name_hex).decode("gbk", errors="replace")
    # Only the leading "@" is padding, a name can contain one too
    return name.split("$")[0].lstrip("@")


def get_string_from_ascii(input_string):
    """
    Decode a device name of 32 hex characters.

    Reverse engineered from the CoderUtils class in the ELRO Android app.

    :param input: A hex string
    :return: A string
    """
    if len(input_string) != 32:
        raise ValueError(f"input {input_string} has not the required length of 32.")

    return decode_name(input_string)


def get_ascii(input_string: str) -> str | None:
    """Encode a string to hex for API use."""
    #
    # This function is partially reversed engineered and translated to python
    # based on the CoderUtils class in the ELRO Android app

    # :param input: A string
    # :return: A hex string

    # Pattern("^[_\-a-zA-Z0-9 ]*$"

    countf = 0

    countf = 15 - len(input_string.encode("GBK"))

    if countf < 0:
        _LOGGER.error("Input is to long '%s'", input_string)
        return None

    str_whitespace = ""
    for _ in range(countf):
        str_whitespace += "@"

    new_name = str_whitespace + input_string + "$"

    # This is the original code and thus where the python code differs.
    # Because this is not used, GBK encoding is probably not fully supported

    # byte[] nameBt = new byte[16];
    # try {
    #    nameBt = newname.getBytes("GBK");
    # } catch (UnsupportedEncodingException e) {
    #    e.printStackTrace();
    # }

    # String ds = "";
    # for(int i=0;i<nameBt.length;i++){
    #    String str = ByteUtil.convertByte2HexString(nameBt[i]);
    #    ds+=str;
    # }

    # These two functions are also used, from the ByteUtils
    # public static String convertByte2HexString(byte b) {
    #    char u8 = convertByte2Uint8(b);
    #    String buf = Integer.toHexString(u8);
    #    if (buf.length() == 1) {
    #        buf = '0' + buf;
    #    }
    #    return buf;
    # }

    # public static char combine2bytesToU16(byte high, byte low) {
    #    char highU8 = convertByte2Uint8(high);
    #    char lowU8 = convertByte2Uint8(low);
    #    return (char) (highU8 << 8 | lowU8);
    # }

    return new_name.encode("GBK").hex()


# The number of bytes that a hub stores for a name, without its "$"
MAX_NAME_LENGTH = 15


def encode_name(name: str) -> str:
    """Encode a name as a GBK name field of 32 hex characters.

    This is the reverse of decode_name. Raises ValueError if a hub cannot store
    the name, or would return another one.
    """
    try:
        length = len(name.encode("gbk"))
    except UnicodeEncodeError as err:
        raise ValueError("The name has unsupported characters") from err
    if not name.strip():
        raise ValueError("The name is empty")
    if length > MAX_NAME_LENGTH:
        raise ValueError(
            f"The name has {length} bytes, the maximum is {MAX_NAME_LENGTH}."
            " Accented characters take 2 bytes"
        )
    if "$" in name or name.startswith("@"):
        raise ValueError("The name cannot have a $, or start with @")
    field = get_ascii(name)
    assert field is not None
    return field


def crc_maker(msg):
    """
    Create a CRC string.

    Reverse engineered from the ByteUtil class in the ELRO Android app.

    :param input: The string to create a CRC for
    :return: A CRC string
    """
    crc_hi_1 = 0
    crc_lo_1 = 0
    msg_length = len(msg)
    index = 0
    crc_index = 0
    uch_crc_hi = 0xFF
    uch_crc_lo = 0xFF

    while index < msg_length:
        char_code = ord(msg[index])

        crc_index = uch_crc_hi ^ char_code
        uch_crc_hi = uch_crc_lo ^ AUCHCRCHI[crc_index]
        uch_crc_lo = AUCHCRCLO[crc_index]

        index = index + 1

    crc_lo_1 = uch_crc_hi
    crc_lo_2 = int(crc_lo_1)
    crc_lo_3 = hex(crc_lo_2)[2:]
    if len(crc_lo_3) < 2:
        crc_lo_3 = "0" + crc_lo_3

    crc_hi_1 = uch_crc_lo
    crc_hi_2 = int(crc_hi_1)
    crc_hi_3 = hex(crc_hi_2)[2:]
    if len(crc_hi_3) < 2:
        crc_hi_3 = "0" + crc_hi_3

    return f"{crc_hi_3.upper()}{crc_lo_3.upper()}"


def crc_maker_char(msg):
    """
    Create a CRC string.

    Reverse engineered from the ByteUtil class in the ELRO Android app.

    :param input: The string to create a CRC for
    :return: A CRC string
    """

    crc_hi_1 = 0
    crc_lo_1 = 0
    index = 0
    crc_index = 0
    uch_crc_hi = 0xFF
    uch_crc_lo = 0xFF

    msg_length = int(len(msg) / 2)
    content = []

    for _ in range(msg_length):
        val = chr(int((msg[0:2]), 16))
        content.append(val)
        msg = msg[2:]

    while index < msg_length:
        char_code = ord(content[index])

        crc_index = uch_crc_hi ^ char_code
        uch_crc_hi = uch_crc_lo ^ AUCHCRCHI[crc_index]
        uch_crc_lo = AUCHCRCLO[crc_index]

        index = index + 1

    crc_lo_1 = uch_crc_hi
    crc_lo_2 = int(crc_lo_1)
    crc_lo_3 = hex(crc_lo_2)[2:]
    if len(crc_lo_3) < 2:
        crc_lo_3 = "0" + crc_lo_3

    crc_hi_1 = uch_crc_lo
    crc_hi_2 = int(crc_hi_1)
    crc_hi_3 = hex(crc_hi_2)[2:]
    if len(crc_hi_3) < 2:
        crc_hi_3 = "0" + crc_hi_3

    return f"{crc_hi_3.upper()}{crc_lo_3.upper()}"


def get_eq_crc(devices):
    """
    Build a CRC string based on device ids and device statuses.

    Reverse engineered from the CoderUtils class in the ELRO Android app.

    :param devices: Device statuses, keyed by device id.
    """
    sorted_devices = collections.OrderedDict(sorted(devices.items()))
    list_length = int(list(sorted_devices.keys())[-1])

    status_crc = ""
    for i in range(list_length + 1):
        if i + 1 in sorted_devices:
            status_crc += crc_maker_char(sorted_devices[i + 1])
        elif i < (list_length):
            status_crc += "0000"

    num = ""
    list_length_for_hex = hex(list_length * 2 + 2)[2:]
    if len(list_length_for_hex) < 4:
        i = 4 - len(list_length_for_hex)
        num = list_length_for_hex.rjust(i + len(list_length_for_hex), "0")
    else:
        num = list_length_for_hex

    return num + status_crc


def update_state_data(
    data: dict[int, dict[str, Any]] | None,
    data_update: dict[int, dict[str, Any]] | None,
) -> None:
    """Update the state."""
    if data_update is None or data is None:
        return
    for key in data_update:
        if key not in data:
            data[key] = data_update[key]
        else:
            data[key].update(data_update[key])


def get_device_names(content: list) -> dict:
    """Return device names."""
    # answer_content
    return {
        int(data["answer_content"][0:4], 16): {
            "name": get_string_from_ascii(data["answer_content"][4:])
        }
        for data in content
    }


def set_device_name(argv: dict) -> None:
    """Convert the device_name attribute to a hex representation including crc.

    Raises ValueError if the hub cannot store the name.
    """
    if device_name := argv.get("device_name"):
        field = encode_name(device_name)
        # The app calculates the CRC of the hex text, not of the name itself
        argv["device_name"] = f"{field}{crc_maker(field)}"
    else:
        raise ValueError("Value for device_name is not set!")


def decode_device_status(device_type: str, status: str) -> dict[str, Any]:
    """Decode an 8 character status, which K1 and K2 hubs share.

    The status is SSBBXXVV: signal, battery, device state and device value. An
    alarm message can have a status without the value, which is left out then.
    A temperature sensor holds its temperature and humidity in XXVV.
    """
    device_state = status[4:6].upper()
    if device_state == "AA" and device_type != DeviceType.DOOR_WINDOW_SENSOR.name:
        state = STATE_NORMAL
    else:
        # return hex device state if it is not known
        state = DEVICE_STATE.get(device_state, device_state)
    data = {
        "device_type": device_type,
        "signal": int(status[0:2], 16),
        "battery": int(status[2:4], 16),
        "device_state": state,
    }
    if len(status) != 6:
        device_value = int(status[6:8], 16)
        # return hex device value if it is not known
        data["device_value"] = DEVICE_VALUE.get(device_value, hex(device_value))
        data["device_value_data"] = device_value
    if device_type == DeviceType.TEMPERATURE_SENSOR.name:
        data.update(_temperature_sensor_state(status))
    return data


# Whole bytes, a missing character would shift the fields
_HEX_BYTES = re.compile(r"(?:[0-9A-Fa-f]{2})+")


class StatusReport(NamedTuple):
    """The status in an alarm message, with the type code of the device."""

    device_id: int
    type_code: str
    status: str


def parse_alarm_report(message: Any) -> StatusReport | None:
    """Parse the hex message that a K1 or K2 hub sends for an alarm.

    Layout, confirmed with the test button of a fire alarm and a real water alarm on
    a K1, and the test button of a smoke alarm on a GS198A-C hub (K2):
      [0:4]    the number of bytes after it: "000B" or "000A" (K1), "000C" (K2)
      [4:6]    event type: "AC" = scene, "BC" = reminder, else an event
               ("AD" on the K1, "A1" on the K2)
      [6:10]   device ID, 0 for an event of the hub itself
      [10:14]  type code of the device
      [14:22]  the 8-char device status, [14:24] for a repeater (not confirmed),
               [14:20] in a message with "000A", which has no device value
      the rest the CRC of the bytes before it (K1), or unknown (K2)

    Returns None for an event that is not about a device, and raises ValueError
    if the message cannot be decoded.
    """
    if not isinstance(message, str) or not _HEX_BYTES.fullmatch(message):
        raise ValueError("not a string of hex bytes")
    if len(message) < 6:
        raise ValueError("too short")
    if message[4:6].upper() in {"AC", "BC"}:
        return None
    if len(message) < 10:
        raise ValueError("too short")
    if (device_id := int(message[6:10], 16)) == 0:
        return None

    type_code = message[10:14]
    end = 24 if type_code.endswith("401") else 22
    if message[:4].upper() == "000A":
        end = 20
    if len(message) < end:
        raise ValueError("too short")
    if type_code.upper() == "FFFF":
        raise ValueError("no device type")
    return StatusReport(device_id, type_code, message[14:end])


def hide_hub_id(message: Any, hub_id: str) -> str:
    """Return a message for the log, that people share, without the ID of the hub."""
    # Also hide it without its prefix
    pattern = re.escape(hub_id.removeprefix("ST_"))
    return re.sub(pattern, "***", repr(message), flags=re.IGNORECASE)


def _temperature_sensor_state(device_status: str) -> dict[str, Any]:
    """Get the temperature and humidity of a temperature sensor.

    Based on THCheckDetailActivity in the Siterwell app, the status is
    SSBBTTHH, with the temperature (TT) as a signed byte in degrees Celsius
    and the relative humidity (HH) in %. Out of range values mean offline.
    """
    temperature = int(device_status[4:6], 16)
    if temperature >= 0x80:
        temperature -= 0x100
    humidity = int(device_status[6:8], 16)
    if not -40 <= temperature <= 100 or humidity > 100:
        return {ATTR_DEVICE_STATE: STATE_OFFLINE}
    return {
        ATTR_DEVICE_STATE: STATE_NORMAL,
        ATTR_TEMPERATURE: temperature,
        ATTR_HUMIDITY: humidity,
    }


def get_device_states(content: list) -> dict[str, Any]:
    """Return device states."""
    return_dict = {}
    for hexdata in content:
        try:
            device_type = DeviceType(hexdata["device_name"]).name
        except ValueError:
            # Unsupported record, skip and continue silently
            continue
        return_dict[hexdata["device_ID"]] = decode_device_status(
            device_type, hexdata["device_status"]
        ) | {"device_status_data": hexdata}
    return return_dict


def get_default(content: list) -> dict:
    """Return content from ascii."""
    return dict(enumerate(content))


def validate_json(raw_data: bytes) -> dict:
    """Process the JSON basis response, work-a-round synatx errors."""
    json_string = raw_data.decode("utf-8")
    try:
        data = json.loads(json_string)
    except json.decoder.JSONDecodeError:
        # Try correct the malformed JSON status string missing to closing brackets
        data = json.loads(json_string + "}}")
    return data
