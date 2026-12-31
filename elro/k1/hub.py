"""The K1 hub behind the shared interface."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from elro.device import (
    ALARM_FIRE,
    ALARM_SMOKE,
    ATTR_DEVICE_STATE,
    ATTR_DEVICE_TYPE,
    ATTR_DEVICE_VALUE,
    STATES_ON,
)
from elro.hub import (
    DeviceData,
    DeviceListener,
    ElroHub,
    UnsupportedError,
    complete_code,
)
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
from elro.utils import get_device_states, update_state_data

_LOGGER = logging.getLogger(__name__)

_VALUES = {ATTR_DEVICE_VALUE, "device_value_data"}


def _is_news(known: DeviceData | None, state: DeviceData) -> bool:
    """Return if a status is an alarm of a new device, or differs from the last."""
    if known is None:
        return state[ATTR_DEVICE_STATE] in STATES_ON
    # The frame itself differs for the same status, a socket only in its value
    return any(
        known.get(key) != value
        for key, value in state.items()
        if key != "device_status_data"
    )


class K1Hub(ElroHub):
    """Elro Connects K1 (SF40GA) hub."""

    supports_push = True

    def __init__(
        self, host: str, hub_id: str, port: int = 1025, api_key: str | None = None
    ) -> None:
        """Initialize the hub."""
        self.api = K1(host, hub_id, port, api_key)
        self.api.status_callback = self._handle_status
        self._devices: dict[int, DeviceData] = {}
        self._names: dict[int, DeviceData] = {}
        self._listeners: list[DeviceListener] = []
        # The last status of each device, numbered in the order they came in
        self._reports = 0
        self._last_reports: dict[int, tuple[int, DeviceData]] = {}

    async def connect(self) -> None:
        """Connect to the hub."""
        await self.api.async_connect()

    async def disconnect(self) -> None:
        """Disconnect from the hub."""
        await self.api.async_disconnect()

    async def get_devices(self) -> dict[int, DeviceData]:
        """Return the devices by device id."""
        started = self._reports
        devices = await self.api.async_process_command(GET_ALL_EQUIPMENT_STATUS) or {}
        names = await self.api.async_process_command(GET_DEVICE_NAMES) or {}
        # An alarm can come in after the answer about the device
        devices.update(
            {
                device_id: dict(state)
                for device_id, (number, state) in self._last_reports.items()
                if number > started
            }
        )
        # Devices without a status, like unsupported types, are not reported
        update_state_data(
            devices,
            {key: value for key, value in names.items() if key in devices},
        )
        self._names = names
        self._devices = devices
        return devices

    def add_listener(self, listener: DeviceListener) -> Callable[[], None]:
        """Call the listener on updates, return a remove function."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _handle_status(self, record: dict[str, Any], requested: bool) -> None:
        """Keep a status that the hub sent, and report it if it is news."""
        try:
            states = get_device_states([record])
        except (KeyError, TypeError, ValueError) as err:
            # A request for the status raises the error
            _LOGGER.debug("Ignoring invalid status %s: %r", record, err)
            return
        for device_id, state in states.items():
            _, known = self._last_reports.get(device_id, (0, None))
            if known is not None and known[ATTR_DEVICE_TYPE] == state[ATTR_DEVICE_TYPE]:
                # An alarm can come without the value
                for key in _VALUES & known.keys():
                    state.setdefault(key, known[key])
            self._reports += 1
            self._last_reports[device_id] = (self._reports, state)
            # get_devices returns the answers to its request. Report an alarm or
            # a change right away, the next status can come before it returns
            if requested and not _is_news(known, state):
                continue
            for listener in tuple(self._listeners):
                try:
                    listener(device_id, state | self._names.get(device_id, {}))
                except Exception:
                    # Other listeners, and the hub, still need this status
                    _LOGGER.exception("Error in a listener for device %s", device_id)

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
