"""Test the command line tool."""

import asyncio
import contextlib
import json
import logging
import re
import threading
from unittest.mock import AsyncMock, patch

import pytest

from elro import __main__ as tool
from elro.hub import ElroHub, HubConnectionError, UnsupportedError
from elro.k1 import api as k1_api
from elro.k2.gateway import K2Gateway
from elro.k2.models import GatewayInfo, PairingResult, UpdateSource
from elro.k2.parser import parse_status_record

HUB_ID = "ST_1234567890ab"
API_KEY = "deadbeef012345678deadbeef0123456"
BIND_KEY = "0000beef012345678deadbeef0123456"
K1_ARGS = ["--host", "127.0.0.1", "--id", HUB_ID]
K2_ARGS = ["--host", "192.0.2.1", "--id", HUB_ID]


@pytest.fixture(autouse=True)
def restore_logging(monkeypatch):
    """Undo what the tool changes for the whole process."""
    monkeypatch.setattr(k1_api, "K1UDPHandler", k1_api.K1UDPHandler)
    for name in (tool.ENV_API_KEY, tool.ENV_USERNAME, tool.ENV_PASSWORD):
        monkeypatch.delenv(name, raising=False)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("elro").setLevel(logging.NOTSET)


class FakeHub(ElroHub):
    """A hub that keeps the actions."""

    def __init__(self):
        self.actions = []
        self.updates = []
        self.devices = {
            1: {"device_type": "FIRE_ALARM", "device_state": "NORMAL", "name": "Hall"},
            2: {"device_type": "SOCKET", "device_state": "NORMAL"},
        }

    async def connect(self):
        self.actions.append("connect")

    async def disconnect(self):
        self.actions.append("disconnect")

    async def get_devices(self):
        if self.updates:
            update = self.updates.pop(0)
            if isinstance(update, BaseException):
                raise update
            self.devices = update
        return self.devices

    async def test_alarm(self, device_id):
        self.actions.append(("test", device_id))

    async def silence_alarm(self, device_id):
        self.actions.append(("silence", device_id))

    async def set_socket(self, device_id, on):
        self.actions.append(("socket", device_id, on))

    async def set_name(self, device_id, name):
        self.actions.append(("rename", device_id, name))


@pytest.fixture
def fake_hub():
    hub = FakeHub()

    class HubClass:
        """Return the fake hub, a mock cannot be used with isinstance."""

        def __new__(cls, *_):
            return hub

    with patch.object(tool, "K1Hub", HubClass):
        yield hub


FAST = ["--interval", "0.01"]


def test_every_line_has_a_timestamp(capsys):
    tool.Output()("one\ntwo")
    lines = capsys.readouterr().out.splitlines()
    assert [line[24:] for line in lines] == ["one", "two"]
    for line in lines:
        assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} ", line)


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        (f"IOT_KEY?{HUB_ID}", "IOT_KEY?ST_***"),
        (
            f"NAME:{HUB_ID}\\nBIND:{BIND_KEY}\\nKEY:{API_KEY}",
            "NAME:ST_***\\nBIND:***\\nKEY:***",
        ),
        (f'{{"ctrlKey": "{API_KEY}", "a": 1}}', '{"ctrlKey": "***", "a": 1}'),
        ("{ST_answer_OK}", "{ST_answer_OK}"),
        (
            '{"msg":{"CMD_CODE":13,"data_str1":"My \\"wifi\\"","data_str2":"0000"}}',
            '{"msg":{"CMD_CODE":13,"data_str1":"***","data_str2":"0000"}}',
        ),
        (
            "{'msg': {'data_str1': \"Jan's wifi\", 'CMD_CODE': 13}}",
            "{'msg': {'data_str1': \"***\", 'CMD_CODE': 13}}",
        ),
        (
            '{"msg":{"CMD_CODE":130,"data_str1":"0001"}}',
            '{"msg":{"CMD_CODE":130,"data_str1":"0001"}}',
        ),
    ],
)
def test_mask(text, masked):
    assert tool.Output().mask(text) == masked
    assert tool.Output(show_secrets=True).mask(text) == text


def test_mask_known_values():
    out = tool.Output()
    out.hide("secret", "secret-long", None, "")
    assert out.mask("a secret-long secret") == "a *** ***"


def test_a_command_is_required(capsys):
    for args in ([], ["k1"], ["k1", *K1_ARGS], ["k1", "test", *K1_ARGS]):
        with pytest.raises(SystemExit):
            tool.main(args)


def test_devices(fake_hub, capsys):
    assert tool.main(["k1", "devices", *K1_ARGS]) == 0
    output = capsys.readouterr().out
    assert "1 (Hall): FIRE_ALARM device_state=NORMAL" in output
    assert "2 device(s)" in output
    assert HUB_ID not in output
    assert fake_hub.actions == ["connect", "disconnect"]


def test_watch_keeps_polling(fake_hub, capsys):
    alarm = {1: fake_hub.devices[1] | {"device_state": "ALARM"}}
    fake_hub.updates = [
        fake_hub.devices,
        fake_hub.devices,
        HubConnectionError(f"no reply from {HUB_ID}"),
        alarm,
    ]
    assert tool.main(["k1", "watch", *K1_ARGS, *FAST, "--count", "3"]) == 0
    lines = [line[24:] for line in capsys.readouterr().out.splitlines()]
    assert lines[-4:] == [
        "poll: no changes",
        "poll failed: no reply from ST_***",
        "poll: 1 (Hall): FIRE_ALARM device_state=ALARM",
        "poll: 2 is not reported",
    ]
    # Following the state changes nothing
    assert fake_hub.actions == ["connect", "disconnect"]


def test_test_alarm(fake_hub, capsys):
    args = ["k1", "test", "1", *K1_ARGS, *FAST, "--duration", "0.03"]
    assert tool.main(args) == 0
    assert fake_hub.actions == ["connect", ("test", 1), ("silence", 1), "disconnect"]
    assert "poll: no changes" in capsys.readouterr().out


@pytest.mark.parametrize(
    "error", [HubConnectionError("timeout"), asyncio.CancelledError(), ValueError()]
)
def test_alarm_is_silenced_after_an_error(fake_hub, error):
    """The alarm can sound if the reply on the command is lost."""
    fake_hub.test_alarm = AsyncMock(side_effect=error)
    with contextlib.suppress(asyncio.CancelledError):
        assert tool.main(["k1", "test", "1", *K1_ARGS, *FAST]) == 1
    assert fake_hub.actions == ["connect", ("silence", 1), "disconnect"]


def test_unsupported_alarm_is_not_silenced(fake_hub, capsys):
    fake_hub.test_alarm = AsyncMock(side_effect=UnsupportedError("no alarm"))
    assert tool.main(["k1", "test", "1", *K1_ARGS, *FAST]) == 1
    assert fake_hub.actions == ["connect", "disconnect"]
    assert "Error: no alarm" in capsys.readouterr().out


def test_failed_silence_is_reported(fake_hub, capsys):
    fake_hub.silence_alarm = AsyncMock(side_effect=HubConnectionError("timeout"))
    args = ["k1", "test", "1", *K1_ARGS, *FAST, "--duration", "0.01"]
    assert tool.main(args) == 1
    assert "WARNING: could not silence the alarm: timeout" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "action"),
    [
        (["silence", "1"], ("silence", 1)),
        (["socket", "2", "on"], ("socket", 2, True)),
        (["socket", "2", "off"], ("socket", 2, False)),
        (["rename", "1", "Kitchen"], ("rename", 1, "Kitchen")),
    ],
)
def test_actions(fake_hub, args, action):
    assert tool.main(["k1", *args, *K1_ARGS, *FAST]) == 0
    assert fake_hub.actions == ["connect", action, "disconnect"]


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (["test", "9"], "There is no supported device 9"),
        (["socket", "1", "on"], "Device 1 is not a socket"),
    ],
)
def test_wrong_device(fake_hub, capsys, args, error):
    assert tool.main(["k1", *args, *K1_ARGS, *FAST]) == 1
    assert fake_hub.actions == ["connect", "disconnect"]
    assert f"Error: {error}" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["", "a name that is too long", "\U0001f525"])
def test_invalid_name(name):
    with pytest.raises(SystemExit):
        tool.main(["k1", "rename", "1", name, *K1_ARGS])


def test_unexpected_error_hides_secrets(fake_hub, capsys):
    fake_hub.updates = [KeyError(HUB_ID)]
    assert tool.main(["k1", "devices", *K1_ARGS]) == 1
    captured = capsys.readouterr()
    assert "KeyError" in captured.out
    assert HUB_ID not in captured.out + captured.err


class K1Server(asyncio.DatagramProtocol):
    """A K1 with one device."""

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if data.startswith(b"IOT_KEY?"):
            self.transport.sendto(
                f"NAME:{HUB_ID}\nBIND:{BIND_KEY}\nKEY:{API_KEY}\n".encode(), addr
            )
        elif data != b"APP_answer_OK":
            command = json.loads(data)["params"]["data"]["cmdId"]
            for reply in {
                15: [
                    {"cmdId": 19, "device_ID": 1, "device_name": "0013"}
                    | {"device_status": "0464AAFF"},
                    {"cmdId": 19, "device_status": "OVER"},
                ],
                14: [{"cmdId": 17, "answer_content": "NAME_OVER"}],
            }[command]:
                self.transport.sendto(
                    json.dumps({"params": {"devTid": HUB_ID, "data": reply}}).encode(),
                    addr,
                )


@pytest.fixture
def k1_port():
    """Run a K1 in a thread, as the tool has its own event loop."""
    loop = asyncio.new_event_loop()
    transport, _ = loop.run_until_complete(
        loop.create_datagram_endpoint(K1Server, local_addr=("127.0.0.1", 0))
    )
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    yield str(transport.get_extra_info("sockname")[1])
    loop.call_soon_threadsafe(transport.close)
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


def test_k1_raw_frames(k1_port, capsys):
    args = ["k1", "devices", *K1_ARGS, "--port", k1_port]
    assert tool.main([*args, "--raw"]) == 0
    output = capsys.readouterr().out
    assert "sent IOT_KEY?ST_***" in output
    assert "received NAME:ST_***\\nBIND:***\\nKEY:***" in output
    assert '"ctrlKey": "***"' in output
    assert '"device_status": "0464AAFF"' in output
    assert "1 (-): FIRE_ALARM signal=4 battery=100 device_state=NORMAL" in output
    for secret in (HUB_ID, HUB_ID[3:], API_KEY, BIND_KEY):
        assert secret not in output

    assert tool.main([*args, "--raw", "--show-secrets"]) == 0
    assert API_KEY in capsys.readouterr().out


def test_k1_api_key_is_not_on_the_command_line(monkeypatch):
    with patch.object(tool, "K1Hub", side_effect=HubConnectionError) as hub_class:
        monkeypatch.setenv(tool.ENV_API_KEY, "from-environment")
        assert tool.main(["k1", "devices", *K1_ARGS]) == 1
        assert hub_class.call_args.args[-1] == "from-environment"
        with patch("getpass.getpass", return_value="asked-for"):
            tool.main(["k1", "devices", *K1_ARGS, "--ask-api-key"])
        assert hub_class.call_args.args[-1] == "asked-for"


@pytest.fixture
def k2_gateway():
    """Mock the communication of a K2 with a known and an unknown device."""
    records = {
        1: parse_status_record("0100134064AAFF"),
        2: parse_status_record("020FFF4064AAFF"),
    }

    async def connect(self):
        self._activated = True

    async def sync_devices(self):
        self._devices = records
        return records

    with (
        patch.object(K2Gateway, "connect", connect),
        patch.object(K2Gateway, "activate", AsyncMock(return_value=True)),
        patch.object(K2Gateway, "sync_devices", sync_devices),
        patch.object(K2Gateway, "send_device_action") as action,
    ):
        yield action


def test_k2_shows_devices_without_support(k2_gateway, capsys):
    assert tool.main(["k2", "devices", *K2_ARGS]) == 0
    output = capsys.readouterr().out
    assert "1 (-): FIRE_ALARM" in output
    assert "type 0FFF is not supported" in output


def test_k2_test_alarm(k2_gateway):
    args = ["k2", "test", "1", *K2_ARGS, *FAST, "--duration", "0.01"]
    assert tool.main(args) == 0
    assert [call.args for call in k2_gateway.call_args_list] == [
        (1, "17000000"),
        (1, "50000000"),
    ]


def test_k2_push(k2_gateway, capsys):
    pushed = parse_status_record("010013406455FF")

    async def sleep(_):
        for callback in hubs[0]._callbacks:
            callback(1, pushed, UpdateSource.PUSH)

    hubs = []
    init = K2Gateway.__init__

    def keep(self, *args):
        init(self, *args)
        hubs.append(self)

    with (
        patch.object(K2Gateway, "__init__", keep),
        patch.object(tool.asyncio, "sleep", sleep),
    ):
        assert tool.main(["k2", "watch", *K2_ARGS, "--count", "1"]) == 0
    lines = [line[24:] for line in capsys.readouterr().out.splitlines()]
    assert lines[-2].startswith("push: 1 (-): FIRE_ALARM")
    assert "device_state=ALARM" in lines[-2]
    # The poll reports the old state again
    assert "poll: 1" in lines[-1]
    assert "device_state=NORMAL" in lines[-1]


def test_k2_info_hides_the_wifi_name(k2_gateway, capsys):
    info = GatewayInfo(
        HUB_ID, "192.0.2.1", raw_data_str1="HomeNetwork", ssid="HomeNetwork"
    )
    with patch.object(K2Gateway, "get_gateway_info", AsyncMock(return_value=info)):
        assert tool.main(["k2", "info", *K2_ARGS]) == 0
        assert "HomeNetwork" not in capsys.readouterr().out
        assert tool.main(["k2", "info", *K2_ARGS, "--show-secrets"]) == 0
        assert "wifi=HomeNetwork" in capsys.readouterr().out


@pytest.mark.parametrize("joined", [True, False])
def test_k2_pair(k2_gateway, capsys, joined):
    device = parse_status_record("0100134064AAFF")
    result = PairingResult(device, already_known=True) if joined else None
    pair = AsyncMock(return_value=result)
    with patch.object(K2Gateway, "pair_new_device", pair):
        code = tool.main(["k2", "pair", *K2_ARGS, "--timeout", "3"])
    assert code == (0 if joined else 1)
    pair.assert_awaited_once_with(3)
    assert ("Device 1 was added" in capsys.readouterr().out) is joined


def test_k2_search(k2_gateway, capsys):
    gateway = K2Gateway("192.0.2.1", HUB_ID)
    with patch.object(tool, "discover_gateway", AsyncMock(return_value=gateway)):
        assert tool.main(["k2", "devices"]) == 0
    assert "Found ST_*** at 192.0.2.1" in capsys.readouterr().out
    with patch.object(tool, "discover_gateway", AsyncMock(return_value=None)):
        assert tool.main(["k2", "devices"]) == 1
    with pytest.raises(SystemExit):
        tool.main(["k2", "devices", "--host", "192.0.2.1"])


def test_k2_discover(capsys):
    gateways = AsyncMock(return_value=[K2Gateway("192.0.2.1", HUB_ID)])
    with patch.object(tool, "discover_gateways", gateways):
        assert tool.main(["k2", "discover"]) == 0
        assert "Found ST_*** at 192.0.2.1" in capsys.readouterr().out
        assert tool.main(["k2", "discover", "--show-secrets"]) == 0
        assert f"Found {HUB_ID} at 192.0.2.1" in capsys.readouterr().out


def test_port_in_use(capsys):
    error = OSError(98, "Address already in use")
    with patch.object(tool, "discover_gateways", AsyncMock(side_effect=error)):
        assert tool.main(["k2", "discover"]) == 1
    assert "using the port?" in capsys.readouterr().out


CONNECTOR = {
    "dev_id": HUB_ID,
    "ctrl_key": API_KEY,
    "bind_key": BIND_KEY,
    "model": "K1",
    "sw_version": "1.0",
    "online": True,
}


@pytest.mark.parametrize("show", [True, False])
def test_cloud(capsys, monkeypatch, show):
    monkeypatch.setenv(tool.ENV_PASSWORD, "my-password")
    with patch("elro.auth.ElroConnectsSession") as session_class:
        session = session_class.return_value
        session.async_login = AsyncMock()
        session.session = {"access_token": "token"}
        session.async_get_connectors = AsyncMock(return_value=[CONNECTOR])
        args = ["cloud", "--username", "me@example.com"]
        assert tool.main([*args, "--show-secrets"] if show else args) == 0
    session.async_login.assert_awaited_once_with("me@example.com", "my-password")
    output = capsys.readouterr().out
    assert (HUB_ID in output) is show
    assert (API_KEY in output) is show
    assert "my-password" not in output
    assert "token" not in output


def test_cloud_login_failed(capsys):
    with (
        patch("elro.auth.ElroConnectsSession") as session_class,
        patch("builtins.input", return_value="me"),
        patch("getpass.getpass", return_value="wrong"),
    ):
        session_class.return_value.async_login = AsyncMock()
        session_class.return_value.session = {"code": 3400010}
        assert tool.main(["cloud"]) == 1
    assert "The login failed" in capsys.readouterr().out
