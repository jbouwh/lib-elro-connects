"""Socket demo test code, sends a code to a device of a K1 or K2."""

import asyncio
from datetime import datetime
import sys

from elro.api import K1
from elro.command import (
    GET_ALL_EQUIPMENT_STATUS,
    GET_DEVICE_NAMES,
    Command,
    CommandAttributes,
)
from elro.k2.hub import K2Hub
from elro.utils import get_device_states, update_state_data


class SocketDemo(K1):
    """Class to test Elro connects sockets."""

    async def async_show_status(self) -> None:
        """Demonstrate the API code."""
        # You can call await self.async_connect() but if there is no actice session
        # await self.async_connect() will be called for you

        await self.async_connect()
        try:
            data = await self.async_process_command(GET_ALL_EQUIPMENT_STATUS)
            names = await self.async_process_command(GET_DEVICE_NAMES)
            update_state_data(data, names)
            device_states = get_device_states(
                [device_data["device_status_data"] for _, device_data in data.items()]
            )
            print(f"=={datetime.now()}")
            for key, item in data.items():
                print(
                    f"{key} ({item.get('name')}): status={item['device_state']} data={item['device_status_data']}"
                )
                print(f"> {device_states[key]}")
        except Exception as err:  # noqa: BLE001, keep the demo running  # pylint: disable=broad-except
            print(f"Exception caught {err.args}")
        await self.async_disconnect()

    async def async_test_socket(self, device_id: int, command_code_hex: str) -> None:
        """Test socket command."""
        # TEST_ALARM for fire alarms
        command = CommandAttributes(
            cmd_id=Command.EQUIPMENT_CONTROL,
            attribute_transformer=None,
            additional_attributes={
                "device_ID": 0,
                "device_status": f"{command_code_hex}00000000"[:8],
            },
            receive_types=[Command.ANSWER_YES_OR_NO],
            content_field="answer_yes_or_no",
            content_sync_finished=2,
            content_transformer=None,
        )
        await self.async_connect()
        print(f"Send command {command_code_hex} to device with ID: {device_id}")
        await self.async_process_command(command, device_ID=device_id)
        await self.async_disconnect()
        await asyncio.sleep(4)
        await self.async_show_status()


class K2Demo(K2Hub):
    """Class to send codes to the devices of a K2."""

    async def async_show_status(self) -> None:
        """Show the state of the devices."""
        try:
            await self.connect()
            devices = await self.get_devices()
            print(f"=={datetime.now()}")
            for key, item in devices.items():
                print(
                    f"{key} ({item.get('name')}): status={item['device_state']} data={self.gateway.devices[key].raw_status}"
                )
                print(f"> {item}")
            for key, device in self.unsupported_devices.items():
                print(f"{key} ({device.nickname}): data={device.raw_status}")
                print(f"> type {device.raw_type} is not supported")
        except Exception as err:  # noqa: BLE001, keep the demo running  # pylint: disable=broad-except
            print(f"Exception caught {err.args}")
        await self.disconnect()

    async def async_test_socket(self, device_id: int, command_code_hex: str) -> None:
        """Send a command to a device."""
        await self.connect()
        print(f"Send command {command_code_hex} to device with ID: {device_id}")
        await self.send_code(device_id, command_code_hex[:8])
        # Keeps the connection, the K2 does not confirm the command
        await asyncio.sleep(4)
        await self.async_show_status()


if __name__ == "__main__":
    # argv: 1=IP_ADDRESS, 2=CONNECTOR_ID (ST_xxxxxxxxxx), 3=device_id, 4=command_hex (0100=off, 0101=on)
    # With k2 in front of these for a K2
    DEMO_CLASS = SocketDemo
    if sys.argv[1:2] == ["k2"]:
        DEMO_CLASS = K2Demo
        del sys.argv[1]
    if len(sys.argv) == 1:
        print(
            f"Elro Connects socket test util.\n"
            f"Query only:\n{sys.argv[0]} ip-adress connector-id\n\n"
            f"Execute a command (0100=off, 0101=on):\n{sys.argv[0]} "
            "ip-adress connector-id device_id command_hex\n\n"
            f"For a K2:\n{sys.argv[0]} k2 ip-adress connector-id\n"
            f"{sys.argv[0]} k2 ip-adress connector-id device_id command_hex"
        )
        sys.exit(0)
    ARG_DEVICE_ID = int(sys.argv[3]) if len(sys.argv) > 3 else None
    ARG_COMMAND_HEX = sys.argv[4] if len(sys.argv) > 4 else None
    demo = DEMO_CLASS(sys.argv[1], sys.argv[2])
    if ARG_COMMAND_HEX is not None:
        asyncio.run(demo.async_test_socket(ARG_DEVICE_ID, ARG_COMMAND_HEX))
    else:
        asyncio.run(demo.async_show_status())
