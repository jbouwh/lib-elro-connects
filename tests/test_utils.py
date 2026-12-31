"""Test the elro connects utilities."""

import pytest

from elro.device import STATE_CLOSED, STATE_NORMAL, STATE_OPEN
from elro.utils import (
    decode_name,
    encode_name,
    get_device_states,
    get_string_from_ascii,
)


@pytest.mark.parametrize(
    ("device_name", "device_status", "expected_state"),
    [
        ("0101", "0315AAFF", STATE_CLOSED),
        ("0101", "045E66FF", STATE_OPEN),
        ("0013", "0447AAAD", STATE_NORMAL),
    ],
)
def test_get_device_states(device_name, device_status, expected_state):
    """Test the device state is derived using the device type."""
    content = [
        {"device_ID": 1, "device_name": device_name, "device_status": device_status}
    ]
    assert get_device_states(content)[1]["device_state"] == expected_state


def test_get_string_from_ascii_wrong_length():
    """Test the error names the input that has the wrong length."""
    with pytest.raises(ValueError, match="input 4040 has not the required length"):
        get_string_from_ascii("4040")


@pytest.mark.parametrize(
    "name", ["a", "Kitchen", "15 characters !", "me@home", "caf\xe9", "\u53a8\u623f"]
)
def test_encode_name(name):
    """Test a name is the same after it is stored."""
    field = encode_name(name)
    assert len(field) == 32
    assert decode_name(field) == name


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("", "is empty"),
        ("  ", "is empty"),
        ("16 characters !!", "has 16 bytes, the maximum is 15"),
        # 8 characters of 2 bytes
        ("\xe9" * 8, "has 16 bytes, the maximum is 15"),
        ("\U0001f525", "unsupported characters"),
        ("a$b", "cannot have a"),
        ("@home", "start with @"),
    ],
)
def test_encode_invalid_name(name, error):
    """Test a name that a hub cannot store is refused."""
    with pytest.raises(ValueError, match=error):
        encode_name(name)
