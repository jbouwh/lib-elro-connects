"""Test the elro connects API."""

# pylint: disable=line-too-long,redefined-outer-name,protected-access

import asyncio
import json
import socket
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio

from elro.api import K1
from elro.command import (
    GET_ALL_EQUIPMENT_STATUS,
    GET_DEVICE_NAMES,
    GET_SCENES,
    SET_DEVICE_NAME,
    SILENCE_ALARM,
    SYN_DEVICE_STATUS,
    TEST_ALARM,
)

MOCK_AUTH_RESPONSE = b"NAME:ST_1234567890ab\nBIND:0000beef012345678deadbeef0123456\nKEY:deadbeef012345678deadbeef0123456\n"
MOCK_AUTH_RESPONSE_LIMITED = b"NAME:ST_1234567890ab\n"

MOCK_SCENE_RESPONSE = [
    b'{"msgId" : 3640,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 26,"sence_group" : 0,"answer_content" : "000000" }}}\n',
    b'{"msgId" : 3641,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 26,"sence_group" : 1,"answer_content" : "000001" }}}\n',
    b'{"msgId" : 3642,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 26,"sence_group" : 2,"answer_content" : "000002" }}}\n',
    b'{"msgId" : 3643,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 27,"scene_type" : 256 ,"scene_content" : "OVER"}}}\n',
]

MOCK_DEVICE_STATUS_RESPONSE = [
    b'{"msgId" : 3644,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 1,"device_name" : "0013","device_status" : "0364AAFF" }}}\n',
    b'{"msgId" : 3645,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 2,"device_name" : "0013","device_status" : "044B55FF" }}}\n',
    b'{"msgId" : 3646,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 3,"device_name" : "0013","device_status" : "0105FEFF" }}}\n',
    b'{"msgId" : 3647,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 65535,"device_name" : "STATUES","device_status" : "OVER" }}}\n',
]

MOCK_GET_DEVICE_NAME_RESPONSE = [
    b'{"msgId" : 3648,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 17,"answer_content" : "000140404040426567616e6567726f6e6424" }}}\n',
    b'{"msgId" : 3649,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 17,"answer_content" : "000240404045657273746520657461676524" }}}\n',
    b'{"msgId" : 3650,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 17,"answer_content" : "00034040404040404040405a6f6c64657224" }}}\n',
    b'{"msgId" : 3651,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 17,"answer_content" : "NAME_OVER" }}}\n',
]

MOCK_SOCKET_STATUS_ON_RESPONSE = [
    b'{"msgId" : 3652,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 1,"device_name" : "1200","device_status" : "04FF0101" }}}\n',
    b'{"msgId" : 3653,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 65535,"device_name" : "STATUES","device_status" : "OVER" }}}\n',
]
MOCK_SOCKET_STATUS_OFF_RESPONSE = [
    b'{"msgId" : 3654,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 1,"device_name" : "1200","device_status" : "04FF0100" }}}\n',
    b'{"msgId" : 3655,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 19,"device_ID" : 65535,"device_name" : "STATUES","device_status" : "OVER" }}}\n',
]

MOCK_SET_EQUIPMENT_RESPONSE = [
    b'{"msgId" : 8,"action" : "devSend","params" : {"devTid" : "ST_1234567890ab","appTid" :  [],"data" : {"cmdId" : 11,"answer_yes_or_no" : 2 }}}\n'
]


MOCK_SYNC_FINISHED = {
    GET_ALL_EQUIPMENT_STATUS["cmd_id"]: MOCK_DEVICE_STATUS_RESPONSE[-1],
    GET_DEVICE_NAMES["cmd_id"]: MOCK_GET_DEVICE_NAME_RESPONSE[-1],
}


class K1Mock(K1):
    """Mock class."""


@pytest_asyncio.fixture
async def mock_k1_connector():
    """Mock a K1 connector."""

    async def _async_create_datagram_endpoint(protocol_factory, remote_addr):
        """Mock protocol handler"""
        factory = protocol_factory()
        # Mock transport
        transport = MagicMock()
        transport().sendto = MagicMock()
        factory.connection_made(transport)
        # Mock authentication positive response
        factory.datagram_received(MOCK_AUTH_RESPONSE, remote_addr)
        return (transport, factory)

    loop = asyncio.get_running_loop()
    loop.create_datagram_endpoint = MagicMock()
    loop.create_datagram_endpoint.side_effect = _async_create_datagram_endpoint

    return K1Mock("127.0.0.1", "ST_1234567890ab")


@pytest_asyncio.fixture
async def mock_k1_connector_no_key():
    """Mock a K1 connector without api key exposure."""

    async def _async_create_datagram_endpoint(protocol_factory, remote_addr):
        """Mock protocol handler"""
        factory = protocol_factory()
        # Mock transport
        transport = MagicMock()
        transport().sendto = MagicMock()
        factory.connection_made(transport)
        # Mock authentication positive response
        factory.datagram_received(MOCK_AUTH_RESPONSE_LIMITED, remote_addr)
        return (transport, factory)

    loop = asyncio.get_running_loop()
    loop.create_datagram_endpoint = MagicMock()
    loop.create_datagram_endpoint.side_effect = _async_create_datagram_endpoint

    return K1Mock("127.0.0.1", "ST_1234567890ab")


def help_mock_command_reply(mock_k1_connector, response):
    """Mock sendto and send a reply from mock_replies."""
    req = 0

    def sendto(data):  # pylint disable=unused-argument
        """Mock a reply."""
        nonlocal req
        if req >= len(response):
            # No mock responses left
            return
        # The next reply can be asked for while this one is received
        reply = response[req]
        req += 1
        mock_k1_connector._protocol.datagram_received(
            reply, mock_k1_connector._remoteaddress
        )

    mock_k1_connector._transport.sendto.side_effect = sendto


@pytest.mark.asyncio
async def test_succesful_initialization_and_disconnect(mock_k1_connector_no_key):
    """Test the connection."""
    await mock_k1_connector_no_key.async_connect()
    assert (
        mock_k1_connector_no_key._transport.sendto.call_args_list[0][0][0]
        == b"IOT_KEY?ST_1234567890ab"
    )
    await mock_k1_connector_no_key.async_disconnect()


@patch("elro.api.TIME_OUT", 0.3)
@pytest.mark.asyncio
async def test_invalid_response(mock_k1_connector):
    """Test timeout on connection."""

    with (
        pytest.raises(K1.K1ConnectionError),
        patch("tests.test_api.MOCK_AUTH_RESPONSE", b"Invalid_data\n"),
    ):
        await mock_k1_connector.async_connect()

    # Start command without valid connection
    with pytest.raises(K1.K1ConnectionError):
        await mock_k1_connector.async_process_command(SYN_DEVICE_STATUS, sence_group=0)


@pytest.mark.asyncio
async def test_missing_key(mock_k1_connector_no_key):
    """Test missing api_key."""

    await mock_k1_connector_no_key.async_connect()

    # Start command without valid connection
    with pytest.raises(K1.K1ConnectionError):
        await mock_k1_connector_no_key.async_process_command(
            SYN_DEVICE_STATUS, sence_group=0
        )


@pytest.mark.asyncio
async def test_get_scenes(mock_k1_connector):
    """Test the getting scenes."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_SCENE_RESPONSE)

    result = await mock_k1_connector.async_process_command(GET_SCENES, sence_group=0)

    assert result[0] == json.loads(MOCK_SCENE_RESPONSE[0])["params"]["data"]


@pytest.mark.asyncio
async def test_sync_device_status(mock_k1_connector):
    """Test get device status."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_DEVICE_STATUS_RESPONSE)

    result = await mock_k1_connector.async_process_command(
        SYN_DEVICE_STATUS, sence_group=0
    )

    assert result[1]["device_type"] == "FIRE_ALARM"
    assert result[1]["signal"] == 3
    assert result[1]["battery"] == 100
    assert result[1]["device_state"] == "NORMAL"

    assert result[2]["device_type"] == "FIRE_ALARM"
    assert result[2]["signal"] == 4
    assert result[2]["battery"] == 75
    assert result[2]["device_state"] == "ALARM"

    assert result[3]["device_type"] == "FIRE_ALARM"
    assert result[3]["signal"] == 1
    assert result[3]["battery"] == 5
    assert result[3]["device_state"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_sync_socket_status(mock_k1_connector):
    """Test get device status."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_SOCKET_STATUS_OFF_RESPONSE)

    result = await mock_k1_connector.async_process_command(
        SYN_DEVICE_STATUS, sence_group=0
    )

    assert result[1]["device_type"] == "SOCKET"
    assert result[1]["signal"] == 4
    assert result[1]["battery"] == 255
    assert result[1]["device_state"] == "NORMAL"
    assert result[1]["device_value_data"] == 0
    assert result[1]["device_value"] == "off"

    help_mock_command_reply(mock_k1_connector, MOCK_SOCKET_STATUS_ON_RESPONSE)

    result = await mock_k1_connector.async_process_command(
        SYN_DEVICE_STATUS, sence_group=0
    )

    assert result[1]["device_type"] == "SOCKET"
    assert result[1]["signal"] == 4
    assert result[1]["battery"] == 255
    assert result[1]["device_state"] == "NORMAL"
    assert result[1]["device_value_data"] == 1
    assert result[1]["device_value"] == "on"


@pytest.mark.asyncio
async def test_api_access_properties(mock_k1_connector):
    """Test api access properties."""
    await mock_k1_connector.async_connect()

    assert mock_k1_connector.connector_id == "ST_1234567890ab"
    assert mock_k1_connector.bind_key == "0000beef012345678deadbeef0123456"
    assert mock_k1_connector.api_key == "deadbeef012345678deadbeef0123456"


@pytest.mark.asyncio
async def test_get_device_status(mock_k1_connector):
    """Test sync device status."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_DEVICE_STATUS_RESPONSE)

    result = await mock_k1_connector.async_process_command(GET_ALL_EQUIPMENT_STATUS)

    assert result[1]["device_type"] == "FIRE_ALARM"
    assert result[1]["signal"] == 3
    assert result[1]["battery"] == 100
    assert result[1]["device_state"] == "NORMAL"

    assert result[2]["device_type"] == "FIRE_ALARM"
    assert result[2]["signal"] == 4
    assert result[2]["battery"] == 75
    assert result[2]["device_state"] == "ALARM"

    assert result[3]["device_type"] == "FIRE_ALARM"
    assert result[3]["signal"] == 1
    assert result[3]["battery"] == 5
    assert result[3]["device_state"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_get_device_names(mock_k1_connector):
    """Test sync device status."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_GET_DEVICE_NAME_RESPONSE)

    result = await mock_k1_connector.async_process_command(GET_DEVICE_NAMES)
    assert result[1]["name"] == "Beganegrond"
    assert result[2]["name"] == "Eerste etage"
    assert result[3]["name"] == "Zolder"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("id", "name", "device_name_hex"),
    [
        (1, "Barn", "40404040404040404040404261726e24DAF2"),
        (2, "Kitchen", "40404040404040404b69746368656e2493AE"),
        (3, "First floor", "40404040466972737420666c6f6f7224390D"),
    ],
)
async def test_set_device_name(mock_k1_connector, id, name, device_name_hex):
    """Test set device name."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_SET_EQUIPMENT_RESPONSE)

    await mock_k1_connector.async_process_command(
        SET_DEVICE_NAME, device_ID=id, device_name=name
    )

    assert json.loads(
        mock_k1_connector._transport.sendto.call_args_list[1][0][0].decode("utf-8")
    ) == json.loads(
        '{"msgId": 1, "action": "appSend", "params": {"devTid": "ST_1234567890ab", "ctrlKey": "deadbeef012345678deadbeef0123456", "appTid": 1, "data": {"cmdId": 5, "device_ID": '
        + str(id)
        + ', "device_name": "'
        + device_name_hex
        + '"}}}'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("id", "mode", "response"),
    [
        (
            1,
            TEST_ALARM,
            "17000000",
        ),
        (
            1,
            SILENCE_ALARM,
            "00000000",
        ),
        (
            2,
            TEST_ALARM,
            "17000000",
        ),
        (
            2,
            SILENCE_ALARM,
            "00000000",
        ),
    ],
)
async def test_set_test_alarm(mock_k1_connector, id, mode, response):
    """Test set device name."""
    await mock_k1_connector.async_connect()

    help_mock_command_reply(mock_k1_connector, MOCK_SET_EQUIPMENT_RESPONSE)

    await mock_k1_connector.async_process_command(mode, device_ID=id)

    received = json.loads(
        mock_k1_connector._transport.sendto.call_args_list[1][0][0].decode("utf-8")
    )
    assert received["params"]["data"]["device_ID"] == id
    assert received["params"]["data"]["device_status"] == response


@pytest.mark.asyncio
async def test_configure(mock_k1_connector):
    """Test configuring the connector settings."""
    await mock_k1_connector.async_connect()
    assert mock_k1_connector._remoteaddress == ("127.0.0.1", 1025)
    await mock_k1_connector.async_configure("127.0.0.2", 1024)
    assert mock_k1_connector._remoteaddress == ("127.0.0.2", 1024)


@pytest.mark.asyncio
async def test_key_override():
    """Test overriding the API key."""

    # auth response WITH key to override
    auth_response = MOCK_AUTH_RESPONSE

    async def _async_create_datagram_endpoint(protocol_factory, remote_addr):
        """Mock protocol handler"""
        factory = protocol_factory()
        # Mock transport
        transport = MagicMock()
        transport().sendto = MagicMock()
        factory.connection_made(transport)
        # Mock authentication positive response
        factory.datagram_received(auth_response, remote_addr)
        return (transport, factory)

    loop = asyncio.get_running_loop()
    loop.create_datagram_endpoint = MagicMock()
    loop.create_datagram_endpoint.side_effect = _async_create_datagram_endpoint

    # test override provided key

    mock_k1_connector = K1Mock("127.0.0.1", "ST_1234567890ab", api_key="override_key")
    await mock_k1_connector.async_connect()

    assert mock_k1_connector.connector_id == "ST_1234567890ab"
    assert mock_k1_connector.bind_key == "0000beef012345678deadbeef0123456"
    assert mock_k1_connector.api_key == "override_key"

    # test add missing key with auth response WITHOUT key
    auth_response = MOCK_AUTH_RESPONSE_LIMITED

    mock_k1_connector = K1Mock("127.0.0.1", "ST_1234567890ab", api_key="override_key")
    await mock_k1_connector.async_connect()

    assert mock_k1_connector.connector_id == "ST_1234567890ab"
    assert mock_k1_connector.bind_key is None
    assert mock_k1_connector.api_key == "override_key"


@pytest.mark.asyncio
async def test_connect_socket_error():
    """Test a socket error, like a failing DNS lookup, when connecting."""

    loop = asyncio.get_running_loop()
    loop.create_datagram_endpoint = MagicMock()
    loop.create_datagram_endpoint.side_effect = socket.gaierror(
        socket.EAI_NONAME, "Name or service not known"
    )

    mock_k1_connector = K1Mock("k1.invalid", "ST_1234567890ab")
    with pytest.raises(K1.K1ConnectionError, match="Socket error"):
        await mock_k1_connector.async_connect()
    assert not mock_k1_connector._lock.locked()

    # A command will try to connect first
    with pytest.raises(K1.K1ConnectionError, match="Socket error"):
        await mock_k1_connector.async_process_command(GET_DEVICE_NAMES)
    assert not mock_k1_connector._lock.locked()


@pytest.mark.asyncio
async def test_process_command_socket_error(mock_k1_connector):
    """Test a socket error when sending a command."""

    await mock_k1_connector.async_connect()
    mock_k1_connector._transport.sendto.side_effect = OSError(
        101, "Network is unreachable"
    )

    with pytest.raises(K1.K1ConnectionError, match="Network is unreachable"):
        await mock_k1_connector.async_process_command(GET_DEVICE_NAMES)
    assert not mock_k1_connector._lock.locked()
    assert mock_k1_connector.api_key is None


class FakeHub(asyncio.DatagramProtocol):
    """A K1 hub on a local UDP port."""

    def __init__(self, auth_response, command_response):
        """Initialize the responses, no response is sent for None."""
        self.auth_response = auth_response
        self.command_response = command_response
        # Sent first, one by one: the next after an acknowledgement
        self.command_responses = []
        self.connects = 0

    def connection_made(self, transport):
        """Store the transport."""
        self.transport = transport

    def datagram_received(self, data, addr):
        """Answer a connect or a command."""
        if data.startswith(b"IOT_KEY?"):
            self.connects += 1
            response = self.auth_response
        elif self.command_responses:
            response = self.command_responses.pop(0)
        elif data == b"APP_answer_OK":
            return
        else:
            response = self.command_response
        if response is not None:
            self.transport.sendto(response, addr)


@pytest_asyncio.fixture
async def start_hub():
    """Start a fake hub, returns the hub, its K1 and the sockets of the K1."""
    loop = asyncio.get_running_loop()
    create_datagram_endpoint = loop.create_datagram_endpoint
    started = []

    async def _start_hub(auth_response=None, command_response=None):
        transport, hub = await create_datagram_endpoint(
            lambda: FakeHub(auth_response, command_response),
            local_addr=("127.0.0.1", 0),
        )
        k1 = K1("127.0.0.1", "ST_1234567890ab", transport.get_extra_info("sockname")[1])
        started.append((transport, k1))
        return hub, k1, transports

    transports = []

    async def _create_datagram_endpoint(*args, **kwargs):
        """Keep the transport of each socket that is opened."""
        transport, protocol = await create_datagram_endpoint(*args, **kwargs)
        transports.append(transport)
        return transport, protocol

    with (
        patch.object(loop, "create_datagram_endpoint", _create_datagram_endpoint),
        patch("elro.k1.api.TIME_OUT", 0.1),
    ):
        yield _start_hub
    for transport, k1 in started:
        await k1.async_disconnect()
        transport.close()


@pytest.mark.parametrize(
    "auth_response",
    [
        pytest.param(None, id="connect timeout"),
        pytest.param(b"invalid", id="invalid connect response"),
        pytest.param(MOCK_AUTH_RESPONSE_LIMITED, id="no API key"),
        pytest.param(MOCK_AUTH_RESPONSE, id="command timeout"),
    ],
)
async def test_failure_closes_socket(start_hub, auth_response):
    """Test no socket stays open after a failure, the K1 may not be used again."""
    hub, k1, transports = await start_hub(auth_response)
    for _ in range(2):
        with pytest.raises(K1.K1ConnectionError):
            await k1.async_process_command(GET_ALL_EQUIPMENT_STATUS)
        assert transports[-1].is_closing()
    # Each command starts with a new session
    assert hub.connects == len(transports) == 2


@pytest.mark.parametrize(
    ("command", "response", "error"),
    [
        pytest.param(GET_ALL_EQUIPMENT_STATUS, b"{}", KeyError, id="no params"),
        pytest.param(GET_ALL_EQUIPMENT_STATUS, b"[]", TypeError, id="no object"),
        pytest.param(
            GET_ALL_EQUIPMENT_STATUS,
            b'{"params": {"data": {"cmdId": 19, "device_name": "0013"}}}',
            KeyError,
            id="no device status",
        ),
        pytest.param(
            GET_DEVICE_NAMES,
            b'{"params": {"data": {"cmdId": 17, "answer_content": "0001%b"}}}'
            % (b"40" * 15 + b"xx"),
            ValueError,
            id="invalid hex in device name",
        ),
    ],
)
async def test_invalid_reply_closes_socket(start_hub, command, response, error):
    """Test the error of an invalid reply is raised, without an open socket."""
    finished = MOCK_SYNC_FINISHED[command["cmd_id"]]
    hub, k1, transports = await start_hub(MOCK_AUTH_RESPONSE, finished)
    hub.command_responses = [response, finished]
    with pytest.raises(error) as exc_info:
        await k1.async_process_command(command)
    assert exc_info.type is error
    assert [transport.is_closing() for transport in transports] == [True]
    assert not k1._lock.locked()

    # The next command starts with a new session
    hub.command_responses.clear()
    assert await k1.async_process_command(command) == {}
    assert hub.connects == 2


async def test_cancelled_connect_closes_socket(start_hub):
    """Test the socket is closed when connecting is cancelled."""
    _, k1, transports = await start_hub()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.02):
            await k1.async_connect()
    assert [transport.is_closing() for transport in transports] == [True]


async def test_reconnect_closes_previous_socket(start_hub):
    """Test connecting again closes the socket of the active session."""
    _, k1, transports = await start_hub(
        MOCK_AUTH_RESPONSE, MOCK_DEVICE_STATUS_RESPONSE[-1]
    )
    await k1.async_connect()
    await k1.async_connect()
    assert [transport.is_closing() for transport in transports] == [True, False]
    assert await k1.async_process_command(GET_ALL_EQUIPMENT_STATUS) == {}


async def test_command_after_failed_reconnect(start_hub):
    """Test a command connects again after reconnecting an active session failed."""
    hub, k1, transports = await start_hub(
        MOCK_AUTH_RESPONSE, MOCK_DEVICE_STATUS_RESPONSE[-1]
    )
    await k1.async_connect()
    with (
        patch.object(
            asyncio.get_running_loop(),
            "create_datagram_endpoint",
            side_effect=OSError(101, "Network is unreachable"),
        ),
        pytest.raises(K1.K1ConnectionError, match="Network is unreachable"),
    ):
        await k1.async_connect()
    assert await k1.async_process_command(GET_ALL_EQUIPMENT_STATUS) == {}
    assert hub.connects == 2
    assert [transport.is_closing() for transport in transports] == [True, False]


async def test_concurrent_commands_connect_once(start_hub):
    """Test commands that are started without a session share one connection."""
    hub, k1, transports = await start_hub(
        MOCK_AUTH_RESPONSE, MOCK_DEVICE_STATUS_RESPONSE[-1]
    )
    results = await asyncio.gather(
        *(k1.async_process_command(GET_ALL_EQUIPMENT_STATUS) for _ in range(3))
    )
    assert results == [{}, {}, {}]
    assert hub.connects == len(transports) == 1
