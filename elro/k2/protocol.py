# Based on https://github.com/ldebruijn/elro-connects-k2-protocol (Apache-2.0),
# modified for lib-elro-connects. See elro/k2/NOTICE.
"""UDP framing for the ELRO Connects K2 local protocol.

Wire format (from ByteUtil.java):
  byte 0      random seed r
  bytes 1..n  each UTF-8 JSON byte XORed with (r ^ 0x23)

This is obfuscation, not encryption — the seed is transmitted in plaintext.

Some related hubs (reported for the Siterwell GS198A-C) exchange the same JSON
messages without the obfuscation, so both framings are supported.
"""

from __future__ import annotations

import json
import random
from typing import Any

from elro.utils import crc_maker, encode_name

UDP_PORT: int = 1025
XOR_CONST: int = 0x23
GATEWAY_PRODUCT_KEY: str = "a2AdG2E0EHL"
#: Added to a decoded inbound frame that arrived as plain JSON.
PLAINTEXT_MARKER: str = "_plaintext"


def encrypt_message(text: str) -> bytes:
    """Obfuscate a message with the XOR scheme of the K2."""
    seed = random.randrange(256)  # noqa: S311, obfuscation only
    key = seed ^ XOR_CONST
    return bytes([seed]) + bytes(b ^ key for b in text.encode("utf-8"))


def encode_message(text: str, plaintext: bool = False) -> bytes:
    """Frame a message the way the receiving hub expects it."""
    return text.encode("utf-8") if plaintext else encrypt_message(text)


def decode_plain_message(packet: bytes) -> dict[str, Any] | None:
    """Return the message if the packet is an unobfuscated JSON object."""
    if not packet.startswith(b"{"):
        return None
    try:
        obj = json.loads(packet.rstrip(b"\x00\r\n "))
    except ValueError:
        # An obfuscated frame whose random seed happens to be "{"
        return None
    return obj if isinstance(obj, dict) else None


def decrypt_message(packet: bytes) -> tuple[str, dict[str, Any] | None]:
    """Deobfuscate a packet into its text and parsed JSON, if any."""
    if not packet:
        return "", None
    key = packet[0] ^ XOR_CONST
    plain = bytes(b ^ key for b in packet[1:])
    text = plain.decode("utf-8", errors="replace").rstrip("\x00")
    # raw_decode does not skip leading whitespace itself
    start = len(text) - len(text.lstrip(" \t\n\r"))
    try:
        # Ignores trailing noise, and braces inside strings do not end the object
        obj, end = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError:
        return text, None
    return text[start:end], obj if isinstance(obj, dict) else None


def _compact(obj: dict[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def build_discovery(device_name: str = "NULL") -> str:
    """Build the frame that asks gateways to answer."""
    return _compact({"action": "IOT_KEY?", "devID": device_name})


def build_activation(device_name: str) -> str:
    """Build the frame that activates a gateway."""
    return _compact({"action": "IOT_KEY?", "devID": device_name})


def build_app_send(
    device_name: str,
    msg_id: int,
    cmd_code: int,
    rev_str1: str = "",
    rev_str2: str = "",
    rev_str3: str = "",
) -> str:
    """Build an appSend frame with a command for the gateway."""
    return _compact(
        {
            "action": "APP_SEND",
            "devID": device_name,
            "msg": {
                "msg_ID": msg_id,
                "CMD_CODE": cmd_code,
                "rev_str1": rev_str1,
                "rev_str2": rev_str2,
                "rev_str3": rev_str3,
            },
        }
    )


def device_name_code(name: str) -> str:
    """Return the rev_str2 of a CMD_CODE 5 that renames a sub-device.

    This is the name field of a CMD_CODE 17 record, with the CRC of its hex text
    after it. The Android app of the vendor for the K1 sends a name like this. It is
    not confirmed that a K2 wants the CRC: only change this function if it does not.
    Raises ValueError if the hub cannot store the name.
    """
    field = encode_name(name)
    return field + crc_maker(field)


def build_ack(device_name: str, msg_id: int, ack_for_code: int = 11) -> str:
    """Build the acknowledgement of a frame of the gateway."""
    return _compact(
        {
            "action": "APP_ACK",
            "devID": device_name,
            "msg": {
                "msg_ID": msg_id,
                "CMD_CODE": 11,
                "rev_str1": str(ack_for_code),
                "rev_str2": "OK",
                "rev_str3": "",
            },
        }
    )


def timezone_offset_code() -> str:
    """Return timezone offset in the format expected by CMD_CODE 54 rev_str2.

    Matches CoderUtils.getTimeZoneOffset(): 00HHMM for positive, 01HHMM for negative.
    """
    from datetime import datetime

    offset = datetime.now().astimezone().utcoffset()
    if offset is None:
        return "000000"
    minutes = int(offset.total_seconds() // 60)
    sign = "00" if minutes >= 0 else "01"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02X}{minutes % 60:02X}"
