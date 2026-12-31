"""The K1 hub behind the shared interface."""

from __future__ import annotations

from elro.device import ALARM_FIRE, ALARM_SMOKE, ATTR_DEVICE_TYPE
from elro.hub import DeviceData, ElroHub, UnsupportedError, complete_code
from elro.k1.api import K1
from elro.k1.command import (
    GET_ALL_EQUIPMENT_STATUS,
    GET_DEVICE_NAMES,
    SET_DEVICE_NAME,
    SILENCE_ALARM,
    SOCKET_OFF,
    SOCKET_ON,
    TEST_ALARM,
    TEST_ALARM_ALT,
    CommandAttributes,
)
from elro.utils import update_state_data


class K1Hub(ElroHub):
    """Elro Connects K1 (SF40GA) hub."""

    def __init__(
        self, host: str, hub_id: str, port: int = 1025, api_key: str | None = None
    ) -> None:
        """Initialize the hub."""
        self.api = K1(host, hub_id, port, api_key)
        self._devices: dict[int, DeviceData] = {}

    async def connect(self) -> None:
        """Connect to the hub."""
        await self.api.async_connect()

    async def disconnect(self) -> None:
        """Disconnect from the hub."""
        await self.api.async_disconnect()

    async def get_devices(self) -> dict[int, DeviceData]:
        """Return the devices by device id."""
        devices = await self.api.async_process_command(GET_ALL_EQUIPMENT_STATUS) or {}
        names = await self.api.async_process_command(GET_DEVICE_NAMES)
        # Devices without a status, like unsupported types, are not reported
        update_state_data(
            devices,
            {key: value for key, value in (names or {}).items() if key in devices},
        )
        self._devices = devices
        return devices

    async def test_alarm(self, device_id: int) -> None:
        """Start a test of the alarm of a device."""
        device_type = self._devices.get(device_id, {}).get(ATTR_DEVICE_TYPE)
        if device_type is None:
            raise UnsupportedError(f"Unknown device {device_id}")
        command = (
            TEST_ALARM if device_type in (ALARM_FIRE, ALARM_SMOKE) else TEST_ALARM_ALT
        )
        await self.api.async_process_command(command, device_ID=device_id)

    async def silence_alarm(self, device_id: int) -> None:
        """Silence the alarm of a device."""
        await self.api.async_process_command(SILENCE_ALARM, device_ID=device_id)

    async def set_socket(self, device_id: int, on: bool) -> None:
        """Switch a socket on or off."""
        await self.api.async_process_command(
            SOCKET_ON if on else SOCKET_OFF, device_ID=device_id
        )

    async def set_name(self, device_id: int, name: str) -> None:
        """Set the name of a device."""
        await self.api.async_process_command(
            SET_DEVICE_NAME, device_ID=device_id, device_name=name
        )

    async def send_code(self, device_id: int, code: str) -> None:
        """Send a hex code of at most 8 digits to a device."""
        # Each code uses the same command
        command = CommandAttributes(**TEST_ALARM)
        command["additional_attributes"] = {
            "device_ID": 0,
            "device_status": complete_code(code),
        }
        await self.api.async_process_command(command, device_ID=device_id)
