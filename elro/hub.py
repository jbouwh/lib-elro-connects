"""Interface shared by all Elro Connects hubs.

Both hubs report a device as a dict with the attributes of elro.device:
device_type, signal, battery, device_state, device_value and name.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
import re
from typing import Any

from elro.utils import encode_name

DeviceData = dict[str, Any]
DeviceListener = Callable[[int, DeviceData], None]


class HubError(Exception):
    """Base error of a hub."""


class HubConnectionError(HubError):
    """The hub cannot be reached."""


class UnsupportedError(HubError):
    """The hub or device does not support the request."""


class InvalidNameError(HubError, ValueError):
    """The hub cannot store the name."""


def complete_code(code: str) -> str:
    """Return a code for a device with all 8 digits."""
    if not re.fullmatch("[0-9A-Fa-f]{1,8}", code):
        raise ValueError("A code has 1 to 8 hex digits")
    return code.ljust(8, "0")


def check_name(name: str) -> None:
    """Raise an InvalidNameError if a hub cannot store the name of a device."""
    try:
        encode_name(name)
    except ValueError as err:
        raise InvalidNameError(str(err)) from err


class ElroHub(ABC):
    """An Elro Connects hub."""

    #: True if the hub reports changes without being polled
    supports_push = False

    @abstractmethod
    async def connect(self) -> None:
        """Connect to the hub."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Disconnect from the hub."""

    @abstractmethod
    async def get_devices(self) -> dict[int, DeviceData]:
        """Return the devices of the hub by device ID."""

    @abstractmethod
    async def test_alarm(self, device_id: int) -> None:
        """Test the alarm of a device."""

    @abstractmethod
    async def silence_alarm(self, device_id: int) -> None:
        """Silence the alarm of a device."""

    async def set_socket(self, device_id: int, on: bool) -> None:
        """Switch a socket."""
        raise UnsupportedError("Sockets are not supported by this hub")

    async def set_name(self, device_id: int, name: str) -> None:
        """Change the name of a device.

        Raises InvalidNameError if the hub cannot store the name.
        """
        raise UnsupportedError("Renaming is not supported by this hub")

    async def send_code(self, device_id: int, code: str) -> None:
        """Send a hex code of at most 8 digits to a device, zeros are added to it.

        The code is not checked, and can sound an alarm. The device does not have to
        be known.
        """
        raise UnsupportedError("Sending codes is not supported by this hub")

    def add_listener(self, listener: DeviceListener) -> Callable[[], None]:
        """Listen for pushed changes, returns a function to stop listening."""
        raise UnsupportedError("This hub does not push changes")
