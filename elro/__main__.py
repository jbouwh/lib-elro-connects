"""Command line tool to test a K1 or K2 hub.

    python -m elro k1 devices --host 192.168.1.10 --id ST_xxxxxxxxxxxx
    python -m elro k2 watch --raw

Every line has a timestamp. The connector ID, API key and Wi-Fi name are hidden,
so the output can be shared. Use --show-secrets to show them.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
from collections.abc import Awaitable, Callable, Iterator
import contextlib
from datetime import datetime
import getpass
import json
import logging
import math
import os
import platform
import re
import sys
import traceback
from typing import Any

from elro import __version__
from elro.device import (
    ATTR_DEVICE_STATE,
    ATTR_DEVICE_TYPE,
    ATTR_DEVICE_VALUE,
    SOCKET,
    STATES_OFFLINE,
)
from elro.hub import DeviceData, ElroHub, HubError, UnsupportedError, complete_code
from elro.k1 import api as k1_api
from elro.k1.hub import K1Hub
from elro.k2.gateway import PAIRING_TIMEOUT_SECONDS, discover_gateway, discover_gateways
from elro.k2.hub import K2Hub
from elro.utils import encode_name

ENV_API_KEY = "ELRO_API_KEY"
ENV_USERNAME = "ELRO_USERNAME"
ENV_PASSWORD = "ELRO_PASSWORD"  # noqa: S105, the name of a variable

HIDDEN = "***"
SILENCE_ATTEMPTS = 3
# How many times to read a name back from a K2
NAME_ATTEMPTS = 3
# How many times to read the state of a socket back
SOCKET_ATTEMPTS = 3

# Not only ST_, a K1 also sends ST_answer_OK
_CONNECTOR_ID = re.compile(r"ST_[0-9A-Fa-f]{6,}")
# A text up to its closing quote, or to the end if a frame is not complete. A quote
# after a backslash is a part of the text. This does not backtrack, as an alarm can
# be sounding.
_QUOTED = r"""(["'])((?:\\+[^\\]|(?!\2)[^\\])*+)\\*(\2|$)"""
# The connector ID in a frame of a K2, which can have another form
_K2_CONNECTOR_ID = re.compile(r"""(["']devID["']\s*:\s*)""" + _QUOTED)
# The reply of a K1 on a connect, which can have \n in front as text, and the key
# in each command
_K1_KEYS = re.compile(r"(KEY|BIND):[^\s\\]+")
_K1_COMMAND_KEY = re.compile(r"""(["']ctrlKey["']\s*:\s*["'])[^"']*""")
# The gateway info of a K2, command 13, holds the Wi-Fi name. Without a complete
# number it can be that command.
_K2_OTHER_COMMAND = re.compile(r"""["']CMD_CODE["']\s*:\s*(?!13\b)\d+\s*[,}]""")
_K2_WIFI_NAME = re.compile(r"""(["'](?:data|rev)_str1["']\s*:\s*)""" + _QUOTED)

# Not shown for a device, or shown separately
_HIDDEN_ATTRIBUTES = (
    "device_status_data",
    "device_type",
    "device_value_data",
    "name",
)


class ToolError(Exception):
    """A problem to report without a traceback."""


class Output:
    """Print lines with a timestamp and without secrets."""

    def __init__(self, show_secrets: bool = False) -> None:
        """Initialize the output."""
        self.show_secrets = show_secrets
        self.closed = False
        self._secrets: set[str] = set()

    def hide(self, *secrets: str | None) -> None:
        """Hide these values from now on."""
        self._secrets.update(secret for secret in secrets if secret)

    def hide_connector_id(self, hub_id: str) -> None:
        """Hide a connector ID, without the prefix it is the MAC address of a K1."""
        self.hide(hub_id.removeprefix("ST_"))

    def mask(self, text: str) -> str:
        """Return the text without secrets."""
        if self.show_secrets:
            return text
        text = _K2_CONNECTOR_ID.sub(self._mask_connector_id, text)
        # The longest first, a secret can be a part of another one
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, HIDDEN)
        text = _CONNECTOR_ID.sub(f"ST_{HIDDEN}", text)
        text = _K1_KEYS.sub(rf"\1:{HIDDEN}", text)
        text = _K1_COMMAND_KEY.sub(rf"\1{HIDDEN}", text)
        # Look for the command outside the name, which can have any text
        masked = _K2_WIFI_NAME.sub(rf"\1\2{HIDDEN}\2", text)
        return text if _K2_OTHER_COMMAND.search(masked) else masked

    def _mask_connector_id(self, match: re.Match[str]) -> str:
        if match[3] == "NULL":
            # A search for any hub
            return match[0]
        if match[4]:
            # Hide it here, and in the lines that follow
            self.hide_connector_id(match[3])
            for decode in (json.loads, ast.literal_eval):
                # Other lines can have the text without escapes
                with contextlib.suppress(ValueError, SyntaxError):
                    self.hide_connector_id(decode(f"{match[2]}{match[3]}{match[2]}"))
                    break
            return match[0]
        return f"{match[1]}{match[2]}{HIDDEN}"

    def __call__(self, text: str) -> None:
        """Print the text, does not raise as an alarm can be sounding."""
        now = datetime.now().isoformat(sep=" ", timespec="milliseconds")
        for line in self.mask(text).splitlines():
            self._print(f"{now} {line}")

    def _print(self, line: str) -> None:
        if self.closed:
            return
        try:
            # Flush, as the output can be redirected to a file
            print(line, flush=True)
        except UnicodeEncodeError:
            self._print(line.encode("ascii", "backslashreplace").decode())
        except (OSError, ValueError):
            # E.g. the output was sent to a program that stopped
            self.closed = True
            with (
                contextlib.suppress(OSError, ValueError),
                open(os.devnull, "w", encoding="utf-8") as devnull,
            ):
                # Python flushes the output again when it stops
                os.dup2(devnull.fileno(), sys.stdout.fileno())

    def check(self) -> None:
        """Raise an error if nobody can see the output anymore."""
        if self.closed:
            raise ToolError("The output is closed")


class OutputHandler(logging.Handler):
    """Send the log of the library to the output."""

    def __init__(self, out: Output) -> None:
        """Initialize the handler."""
        super().__init__()
        self._out = out
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        """Print a log record."""
        try:
            self._out(self.format(record))
        except Exception:  # noqa: BLE001, as each logging handler does
            self.handleError(record)


def k1_frame_logger(out: Output) -> type[k1_api.K1UDPHandler]:
    """Return a protocol for the K1 that prints each frame."""

    def show(direction: str, data: bytes) -> None:
        # A frame ends with a line break, and a connect reply has several
        text = data.decode("utf-8", errors="backslashreplace").strip()
        out(f"{direction} {text}".replace("\r", "").replace("\n", "\\n"))

    class FrameLogger(k1_api.K1UDPHandler):
        """Print the frames that are sent and received."""

        def connection_made(self, transport: Any) -> None:
            """Print each frame that is sent with the transport."""
            sendto = transport.sendto

            def show_and_send(data: bytes, *args: Any) -> None:
                show("sent", data)
                sendto(data, *args)

            transport.sendto = show_and_send
            super().connection_made(transport)

        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            """Print a frame that is received."""
            show("received", data)
            super().datagram_received(data, addr)

    return FrameLogger


def describe(device_id: int, data: DeviceData) -> str:
    """Return the state of a device as text."""
    values = " ".join(
        f"{key}={value}" for key, value in data.items() if key not in _HIDDEN_ATTRIBUTES
    )
    return f"{device_id} ({data.get('name', '-')}): {data.get('device_type')} {values}"


def is_cancelled() -> bool:
    """Return if Ctrl+C was pressed, the K1 reports that as a connection error."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class HubTester:
    """The actions for a connected hub."""

    def __init__(self, hub: ElroHub, args: argparse.Namespace, out: Output) -> None:
        """Initialize the tester."""
        self.hub = hub
        self.args = args
        self.out = out
        self.devices: dict[int, DeviceData] = {}
        self._shown: dict[int, str] = {}

    async def run(self) -> int:
        """Connect, run the command and disconnect, returns the exit code."""
        self.out("Connecting")
        stop_listening = None
        try:
            await self.hub.connect()
            if isinstance(self.hub, K1Hub):
                self.out.hide(self.hub.api.api_key, self.hub.api.bind_key)
            self.out("Connected")
            if self.hub.supports_push:
                stop_listening = self.hub.add_listener(self._handle_push)
            return await COMMANDS[self.args.command](self) or 0
        except HubError as err:
            if is_cancelled():
                raise asyncio.CancelledError from err
            raise
        finally:
            if stop_listening:
                stop_listening()
            await self.hub.disconnect()

    def _handle_push(self, device_id: int, data: DeviceData) -> None:
        """Print a change that the hub reports."""
        self._shown[device_id] = describe(device_id, data)
        self.out(f"push: {self._shown[device_id]}")

    def _describe_all(self) -> dict[int, str]:
        """Return the state of all devices, also of the ones without support."""
        result = {
            device_id: describe(device_id, data)
            for device_id, data in self.devices.items()
        }
        if isinstance(self.hub, K2Hub):
            for device_id, device in self.hub.unsupported_devices.items():
                result[device_id] = (
                    f"{device_id} ({device.nickname or '-'}): type"
                    f" {device.raw_type} is not supported, status={device.raw_status}"
                )
        return dict(sorted(result.items()))

    async def show_devices(self) -> None:
        """Get the devices and print them."""
        self.devices = await self.hub.get_devices()
        self._shown = self._describe_all()
        for text in self._shown.values():
            self.out(text)
        self.out(f"{len(self._shown)} device(s)")

    async def _poll(self) -> None:
        """Get the devices and print what changed."""
        try:
            self.devices = await self.hub.get_devices()
        except HubError as err:
            if is_cancelled():
                raise
            self.out(f"poll failed: {err}")
            return
        states = self._describe_all()
        changed = [
            text
            for device_id, text in states.items()
            if self._shown.get(device_id) != text
        ]
        missing = self._shown.keys() - states.keys()
        self._shown = states
        for text in changed:
            self.out(f"poll: {text}")
        for device_id in sorted(missing):
            self.out(f"poll: {device_id} is not reported")
        if not changed and not missing:
            self.out("poll: no changes")

    async def follow(self, count: int = 0) -> None:
        """Keep polling, also to keep the session with a K2 alive."""
        polls = 0
        while not count or polls < count:
            self.out.check()
            await asyncio.sleep(self.args.interval)
            await self._poll()
            polls += 1

    def _device(self) -> DeviceData:
        """Return the device of the command."""
        if (device := self.devices.get(self.args.device_id)) is None:
            raise ToolError(f"There is no supported device {self.args.device_id}")
        return device

    def _check_device(self) -> None:
        """Check that the hub has the device, the hub checks if it has an alarm.

        A K2 can sound and silence devices without a shared type, like a siren.
        """
        if self.args.device_id not in self._shown:
            raise ToolError(f"There is no device {self.args.device_id}")

    async def command_devices(self) -> None:
        """Show the devices once."""
        await self.show_devices()

    async def command_watch(self) -> None:
        """Show the devices and follow their state."""
        await self.show_devices()
        self.out("Following the state, press Ctrl+C to stop")
        await self.follow(count=self.args.count)

    async def command_test(self) -> int:
        """Sound the alarm of a device for a while."""
        await self.show_devices()
        self._check_device()
        self.out(f"Testing the alarm of device {self.args.device_id}")
        self.out.check()
        try:
            await self._sound()
        except UnsupportedError:
            # The alarm was not started
            raise
        except BaseException:
            await self._silence()
            raise
        silenced = await self._silence()
        await self.follow(count=1)
        return 0 if silenced else 1

    async def _sound(self) -> None:
        """Start the alarm and follow the state until it has to be silenced."""
        try:
            # Also stops a command or poll that is still waiting for the hub
            async with asyncio.timeout(self.args.duration) as limit:
                await self.hub.test_alarm(self.args.device_id)
                await self.follow()
        except (TimeoutError, HubError):
            # The K1 reports that it was stopped as a connection error
            if not limit.expired() or is_cancelled():
                raise

    async def _silence(self) -> bool:
        """Silence the alarm, returns if the command was sent.

        This does not stop on an error or Ctrl+C, that can leave the alarm sounding.
        """
        device_id = self.args.device_id
        self.out(f"Silencing the alarm of device {device_id}")
        silenced = False
        for _ in range(SILENCE_ATTEMPTS):
            try:
                await self.hub.silence_alarm(device_id)
            except (Exception, asyncio.CancelledError) as err:  # noqa: BLE001
                reason = str(err) or type(err).__name__
                self.out(f"WARNING: could not silence the alarm: {reason}")
                if isinstance(err, UnsupportedError):
                    break
            else:
                silenced = True
                break
        if is_cancelled():
            raise asyncio.CancelledError
        return silenced

    async def command_silence(self) -> int:
        """Silence the alarm of a device."""
        if isinstance(self.hub, K2Hub):
            # The command depends on the type of the device
            await self.show_devices()
            self._check_device()
        silenced = await self._silence()
        await self.follow(count=1)
        return 0 if silenced else 1

    async def command_socket(self) -> int:
        """Switch a socket, and read its state back."""
        device_id, state = self.args.device_id, self.args.state
        await self.show_devices()
        if self._device()["device_type"] != SOCKET:
            raise ToolError(f"Device {device_id} is not a socket")
        if self._is_socket(state):
            self.out(
                f"Socket {device_id} is already {state}, so this does not show if"
                " switching works"
            )
        self.out(f"Switching socket {device_id} {state}")
        await self.hub.set_socket(device_id, state == "on")
        for _ in range(SOCKET_ATTEMPTS):
            # A poll that fails would leave the state from before the command
            self.devices = {}
            await self.follow(count=1)
            if self._is_socket(state):
                self.out(f"The hub reports that socket {device_id} is {state}")
                return 0
        self.out(f"WARNING: the hub did not report that socket {device_id} is {state}")
        return 1

    def _is_socket(self, value: str) -> bool:
        """Return if the device of the command is an online socket with this value.

        Another type of device can have taken its ID, with a value like that of a
        socket.
        """
        device = self.devices.get(self.args.device_id, {})
        return (
            device.get(ATTR_DEVICE_TYPE) == SOCKET
            and device.get(ATTR_DEVICE_VALUE) == value
            and device.get(ATTR_DEVICE_STATE) not in STATES_OFFLINE
        )

    async def command_send(self) -> None:
        """Send a code to a device, also to one that the library does not know."""
        self.out(f"Sending code {self.args.code} to device {self.args.device_id}")
        await self.hub.send_code(self.args.device_id, self.args.code)
        await self.follow(count=1)

    async def command_rename(self) -> int:
        """Change the name of a device."""
        await self.show_devices()
        if isinstance(self.hub, K2Hub):
            # Also a device without a shared type has a name
            self._check_device()
            return await self._rename_k2(self.hub)
        self._device()
        self.out(f"Renaming device {self.args.device_id} to {self.args.name}")
        await self.hub.set_name(self.args.device_id, self.args.name)
        await self.follow(count=1)
        return 0

    async def _rename_k2(self, hub: K2Hub) -> int:
        """Change the name of a device of a K2, and read it back."""
        device_id, name = self.args.device_id, self.args.name
        if hub.gateway.devices[device_id].nickname == name:
            # Reading it back would not show if the hub accepted it
            self.out(f"Device {device_id} already has the name {name}, nothing is sent")
            return 0
        self.out(f"Renaming device {device_id} to {name}")
        await hub.set_name(device_id, name)
        reported = None
        for _ in range(NAME_ATTEMPTS):
            await asyncio.sleep(self.args.interval)
            self.out("Reading the names")
            try:
                names = await hub.get_names()
            except HubError as err:
                if is_cancelled():
                    raise
                self.out(f"reading failed: {err}")
                continue
            reported = names.get(device_id, reported)
            if reported == name:
                self.out(f"Device {device_id} was renamed, the hub reports {name}")
                return 0
        if reported is None:
            self.out(
                f"WARNING: the hub did not report a name for device {device_id}. This"
                " does not mean that renaming failed, as a K2 can leave names out."
                " Check the name later with the devices command"
            )
        else:
            self.out(
                f"WARNING: device {device_id} was not renamed so far, the hub reports"
                f" {reported}"
            )
        return 1

    async def command_info(self) -> None:
        """Show what a K2 reports about itself."""
        assert isinstance(self.hub, K2Hub)
        if (info := await self.hub.gateway.get_gateway_info()) is None:
            raise ToolError("The hub did not answer")
        self.out.hide(info.ssid, info.raw_data_str1)
        self.out(
            f"{info.device_name} at {info.ip}: wifi={info.ssid} room={info.room_id}"
            f" sub_device_push={info.sub_device_push}"
            f" plain_json={self.hub.gateway.plaintext}"
        )
        self.out(f"data_str1={info.raw_data_str1} data_str2={info.raw_data_str2}")

    async def command_pair(self) -> int:
        """Add a device to a K2."""
        assert isinstance(self.hub, K2Hub)
        await self.show_devices()
        self.out(
            f"Pairing for {self.args.timeout:.0f} seconds. Start the pairing on the"
            " device now, usually by holding its test button"
        )
        result = await self.hub.gateway.pair_new_device(self.args.timeout)
        if result is None:
            self.out("No device was added")
            return 1
        known = ", its ID was already in use" if result.already_known else ""
        self.out(f"Device {result.device.sub_id} was added{known}")
        await self.show_devices()
        return 0


COMMANDS: dict[str, Callable[[HubTester], Awaitable[int | None]]] = {
    "devices": HubTester.command_devices,
    "watch": HubTester.command_watch,
    "test": HubTester.command_test,
    "silence": HubTester.command_silence,
    "socket": HubTester.command_socket,
    "send": HubTester.command_send,
    "rename": HubTester.command_rename,
    "info": HubTester.command_info,
    "pair": HubTester.command_pair,
}


async def create_k2_hub(args: argparse.Namespace, out: Output) -> K2Hub:
    """Return the K2, search for it if no address is given."""
    if args.host:
        return K2Hub(args.host, args.id)
    out(f"Searching for a K2 with a broadcast to {args.broadcast}")
    if (gateway := await discover_gateway(args.broadcast)) is None:
        raise ToolError("No K2 was found, use --host and --id")
    out.hide_connector_id(gateway.device_name)
    out(f"Found {gateway.device_name} at {gateway.ip}")
    return K2Hub(gateway.ip, gateway.device_name)


async def run_discover(args: argparse.Namespace, out: Output) -> int:
    """Show each K2 on the network."""
    gateways = await discover_gateways(args.broadcast)
    for gateway in gateways:
        out.hide_connector_id(gateway.device_name)
        out(f"Found {gateway.device_name} at {gateway.ip}")
    out(f"{len(gateways)} K2 hub(s)")
    if gateways and not out.show_secrets:
        out("Use --show-secrets to show the connector ID")
    return 0 if gateways else 1


async def run_hub(args: argparse.Namespace, out: Output) -> int:
    """Run a command for a hub."""
    if args.command == "discover":
        return await run_discover(args, out)
    if args.model == "k1":
        hub: ElroHub = K1Hub(args.host, args.id, args.port, args.api_key)
    else:
        hub = await create_k2_hub(args, out)
    return await HubTester(hub, args, out).run()


async def run_cloud(args: argparse.Namespace, out: Output) -> int:
    """Show the K1 connectors of an Elro Connects account."""
    # Only needed here, and slow to import
    import aiohttp

    from elro.auth import ElroConnectsSession

    session = ElroConnectsSession()
    try:
        await session.async_login(args.username, args.password)
        if not (session.session or {}).get("access_token"):
            raise ToolError("The login failed, check the username and password")
        connectors = await session.async_get_connectors()
    except (aiohttp.ClientError, OSError) as err:
        raise ToolError(f"Cannot connect to the cloud: {err}") from err
    for connector in connectors:
        out.hide(connector["ctrl_key"])
        out(
            f"{connector['dev_id']}: api_key={connector['ctrl_key']}"
            f" model={connector['model']} version={connector['sw_version']}"
            f" online={connector['online']}"
        )
    out(f"{len(connectors)} connector(s)")
    if connectors and not out.show_secrets:
        out("Use --show-secrets to show the connector ID and API key")
    return 0


def positive(value: str) -> float:
    """Return a number above zero."""
    number = float(value)
    if not (math.isfinite(number) and number > 0):
        raise argparse.ArgumentTypeError("must be a number above 0")
    return number


def device_id(value: str) -> int:
    """Return the ID of a device, the hubs use two bytes for it."""
    number = int(value)
    if not 0 <= number <= 0xFFFF:
        raise argparse.ArgumentTypeError("must be a number from 0 to 65535")
    return number


def device_code(value: str) -> str:
    """Return a code for a device with all its digits."""
    try:
        return complete_code(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError("must have 1 to 8 hex digits") from err


def device_name(value: str) -> str:
    """Return a name that a hub can store."""
    try:
        encode_name(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError(str(err)) from err
    return value


def k1_device_name(value: str) -> str:
    """Return a name that the library can send to a K1."""
    if any(ord(char) > 0xFF for char in value):
        # The library cannot calculate the checksum of these
        raise argparse.ArgumentTypeError("The name has unsupported characters")
    return device_name(value)


def create_parser() -> argparse.ArgumentParser:
    """Return the parser of the command line."""
    parser = argparse.ArgumentParser(
        prog="python -m elro",
        description="Test an Elro Connects K1 or K2 hub. K2 support is experimental.",
        epilog="Use -h after a command for its options, like: k1 test -h",
    )
    parser.add_argument("--version", action="version", version=__version__)
    models = parser.add_subparsers(dest="model", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--show-secrets",
        action="store_true",
        help="show the connector ID, API key and Wi-Fi name, do not share this output",
    )

    hub = argparse.ArgumentParser(add_help=False, parents=[common])
    hub.add_argument(
        "--raw", action="store_true", help="show the frames that are sent and received"
    )
    polling = argparse.ArgumentParser(add_help=False)
    polling.add_argument(
        "--interval",
        type=positive,
        default=5,
        help="seconds between two updates (default: %(default)s)",
    )
    device = argparse.ArgumentParser(add_help=False)
    device.add_argument(
        "device_id", type=device_id, help="ID of the device, see 'devices'"
    )

    k1_hub = argparse.ArgumentParser(add_help=False, parents=[hub])
    k1_hub.add_argument("--host", required=True, help="IP address of the hub")
    k1_hub.add_argument("--id", required=True, help="connector ID, starts with ST_")
    k1_hub.add_argument("--port", type=int, default=k1_api.UDP_PORT_NO)
    k1_hub.add_argument(
        "--ask-api-key",
        action="store_true",
        help="ask for the API key, if the hub reports a wrong or no key."
        f" {ENV_API_KEY} in the environment does the same",
    )

    k2_network = argparse.ArgumentParser(add_help=False, parents=[hub])
    k2_network.add_argument(
        "--broadcast",
        default="255.255.255.255",
        help="address to search for a hub (default: %(default)s)",
    )
    k2_hub = argparse.ArgumentParser(add_help=False, parents=[k2_network])
    k2_hub.add_argument(
        "--host", help="IP address of the hub, searches for a hub if not set"
    )
    k2_hub.add_argument("--id", help="connector ID, starts with ST_")

    for model, model_help, hub_options in (
        ("k1", "test a K1 (SF40GA)", k1_hub),
        ("k2", "test a K2 (SF50GA) or a compatible hub", k2_hub),
    ):
        commands = models.add_parser(model, help=model_help).add_subparsers(
            dest="command", required=True
        )

        commands.add_parser(
            "devices", parents=[hub_options], help="show the devices once"
        )
        watch = commands.add_parser(
            "watch",
            parents=[hub_options, polling],
            help="show the devices and follow their state",
        )
        watch.add_argument(
            "--count", type=int, default=0, help="stop after this many updates"
        )
        test = commands.add_parser(
            "test",
            parents=[device, hub_options, polling],
            help="SOUND the alarm of a device for a while",
        )
        test.add_argument(
            "--duration",
            type=positive,
            default=10,
            help="seconds before the alarm is silenced (default: %(default)s)",
        )
        commands.add_parser(
            "silence",
            parents=[device, hub_options, polling],
            help="silence the alarm of a device",
        )
        send = commands.add_parser(
            "send",
            parents=[device, hub_options, polling],
            help="send a hex code to a device, this can SOUND an alarm",
            description="Send a hex code to a device and show the state after it. This"
            " can SOUND an alarm, that is not silenced: use the silence command."
            + (
                " That only works for a known type of device. For another one, code 50"
                " silences most alarms, but make sure that you can stop the alarm on"
                " the device itself."
                if model == "k2"
                else ""
            ),
        )
        send.add_argument(
            "code",
            type=device_code,
            help="1 to 8 hex digits, zeros are added to it. For example 0101 switches"
            " a socket of a K1 on, and 0100 off",
        )
        socket = commands.add_parser(
            "socket",
            parents=[device, hub_options, polling],
            help="switch a socket",
        )
        socket.add_argument("state", choices=("on", "off"))
        rename = commands.add_parser(
            "rename",
            parents=[device, hub_options, polling],
            help="change the name of a device",
        )
        rename.add_argument(
            "name",
            type=k1_device_name if model == "k1" else device_name,
            help="the new name, at most 15 bytes. Accented characters take 2 bytes",
        )
        if model == "k2":
            commands.add_parser(
                "discover", parents=[k2_network], help="search for hubs"
            )
            commands.add_parser(
                "info", parents=[hub_options], help="show information about the hub"
            )
            pair = commands.add_parser(
                "pair", parents=[hub_options], help="add a new device to the hub"
            )
            pair.add_argument(
                "--timeout",
                type=positive,
                default=PAIRING_TIMEOUT_SECONDS,
                help="seconds to wait for the device (default: %(default)s)",
            )

    cloud = models.add_parser(
        "cloud",
        parents=[common],
        help="show the K1 connectors of an account",
        description="Show the K1 connectors of an Elro Connects account. The password"
        f" is asked for, or read from {ENV_PASSWORD} in the environment.",
    )
    cloud.add_argument(
        "--username", help=f"asked for if not set, or read from {ENV_USERNAME}"
    )
    return parser


def read_secrets(args: argparse.Namespace, out: Output) -> None:
    """Get what should not be on the command line, and hide it in the output."""
    if args.model == "cloud":
        args.username = (
            args.username or os.environ.get(ENV_USERNAME) or input("Username: ")
        )
        args.password = os.environ.get(ENV_PASSWORD) or getpass.getpass()
        out.hide(args.username, args.password)
        return
    if args.model == "k1":
        args.api_key = os.environ.get(ENV_API_KEY)
        if args.ask_api_key:
            args.api_key = getpass.getpass("API key: ")
        out.hide(args.api_key)
    if hub_id := getattr(args, "id", None):
        out.hide_connector_id(hub_id)


@contextlib.contextmanager
def raw_output(args: argparse.Namespace, out: Output) -> Iterator[None]:
    """Show the frames if asked for."""
    logger = logging.getLogger("elro")
    handler, level = k1_api.K1UDPHandler, logger.level
    if getattr(args, "raw", False):
        if args.model == "k1":
            # The log of the K1 does not have all frames
            k1_api.K1UDPHandler = k1_frame_logger(out)  # type: ignore[misc]
        else:
            logger.setLevel(logging.DEBUG)
    try:
        yield
    finally:
        k1_api.K1UDPHandler = handler  # type: ignore[misc]
        logger.setLevel(level)


def main(argv: list[str] | None = None) -> int:
    """Run the tool, returns the exit code."""
    parser = create_parser()
    args = parser.parse_args(argv)
    if (
        args.model == "k2"
        and args.command != "discover"
        and bool(args.host) != bool(args.id)
    ):
        parser.error("use --host and --id together, or none of them")

    out = Output(args.show_secrets)
    read_secrets(args, out)

    logging.basicConfig(
        level=logging.WARNING, handlers=[OutputHandler(out)], force=True
    )

    out(
        f"lib-elro-connects {__version__}, Python {platform.python_version()},"
        f" {platform.system()}: {args.model} {getattr(args, 'command', '')}".rstrip()
    )
    try:
        if args.model == "cloud":
            return asyncio.run(run_cloud(args, out))
        with raw_output(args, out):
            return asyncio.run(run_hub(args, out))
    except KeyboardInterrupt:
        out("Stopped")
        return 130
    except (HubError, ToolError) as err:
        out(f"Error: {err}")
    except OSError as err:
        out(f"Error: {err}. Is another program, like Home Assistant, using the port?")
    except Exception:  # noqa: BLE001, print the traceback without secrets
        out(traceback.format_exc())
    return 1


if __name__ == "__main__":
    sys.exit(main())
