"""Elro connects API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import json
import logging
from typing import Any, TypedDict, cast

from elro.hub import HubConnectionError
from elro.k1.command import ACK_APP, CMD_CONNECT, Command, CommandAttributes
from elro.utils import hide_hub_id, parse_alarm_report, validate_json

ATTR_BIND = "BIND"
ATTR_KEY = "KEY"
ATTR_NAME = "NAME"

APP_ID = 0

TIME_OUT = 10
INTERVAL = 5
UDP_PORT_NO = 1025

# Frames with the status of a device, which the K1 also sends on its own
STATUS_COMMANDS = (Command.DEVICE_STATUS_UPDATE, Command.DEVICE_ALARM_TRIGGER)

# Called with the status of a device, and if it is an answer to a request
StatusCallback = Callable[[dict[str, Any], bool], None]

_LOGGER = logging.getLogger(__name__)


def status_record(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the data of a status frame, with the fields of a status update.

    Returns None for an event that is not about a device, and raises ValueError
    if an alarm cannot be decoded.
    """
    if data["cmdId"] != Command.DEVICE_ALARM_TRIGGER.value:
        return data
    if (report := parse_alarm_report(data.get("answer_content"))) is None:
        return None
    return data | {
        "device_ID": report.device_id,
        "device_name": report.type_code.upper(),
        "device_status": report.status,
    }


class K1UDPHandler(asyncio.BaseProtocol):
    """UDP test class."""

    def __init__(self, message, on_con_lost, on_datagram):
        """Initialize the protocol."""
        self.message = message
        self.on_con_lost = on_con_lost
        self._transport = None
        self._on_datagram = on_datagram
        # The datagrams for a request that waits for them, None at the end
        self.replies: asyncio.Queue[bytes | None] | None = asyncio.Queue()
        self.last_exc = None

    def connection_made(self, transport):
        """Send the message once the socket is open."""
        self._transport = transport
        self._transport.sendto(self.message)

    def datagram_received(self, data, addr):
        """Datagram reveived."""
        if self.replies is not None:
            self.replies.put_nowait(data)
        self._on_datagram(data, self._transport)

    def close_connection(self):
        """Close the connection."""
        self._transport.close()

    def error_received(self, exc):
        """Error received."""
        _LOGGER.warning("Error received: %s", exc)
        self.last_exc = exc

    def connection_lost(self, exc):
        """Handle the loss of the connection."""
        self.last_exc = exc
        self.on_con_lost.set_result(True)
        if self.replies is not None:
            self.replies.put_nowait(None)


class K1:
    """API class to Elro connects K1 adapter."""

    _lock = asyncio.Lock()
    _loop: asyncio.AbstractEventLoop | None = None

    class K1ConnectionError(HubConnectionError):
        """K1 exception class."""

        def __init__(self, message: str = "K1 connection error") -> None:
            """Initialize the exception."""
            self.message = message
            super().__init__(self.message)

    class Reponse(TypedDict):
        """API response."""

        received: int

    def __init__(
        self, ipaddress: str, k1_id: str, port: int = 1025, api_key: str | None = None
    ) -> None:
        """Initialize the module."""
        self._transport = None
        self._protocol = None
        self._remoteaddress = (ipaddress, port)
        self._k1_id = k1_id
        self._session: dict[str, str] = {}
        self._msg_id = 0
        self._api_key = api_key
        self.status_callback: StatusCallback | None = None
        # Called when a request for the status of the devices starts
        self.status_request_callback: Callable[[], None] | None = None
        # True while a request waits for the status of the devices
        self._status_requested = False

    def _handle_datagram(self, datagram: bytes, transport: Any) -> None:
        """Report and acknowledge a status, also if nobody asked for it."""
        try:
            data = validate_json(datagram)["params"]["data"]
            command = Command(data["cmdId"])
        except (KeyError, TypeError, ValueError):
            # Not a status, a request that waits for it raises the error
            return
        if command not in STATUS_COMMANDS:
            return
        try:
            record = status_record(data)
        except ValueError as err:
            # It can be an alarm, so make sure it does not go unnoticed
            _LOGGER.warning(
                "Cannot decode alarm message, please report it: %s (%s)",
                hide_hub_id(data.get("answer_content"), self._k1_id),
                err,
            )
            record = None
        if record is not None and self.status_callback is not None:
            requested = (
                self._status_requested and command is Command.DEVICE_STATUS_UPDATE
            )
            self.status_callback(record, requested)
        transport.sendto(ACK_APP.encode("utf-8"))

    def _close_session(self) -> None:
        """Drop the session and close its socket, the lock must be held."""
        if self._transport:
            self._transport.close()
        self._transport = None
        self._protocol = None
        self._session = {}

    async def async_connect(self) -> None:
        """Connect to the K1 hub."""
        await self._lock.acquire()
        try:
            await self._async_connect_locked()
        finally:
            self._lock.release()

    async def _async_connect_locked(self) -> None:
        """Connect to the K1 hub, the lock must be held by the caller."""

        def _store_session(self, data: str) -> None:
            """Store the session details."""
            if data:
                self._session = {}
                for line in data.rstrip().split("\n"):
                    key, value = line.strip().split(":")
                    self._session[key] = value
                # Allow to override the key if the connector is not providing the key or when the key is obtained from the cloud
                if self._api_key:
                    self._session[ATTR_KEY] = self._api_key

        self._loop = asyncio.get_running_loop()
        if not self._loop:
            return
        on_conn_lost = self._loop.create_future()
        payload = (CMD_CONNECT + self._k1_id).encode("utf-8")
        connected = False
        try:
            if self._transport:
                # Close the socket of a session that is still open
                self._transport.close()
            self._transport, self._protocol = await self._loop.create_datagram_endpoint(  # type: ignore[assignment]
                lambda: K1UDPHandler(payload, on_conn_lost, self._handle_datagram),
                remote_addr=self._remoteaddress,
            )
            data = await asyncio.wait_for(self._protocol.replies.get(), TIME_OUT)
            self._protocol.replies = None
            if data is not None:
                _store_session(self, data.decode("utf-8"))
                connected = True
                return
            raise K1.K1ConnectionError(
                "No data received, cannot connect to "
                f"hub {self._remoteaddress[0]} with id {self._k1_id}."
            )
        except (TimeoutError, ValueError) as exception:
            raise K1.K1ConnectionError(
                "Not received the expected result, cannot connect to "
                f"hub {self._remoteaddress[0]} with id {self._k1_id}."
                f" {exception.args}"
            ) from exception
        except OSError as exception:
            # E.g. socket.gaierror when the host name cannot be resolved
            raise K1.K1ConnectionError(
                f"Socket error, cannot connect to hub {self._remoteaddress[0]} "
                f"with id {self._k1_id}: {exception}"
            ) from exception
        finally:
            if not connected:
                # Also when cancelled, nobody closes the socket if the caller
                # does not try again
                self._close_session()

    async def async_disconnect(self) -> None:
        """Disconnect from the K1 hub."""
        if not self._protocol:
            return
        await self._lock.acquire()
        try:
            if self._transport and not self._protocol.on_con_lost.done():
                self._transport.close()
                self._transport = None
                self._protocol = None
                self._session = {}
        finally:
            self._lock.release()

    async def async_configure(
        self, ipaddress: str, port: int = 1025, api_key: str | None = None
    ) -> None:
        """Process updated settings."""
        try:
            await self._lock.acquire()
            if self._transport and not self._protocol.on_con_lost.done():
                self._transport.close()
        finally:
            self._transport = None
            self._protocol = None
            self._session = {}
            self._api_key = api_key
            self._remoteaddress = (ipaddress, port)
            self._lock.release()

    def _prepare_command(self, command_data: dict) -> bytes:
        """
        Construct a valid message from data.

        :param data: A string containing data to be send to the K1
        :return: A json message
        """
        self._msg_id += 1

        command = {
            "msgId": self._msg_id,
            "action": "appSend",
            "params": {
                "devTid": self._session[ATTR_NAME],
                "ctrlKey": self._session[ATTR_KEY],
                "appTid": 1,
                "data": command_data,
            },
        }
        return json.dumps(command).encode("utf-8")

    async def async_process_command(
        self,
        attributes: CommandAttributes,
        **argv: int | str,
    ) -> dict[int, dict[str, Any]] | None:
        """Get device names."""
        await self._lock.acquire()
        try:
            if not self._session or (
                self._protocol and self._protocol.on_con_lost.done()
            ):
                # Nothing can answer if the socket was lost between two requests
                await self._async_connect_locked()
            return await self._async_process_command_locked(attributes, **argv)
        except BaseException:
            # On any failure, nobody closes the socket if the caller does not
            # try again
            self._close_session()
            raise
        finally:
            self._lock.release()

    async def _async_process_command_locked(
        self,
        attributes: CommandAttributes,
        **argv: int | str,
    ) -> dict[int, dict[str, Any]] | None:
        """Process a command, the lock must be held by the caller."""
        iteration = 0
        if (
            not self._protocol
            or not self._transport
            or not self._loop
            or ATTR_KEY not in self._session
        ):
            raise K1.K1ConnectionError(
                "Not connected to a K1 hub or incorrect API key."
            )

        if attributes["attribute_transformer"]:
            attributes["attribute_transformer"](argv)
        command_data = {
            "cmdId": attributes["cmd_id"].value,
        }
        command_data.update(attributes["additional_attributes"])
        if argv:
            command_data.update(cast(Mapping[str, Any], argv))
        command = self._prepare_command(command_data)
        contentlist = []
        try:
            replies = self._protocol.replies = asyncio.Queue()
            self._status_requested = (
                Command.DEVICE_STATUS_UPDATE in attributes["receive_types"]
            )
            if self._status_requested and self.status_request_callback is not None:
                self.status_request_callback()
            self._transport.sendto(command)
            while True:
                # Run loop until last item
                raw_data = await asyncio.wait_for(replies.get(), TIME_OUT)
                if raw_data is None:
                    raise K1.K1ConnectionError(
                        f"The connection to hub {self._remoteaddress[0]} was closed."
                    )
                iteration += 1
                text = raw_data.decode("utf-8").strip()
                _LOGGER.debug(
                    "command attributes: %s received[%s]: %s",
                    command_data,
                    iteration,
                    text,
                )
                if text.casefold() == "{ST_answer_OK}".casefold():
                    continue
                data = validate_json(raw_data)["params"]["data"]
                received = Command(data["cmdId"])
                if received not in attributes["receive_types"]:
                    continue
                if received not in STATUS_COMMANDS:
                    # A status is acknowledged when it comes in
                    self._transport.sendto(ACK_APP.encode("utf-8"))
                if (
                    data.get(attributes["content_field"], "")
                    == attributes["content_sync_finished"]
                ):
                    break
                if received is Command.DEVICE_ALARM_TRIGGER:
                    try:
                        data = status_record(data)
                    except ValueError:
                        # Logged when it came in, the other devices are still fine
                        continue
                    if data is None:
                        continue
                contentlist.append(data)
        except (TimeoutError, ValueError, asyncio.CancelledError) as exception:
            raise K1.K1ConnectionError(
                "Not received the expected result, cannot connect to "
                f"hub {self._remoteaddress[0]} with id {self._k1_id}."
                f" {exception.args}"
            ) from exception
        except OSError as exception:
            raise K1.K1ConnectionError(
                f"Socket error, cannot communicate with hub {self._remoteaddress[0]} "
                f"with id {self._k1_id}: {exception}"
            ) from exception
        finally:
            self._status_requested = False
            self._protocol.replies = None
        return (
            attributes["content_transformer"](contentlist)
            if attributes["content_transformer"] is not None
            else None
        )

    @property
    def api_key(self) -> str | None:
        """Return the api key."""
        return self._session.get(ATTR_KEY, None)

    @property
    def bind_key(self) -> str | None:
        """Return the bind-key."""
        return self._session.get(ATTR_BIND, None)

    @property
    def connector_id(self) -> str | None:
        """Return the connector-id."""
        return self._session.get(ATTR_NAME, None)
