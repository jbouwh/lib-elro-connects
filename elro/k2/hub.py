"""The K2 hub behind the shared interface."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from elro.device import (
    ATTR_BATTERY_LEVEL,
    ATTR_CO2,
    ATTR_DEVICE_STATE,
    ATTR_HUMIDITY,
    ATTR_NAME,
    ATTR_TEMPERATURE,
    SOCKET,
    STATE_OFFLINE,
    STATE_UNKNOWN,
    device_type_name,
)
from elro.hub import (
    DeviceData,
    DeviceListener,
    ElroHub,
    HubConnectionError,
    InvalidNameError,
    UnsupportedError,
    complete_code,
)
from elro.k2.gateway import K2Gateway
from elro.k2.models import SubDevice, UpdateSource
from elro.utils import decode_device_status, encode_name

# Type codes of K2 devices that the K1 does not know
K2_TYPES = {
    "00F": "SMOKE_ALARM",
    "01A": "SMOKE_ALARM",
    "025": "SMOKE_ALARM",
    "006": "GAS_ALARM",
    "010": "GAS_ALARM",
    "015": "GAS_ALARM",
    "017": "GAS_ALARM",
    "019": "CO_ALARM",
    "030": "CO_ALARM",
    "014": "CO_ALARM",  # CO and gas
    "018": "TEMPERATURE_SENSOR",  # CO2, temperature and humidity
    # The same codes mean something else on the K1
    "109": "PIR_CHECK",
    "214": SOCKET,
    # The app also has the socket types 18 and 19. These are left out, as a hub
    # reports 018 and 019 for detectors.
    "218": SOCKET,
}

# The codes that switch a socket on a K1. That a K2 uses the same ones is an
# assumption, see "Switching a socket" in protocol_reference.md. If it needs other
# codes, only change them here.
SOCKET_ON_CODE = "01010000"
SOCKET_OFF_CODE = "01000000"


def _shared_type(device: SubDevice) -> str | None:
    """Return the shared type of a K2 sub device, None if it is unknown."""
    return K2_TYPES.get(device.device_type) or device_type_name(device.device_type)


def device_data(device: SubDevice) -> DeviceData | None:
    """Return a K2 sub device in the shared format, None if the type is unknown."""
    device_type = _shared_type(device)
    if device_type is None:
        return None
    measures = device.temperature_c is not None or device.humidity_pct is not None
    try:
        # The status of the CO2 detector (018) holds no readings, unlike that of
        # other temperature sensors
        data = decode_device_status(
            device_type if device.device_type != "018" else "",
            device.raw_status,
        )
    except ValueError:
        # The hub reports "NULL" for a device that is offline
        offline = device.raw_status == "NULL"
        data = {ATTR_DEVICE_STATE: STATE_OFFLINE if offline else STATE_UNKNOWN}
    else:
        # The high bit of the battery byte is not part of the level
        data[ATTR_BATTERY_LEVEL] &= 0x7F
    data["device_type"] = device_type
    if measures:
        data[ATTR_TEMPERATURE] = device.temperature_c
        data[ATTR_HUMIDITY] = device.humidity_pct
    if device.co2_ppm is not None:
        data[ATTR_CO2] = device.co2_ppm
    if device.nickname:
        data[ATTR_NAME] = device.nickname
    return data


class K2Hub(ElroHub):
    """Elro Connects K2 (SF50GA) hub, experimental."""

    supports_push = True

    def __init__(self, host: str, hub_id: str) -> None:
        """Initialize the hub."""
        self.gateway = K2Gateway(host, hub_id)
        # Devices of the last update with a type that get_devices leaves out
        self.unsupported_devices: dict[int, SubDevice] = {}
        # From a successful connect until disconnect
        self._in_use = False
        self._connected = False
        # A disconnect does not wait for a connect that is busy, but makes it fail
        self._disconnects = 0
        self._connect_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Connect to the hub."""
        disconnects = self._disconnects
        async with self._connect_lock:
            await self._connect(disconnects)
            self._in_use = True

    async def _connect(self, disconnects: int) -> None:
        self._connected = False
        try:
            await self.gateway.connect()
        except OSError as err:
            raise HubConnectionError(f"Cannot open UDP port 1025: {err}") from err
        if disconnects != self._disconnects:
            await self.gateway.disconnect()
            raise HubConnectionError("Disconnected while connecting to the hub")
        if not self.gateway.activated:
            await self.gateway.disconnect()
            raise HubConnectionError(f"Hub {self.gateway.device_name} does not respond")
        self._connected = True

    async def disconnect(self) -> None:
        """Disconnect from the hub."""
        self._in_use = False
        self._disconnects += 1
        await self.gateway.disconnect()

    async def _restore_connection(self) -> None:
        """Connect again if the socket was lost, that drops messages silently."""
        async with self._connect_lock:
            if not self._in_use:
                raise HubConnectionError("Not connected to the hub")
            if self._connected and not self.gateway.connection_lost:
                return
            await self._connect(self._disconnects)

    async def get_devices(self) -> dict[int, DeviceData]:
        """Return the devices by device id."""
        await self._restore_connection()
        # The activation also keeps the session alive
        if not await self.gateway.activate():
            raise HubConnectionError(f"Hub {self.gateway.device_name} does not respond")
        devices: dict[int, DeviceData] = {}
        unsupported: dict[int, SubDevice] = {}
        for device_id, device in (await self.gateway.sync_devices()).items():
            if (data := device_data(device)) is None:
                unsupported[device_id] = device
            else:
                devices[device_id] = data
        self.unsupported_devices = unsupported
        return devices

    async def test_alarm(self, device_id: int) -> None:
        """Start a test of the alarm of a device."""
        await self._action(device_id, "test_action")

    async def silence_alarm(self, device_id: int) -> None:
        """Silence the alarm of a device."""
        await self._action(device_id, "mute_action")

    async def set_socket(self, device_id: int, on: bool) -> None:
        """Switch a socket on or off.

        This only sends the command, use get_devices to read the state back.
        """
        await self._confirm_session()
        # Looked up last, the device can be replaced while waiting for the hub
        device = self.gateway.devices.get(device_id)
        if device is None or _shared_type(device) != SOCKET:
            raise UnsupportedError(f"Device {device_id} is not a socket")
        self.gateway.send_device_action(
            device_id, SOCKET_ON_CODE if on else SOCKET_OFF_CODE
        )

    async def send_code(self, device_id: int, code: str) -> None:
        """Send a hex code of at most 8 digits to a device."""
        code = complete_code(code)
        if not 0 <= device_id <= 0xFFFF:
            raise ValueError("A device ID has at most two bytes")
        await self._confirm_session()
        self.gateway.send_device_action(device_id, code)

    async def set_name(self, device_id: int, name: str) -> None:
        """Change the name of a device.

        This only sends the name, use get_names to read it back. Each error is a
        HubError, also the InvalidNameError for a name that the hub cannot store.
        """
        # Before anything is sent, also to connect again
        try:
            encode_name(name)
        except ValueError as err:
            raise InvalidNameError(str(err)) from err
        await self._confirm_session()
        if device_id not in self.gateway.devices:
            raise UnsupportedError(f"Unknown device {device_id}")
        self.gateway.send_device_name(device_id, name)

    async def get_names(self) -> dict[int, str]:
        """Return the names that the hub sends now by device id.

        A name can be missing: the hub does not send one for a device that was never
        named, and it can leave out others.
        """
        await self._confirm_session()
        names = await self.gateway.refresh_names()
        # A request is dropped without an error if the connection was closed
        # meanwhile, which would look like a hub without names
        self._check_open()
        return names

    def add_listener(self, listener: DeviceListener) -> Callable[[], None]:
        """Call the listener on updates, return a remove function."""

        def _update(device_id: int, device: SubDevice, source: UpdateSource) -> None:
            # Poll records are returned by get_devices, only report pushes
            if source is UpdateSource.POLL:
                return
            if (data := device_data(device)) is not None:
                listener(device_id, data)

        self.gateway.add_update_callback(_update)
        return lambda: self.gateway.remove_update_callback(_update)

    async def _confirm_session(self) -> None:
        """Raise an error if the hub would ignore a command.

        Send the command right after this, without another await.
        """
        await self._restore_connection()
        if not self.gateway.activated and not await self.gateway.activate():
            raise HubConnectionError(f"Hub {self.gateway.device_name} does not respond")
        self._check_open()

    def _check_open(self) -> None:
        """Raise an error if the connection was closed."""
        if not self._in_use or self.gateway.connection_lost:
            raise HubConnectionError("The connection was closed")

    async def _action(self, device_id: int, attribute: str) -> None:
        await self._confirm_session()
        # Looked up last, the device can be replaced while waiting for the hub
        device = self.gateway.devices.get(device_id)
        action = getattr(device.profile, attribute) if device else None
        if action is None:
            raise UnsupportedError(f"Device {device_id} does not support this")
        self.gateway.send_device_action(device_id, action)
