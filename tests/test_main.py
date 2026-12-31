"""Test the command line tool."""

import asyncio
import contextlib
from dataclasses import replace
import io
import json
import logging
import re
import sys
import threading
import time
from typing import ClassVar
from unittest.mock import AsyncMock, Mock, patch

import pytest

from elro import __main__ as tool
from elro.hub import ElroHub, HubConnectionError, UnsupportedError
from elro.k1 import api as k1_api
from elro.k2.gateway import K2Gateway
from elro.k2.models import GatewayInfo, PairingResult, UpdateSource
from elro.k2.parser import parse_status_record
from elro.utils import get_string_from_ascii, set_device_name
from examples import socket_demo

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
        socket = self.devices[device_id] | {"device_value": "on" if on else "off"}
        self.devices = self.devices | {device_id: socket}

    async def set_name(self, device_id, name):
        self.actions.append(("rename", device_id, name))

    async def send_code(self, device_id, code):
        self.actions.append(("send", device_id, code))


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
TEST = ["k1", "test", "1", *K1_ARGS, *FAST]
TESTED = ["connect", ("test", 1), ("silence", 1), "disconnect"]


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
            '{"msg":{"CMD_CODE":13,"rev_str1":"My wifi","rev_str2":"0000"}}',
            '{"msg":{"CMD_CODE":13,"rev_str1":"***","rev_str2":"0000"}}',
        ),
        ('{"devID":"K2_AB1234"} K2_AB1234', '{"devID":"***"} ***'),
        ("{'devID': 'K2_AB1234'}", "{'devID': '***'}"),
        ('{"devID": "NULL"} NULL', '{"devID": "NULL"} NULL'),
        # A name that looks like another command
        (
            """{"msg":{"CMD_CODE":13,"data_str1":"Home 'CMD_CODE':0, WiFi"}}""",
            '{"msg":{"CMD_CODE":13,"data_str1":"***"}}',
        ),
        (
            r"""{"msg":{"data_str1":"\"CMD_CODE\":0, WiFi","CMD_CODE":13}}""",
            '{"msg":{"data_str1":"***","CMD_CODE":13}}',
        ),
        (
            str(
                {"msg": {"CMD_CODE": 13, "data_str1": "'CMD_CODE':0, \"CMD_CODE\":0,"}}
            ),
            "{'msg': {'CMD_CODE': 13, 'data_str1': '***'}}",
        ),
        # Not complete, like a frame that cannot be decoded
        ('{"devID":"K2_AB K', '{"devID":"***'),
        (
            '{"msg":{"CMD_CODE":13,"data_str1":"My wi',
            '{"msg":{"CMD_CODE":13,"data_str1":"***"',
        ),
        ('{"msg":{"data_str1":"My wifi","CMD_', '{"msg":{"data_str1":"***","CMD_'),
        (
            '{"msg":{"data_str1":"My wifi","CMD_CODE":1',
            '{"msg":{"data_str1":"***","CMD_CODE":1',
        ),
        # The log has the text with escaped backslashes
        (
            r'{"msg":{"CMD_CODE":13,"data_str1":"My \\"wifi\\"","a":"b',
            '{"msg":{"CMD_CODE":13,"data_str1":"***","a":"b',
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


@pytest.mark.parametrize("key", ["devID", "data_str1"])
@pytest.mark.parametrize("end", ["", '"', "x", '"}'])
def test_mask_is_fast(key, end):
    """The alarm cannot be silenced while this runs."""
    out = tool.Output()
    started = time.monotonic()
    out.mask(f'{{"{key}":"' + "\\" * 60000 + end)
    out.mask(f'{{"{key}":"' + "\\a" * 30000 + end)
    assert time.monotonic() - started < 2


def test_mask_known_values():
    out = tool.Output()
    out.hide("secret", "secret-long", None, "")
    assert out.mask("a secret-long secret") == "a *** ***"


def test_mask_connector_id_after_its_frame():
    out = tool.Output()
    out.mask('Received plain frame: {"action":"NODE_ACK","devID":"K2_AB1234"}')
    assert out.mask("Discovered K2 devID=K2_AB1234") == "Discovered K2 devID=***"


@pytest.mark.parametrize(
    "frame", [r'{"devID":"K2\\AB\u00e9"}', str({"devID": "K2\\AB\xe9"})]
)
def test_mask_connector_id_with_escapes(frame):
    out = tool.Output()
    assert "AB" not in out.mask(frame)
    assert out.mask("Discovery: K2\\AB\xe9 answered") == "Discovery: *** answered"


def test_output_with_an_unsupported_character(monkeypatch):
    buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(buffer, encoding="cp1252"))
    out = tool.Output()
    out("caf\xe9 \u53a8")
    assert buffer.getvalue().rstrip().endswith(rb"caf\xe9 \u53a8")
    assert not out.closed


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
    assert tool.main([*TEST, "--duration", "0.03"]) == 0
    assert fake_hub.actions == TESTED
    assert "poll: no changes" in capsys.readouterr().out


@pytest.mark.parametrize("slow", ["test_alarm", "get_devices"])
@pytest.mark.parametrize("as_hub_error", [True, False])
def test_alarm_is_silenced_in_time(fake_hub, slow, as_hub_error):
    """A slow reply does not extend the test."""
    sounding = None

    async def wait(*_):
        nonlocal sounding
        if slow == "get_devices" and ("test", 1) not in fake_hub.actions:
            return fake_hub.devices
        if ("silence", 1) in fake_hub.actions:
            return fake_hub.devices
        sounding = time.monotonic()
        try:
            await asyncio.sleep(20)
        except asyncio.CancelledError:
            if as_hub_error:
                # Like the K1 does
                raise HubConnectionError("stopped") from None
            raise

    setattr(fake_hub, slow, wait)
    assert tool.main([*TEST, "--duration", "0.05"]) == 0
    assert time.monotonic() - sounding < 5
    assert fake_hub.actions[-2:] == [("silence", 1), "disconnect"]


@pytest.mark.parametrize("duration", ["nan", "inf", "-inf", "0", "-1", "x"])
def test_invalid_duration(duration):
    with pytest.raises(SystemExit):
        tool.main([*TEST, f"--duration={duration}"])


def test_closed_output_does_not_keep_the_alarm_on(fake_hub, monkeypatch, capsys):
    """The output can be sent to a program that stops."""

    def closed(*_, **__):
        if ("test", 1) in fake_hub.actions:
            raise BrokenPipeError

    monkeypatch.setattr("builtins.print", closed)
    assert tool.main(TEST) == 1
    assert fake_hub.actions == TESTED


def test_closed_output_does_not_start_an_alarm(fake_hub, monkeypatch, capsys):
    monkeypatch.setattr("builtins.print", Mock(side_effect=BrokenPipeError))
    assert tool.main(TEST) == 1
    assert fake_hub.actions == ["connect", "disconnect"]


@pytest.mark.parametrize("command", ["test", "silence"])
def test_ctrl_c_while_silencing(fake_hub, command):
    """The command is sent again, and the tool stops after that."""
    silence = fake_hub.silence_alarm

    async def interrupted(device_id):
        fake_hub.silence_alarm = silence
        asyncio.current_task().cancel()
        await asyncio.sleep(1)

    fake_hub.silence_alarm = interrupted
    args = ["k1", command, "1", *K1_ARGS, *FAST]
    if command == "test":
        args += ["--duration", "0.01"]
    with pytest.raises(asyncio.CancelledError):
        tool.main(args)
    assert fake_hub.actions[-2:] == [("silence", 1), "disconnect"]


@pytest.mark.parametrize("error", [HubConnectionError("timeout"), KeyError("params")])
def test_silence_is_tried_again(fake_hub, capsys, error):
    fake_hub.silence_alarm = AsyncMock(side_effect=[error, None])
    assert tool.main([*TEST, "--duration", "0.01"]) == 0
    assert fake_hub.silence_alarm.await_count == 2
    assert "WARNING: could not silence the alarm" in capsys.readouterr().out


def test_k1_silence_does_not_need_the_devices(fake_hub):
    fake_hub.get_devices = AsyncMock(side_effect=HubConnectionError("timeout"))
    assert tool.main(["k1", "silence", "1", *K1_ARGS, *FAST]) == 0
    assert fake_hub.actions == ["connect", ("silence", 1), "disconnect"]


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
        (["send", "2", "0101"], ("send", 2, "01010000")),
        # Also to a device that is not reported
        (["send", "9", "BB000000"], ("send", 9, "BB000000")),
    ],
)
def test_actions(fake_hub, args, action):
    assert tool.main(["k1", *args, *K1_ARGS, *FAST]) == 0
    assert fake_hub.actions == ["connect", action, "disconnect"]


SOCKET_ON = {2: {"device_type": "SOCKET", "device_state": "NORMAL"}}
SOCKET_ON[2]["device_value"] = "on"
SOCKET_OFF = {2: SOCKET_ON[2] | {"device_value": "off"}}
SOCKET_LOST = {2: SOCKET_ON[2] | {"device_state": "OFFLINE"}}
REPLACED = {2: SOCKET_ON[2] | {"device_type": "FIRE_ALARM"}}


@pytest.mark.parametrize(
    ("updates", "code"),
    [
        ([SOCKET_OFF, SOCKET_ON], 0),
        # The hub can need some time
        ([SOCKET_OFF, SOCKET_OFF, HubConnectionError("timeout"), SOCKET_ON], 0),
        ([SOCKET_OFF, SOCKET_OFF, SOCKET_OFF, SOCKET_OFF], 1),
        ([SOCKET_OFF, SOCKET_LOST, SOCKET_LOST, SOCKET_LOST], 1),
        ([SOCKET_OFF, {}, {}, {}], 1),
        # Another device took the ID of the socket
        ([SOCKET_OFF, *[REPLACED] * 3], 1),
        # The state from before the command does not count
        ([SOCKET_ON, *[HubConnectionError("timeout")] * 3], 1),
    ],
)
def test_socket_is_read_back(fake_hub, capsys, updates, code):
    fake_hub.updates = updates
    fake_hub.set_socket = AsyncMock()
    assert tool.main(["k1", "socket", "2", "on", *K1_ARGS, *FAST]) == code
    assert not updates
    fake_hub.set_socket.assert_awaited_once_with(2, True)
    output = capsys.readouterr().out
    assert ("The hub reports that socket 2 is on" in output) is (code == 0)
    assert ("WARNING: the hub did not report" in output) is (code == 1)


def test_socket_that_is_already_on(fake_hub, capsys):
    fake_hub.updates = [SOCKET_ON]
    assert tool.main(["k1", "socket", "2", "on", *K1_ARGS, *FAST]) == 0
    assert fake_hub.actions == ["connect", ("socket", 2, True), "disconnect"]
    assert "Socket 2 is already on" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (["test", "9"], "There is no device 9"),
        (["rename", "9", "Hall"], "There is no supported device 9"),
        (["socket", "1", "on"], "Device 1 is not a socket"),
    ],
)
def test_wrong_device(fake_hub, capsys, args, error):
    assert tool.main(["k1", *args, *K1_ARGS, *FAST]) == 1
    assert fake_hub.actions == ["connect", "disconnect"]
    assert f"Error: {error}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "name",
    [
        "",
        "a name that is too long",
        "\U0001f525",
        # Valid GBK, but the checksum fails
        "\u53a8\u623f",
        "a$b",
        "@home",
    ],
)
def test_invalid_name(name):
    with pytest.raises(SystemExit):
        tool.main(["k1", "rename", "1", name, *K1_ARGS])


@pytest.mark.parametrize("name", ["15 characters !", "me@home", "caf\xe9"])
def test_valid_name_is_stored_unchanged(name):
    argv = {"device_name": tool.k1_device_name(name)}
    set_device_name(argv)
    assert get_string_from_ascii(argv["device_name"][:32]) == name


def test_unexpected_error_hides_secrets(fake_hub, capsys):
    fake_hub.updates = [KeyError(HUB_ID)]
    assert tool.main(["k1", "devices", *K1_ARGS]) == 1
    captured = capsys.readouterr()
    assert "KeyError" in captured.out
    assert HUB_ID not in captured.out + captured.err


class K1Server(asyncio.DatagramProtocol):
    """A K1 with one device."""

    codes: ClassVar[list] = []

    def connection_made(self, transport):
        self.transport = transport
        self.codes.clear()

    def datagram_received(self, data, addr):
        if data.startswith(b"IOT_KEY?"):
            self.transport.sendto(
                f"NAME:{HUB_ID}\nBIND:{BIND_KEY}\nKEY:{API_KEY}\n".encode(), addr
            )
        elif data != b"APP_answer_OK":
            request = json.loads(data)["params"]["data"]
            if request["cmdId"] == 1:
                self.codes.append((request["device_ID"], request["device_status"]))
            for reply in {
                1: [{"cmdId": 11, "answer_yes_or_no": 2}],
                15: [
                    {"cmdId": 19, "device_ID": 1, "device_name": "0013"}
                    | {"device_status": "0464AAFF"},
                    {"cmdId": 19, "device_status": "OVER"},
                ],
                14: [{"cmdId": 17, "answer_content": "NAME_OVER"}],
            }[request["cmdId"]]:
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

    # The options of an earlier run do not stay
    assert tool.main(args) == 0
    output = capsys.readouterr().out
    assert "sent" not in output
    assert API_KEY not in output
    assert tool.main([*args, "--raw"]) == 0
    output = capsys.readouterr().out
    assert output.count("sent IOT_KEY?") == 1
    assert API_KEY not in output


def test_k1_send(k1_port, capsys):
    args = ["k1", "send", "3", "0101", *K1_ARGS, "--port", k1_port, *FAST]
    assert tool.main(args) == 0
    assert K1Server.codes == [(3, "01010000")]
    assert "poll: 1 (-): FIRE_ALARM" in capsys.readouterr().out


def test_k1_socket_demo(k1_port, capsys, monkeypatch):
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay: sleep(min(delay, 0.01)))
    demo = socket_demo.SocketDemo("127.0.0.1", HUB_ID, int(k1_port))
    asyncio.run(demo.async_test_socket(3, "0101"))
    assert K1Server.codes == [(3, "01010000")]
    output = capsys.readouterr().out
    assert "Send command 0101 to device with ID: 3" in output
    assert "1 (None): status=NORMAL data=" in output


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
        self._transport = Mock(is_open=True)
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


def test_k2_shows_only_devices_of_the_last_update(k2_gateway, capsys):
    known = parse_status_record("0100134064AAFF")
    unknown = parse_status_record("020FFF4064AAFF")
    updates = [{1: known, 2: unknown}, {2: unknown}, {1: known}]

    async def sync_devices(self):
        # The gateway keeps each device it has seen
        self._devices = {1: known, 2: unknown}
        return updates.pop(0)

    with patch.object(K2Gateway, "sync_devices", sync_devices):
        assert tool.main(["k2", "watch", *K2_ARGS, *FAST, "--count", "2"]) == 0
    lines = [line[24:] for line in capsys.readouterr().out.splitlines()]
    assert lines[-3] == "poll: 1 is not reported"
    assert lines[-2].startswith("poll: 1 (-): FIRE_ALARM")
    assert lines[-1] == "poll: 2 is not reported"


def test_k2_silence_needs_a_known_device(k2_gateway, capsys):
    assert tool.main(["k2", "silence", "1", *K2_ARGS, *FAST]) == 0
    assert [call.args for call in k2_gateway.call_args_list] == [(1, "50000000")]
    assert tool.main(["k2", "silence", "9", *K2_ARGS, *FAST]) == 1
    assert "There is no device 9" in capsys.readouterr().out


def test_k2_alarm_of_a_type_without_shared_data(k2_gateway, capsys):
    siren = {3: parse_status_record("03020E4064AAFF")}
    with (
        patch.object(K2Gateway, "sync_devices", AsyncMock(return_value=siren)),
        patch.object(K2Gateway, "devices", siren),
    ):
        assert tool.main(["k2", "silence", "3", *K2_ARGS, *FAST]) == 0
        args = ["k2", "test", "3", *K2_ARGS, *FAST, "--duration", "0.01"]
        assert tool.main(args) == 0
    assert "type 020E is not supported" in capsys.readouterr().out
    assert [call.args for call in k2_gateway.call_args_list] == [
        (3, "50000000"),
        (3, "51000000"),
        (3, "50000000"),
    ]


@pytest.mark.parametrize("model", ["k1", "k2"])
@pytest.mark.parametrize("code", ["", "XY", "010100000", "0x01", "01 01"])
def test_invalid_code(model, code):
    with pytest.raises(SystemExit):
        tool.main([model, "send", "1", code, *K1_ARGS])


@pytest.mark.parametrize("model", ["k1", "k2"])
@pytest.mark.parametrize("command", [["silence"], ["send", "0101"]])
@pytest.mark.parametrize("device_id", ["-1", "65536", "x"])
def test_invalid_device_id(model, command, device_id):
    args = [model, command[0], *K1_ARGS, "--", device_id, *command[1:]]
    with pytest.raises(SystemExit):
        tool.main(args)


@pytest.mark.parametrize(("model", "limited"), [("k1", False), ("k2", True)])
def test_send_help(model, limited, capsys):
    with pytest.raises(SystemExit):
        tool.main([model, "send", "-h"])
    text = " ".join(capsys.readouterr().out.split())
    assert "use the silence command." in text
    assert ("only works for a known type" in text) is limited


@pytest.mark.parametrize("device_id", [1, 2, 9])
def test_k2_send(k2_gateway, device_id, capsys):
    args = ["k2", "send", str(device_id), "02bb", *K2_ARGS, *FAST]
    assert tool.main(args) == 0
    k2_gateway.assert_called_once_with(device_id, "02bb0000")
    output = capsys.readouterr().out
    assert f"Sending code 02bb0000 to device {device_id}" in output
    # The state after it
    assert "poll: 1 (-): FIRE_ALARM" in output


@pytest.fixture
def k2_rename(k2_gateway):
    """Return the answers of a K2 to a request for its names, and the new names."""
    answers = []

    async def sync_device_names(self):
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    with (
        patch.object(K2Gateway, "sync_device_names", sync_device_names),
        patch.object(K2Gateway, "send_device_name") as rename,
    ):
        yield answers, rename


NOT_REPORTED = "the hub did not report a name for device 1. This does not mean that"
OLD_NAME = "device 1 was not renamed so far, the hub reports Hall"
LOST = HubConnectionError("no answer")


@pytest.mark.parametrize(
    ("answers", "exit_code", "text"),
    [
        ([{1: "Kitchen"}], 0, "Device 1 was renamed, the hub reports Kitchen"),
        # The hub can be slow, leave the name out or not answer
        ([{1: "Hall"}, {}, {1: "Kitchen"}], 0, "Device 1 was renamed"),
        ([LOST, {1: "Kitchen"}], 0, "Device 1 was renamed"),
        ([{}, {2: "Kitchen"}, {}], 1, NOT_REPORTED),
        ([LOST, LOST, LOST], 1, NOT_REPORTED),
        ([{1: "Hall"}, {}, LOST], 1, OLD_NAME),
    ],
)
def test_k2_rename(k2_rename, capsys, answers, exit_code, text):
    k2_rename[0].extend(answers)
    args = ["k2", "rename", "1", "Kitchen", *K2_ARGS, *FAST]
    assert tool.main(args) == exit_code
    k2_rename[1].assert_called_once_with(1, "Kitchen")
    # Each answer was needed
    assert not k2_rename[0]
    output = capsys.readouterr().out
    assert text in output
    assert ("was renamed, the hub reports" in output) is (exit_code == 0)


def test_k2_rename_of_a_type_without_shared_data(k2_rename):
    k2_rename[0].append({2: "\u53a8\u623f"})
    args = ["k2", "rename", "2", "\u53a8\u623f", *K2_ARGS, *FAST]
    assert tool.main(args) == 0
    k2_rename[1].assert_called_once_with(2, "\u53a8\u623f")


def test_k2_rename_to_the_same_name(k2_rename, capsys):
    named = {1: replace(parse_status_record("0100134064AAFF"), nickname="Hall")}
    with (
        patch.object(K2Gateway, "sync_devices", AsyncMock(return_value=named)),
        patch.object(K2Gateway, "devices", named),
    ):
        assert tool.main(["k2", "rename", "1", "Hall", *K2_ARGS, *FAST]) == 0
    k2_rename[1].assert_not_called()
    assert "already has the name Hall" in capsys.readouterr().out


def test_k2_rename_of_an_unknown_device(k2_rename, capsys):
    assert tool.main(["k2", "rename", "9", "Hall", *K2_ARGS, *FAST]) == 1
    k2_rename[1].assert_not_called()
    assert "There is no device 9" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("name", "error"),
    [("", "is empty"), ("a name that is too long", "has 23 bytes"), ("a$b", "a $")],
)
def test_k2_rename_to_an_invalid_name(k2_rename, capsys, name, error):
    with pytest.raises(SystemExit):
        tool.main(["k2", "rename", "1", name, *K2_ARGS])
    k2_rename[1].assert_not_called()
    assert error in capsys.readouterr().err


def test_k2_device_without_an_alarm(k2_gateway, capsys):
    assert tool.main(["k2", "silence", "2", *K2_ARGS, *FAST]) == 1
    assert "does not support this" in capsys.readouterr().out
    k2_gateway.assert_not_called()


@pytest.mark.parametrize("works", [True, False])
def test_k2_socket(k2_gateway, capsys, works):
    records = {3: parse_status_record("03021440FF0100")}

    def switch(device_id, code):
        if works:
            records[device_id] = parse_status_record(f"03021440FF{code[:4]}")

    k2_gateway.side_effect = switch
    with (
        patch.object(K2Gateway, "sync_devices", AsyncMock(return_value=records)),
        patch.object(K2Gateway, "devices", records),
    ):
        args = ["k2", "socket", "3", "on", *K2_ARGS, *FAST]
        assert tool.main(args) == (0 if works else 1)
    k2_gateway.assert_called_once_with(3, "01010000")
    output = capsys.readouterr().out
    assert ("The hub reports that socket 3 is on" in output) is works


def test_k2_socket_refuses_another_device(k2_gateway, capsys):
    assert tool.main(["k2", "socket", "1", "on", *K2_ARGS, *FAST]) == 1
    assert "Device 1 is not a socket" in capsys.readouterr().out
    k2_gateway.assert_not_called()


def test_k2_raw_log_is_restored(k2_gateway):
    assert tool.main(["k2", "devices", *K2_ARGS, "--raw"]) == 0
    assert logging.getLogger("elro").level == logging.NOTSET


def test_k2_test_alarm(k2_gateway):
    args = ["k2", "test", "1", *K2_ARGS, *FAST, "--duration", "0.01"]
    assert tool.main(args) == 0
    assert [call.args for call in k2_gateway.call_args_list] == [
        (1, "17000000"),
        (1, "50000000"),
    ]


def test_k2_alarm_is_silenced_after_the_socket_was_lost(k2_gateway):
    connections = []
    connect = K2Gateway.connect

    async def track_connect(self):
        await connect(self)
        connections.append(self)

    def lose_socket(*args):
        if len(k2_gateway.call_args_list) == 1:
            connections[0]._transport.is_open = False

    k2_gateway.side_effect = lose_socket
    with patch.object(K2Gateway, "connect", track_connect):
        assert (
            tool.main(["k2", "test", "1", *K2_ARGS, *FAST, "--duration", "0.01"]) == 0
        )
    assert [call.args for call in k2_gateway.call_args_list] == [
        (1, "17000000"),
        (1, "50000000"),
    ]
    # Connected again before the alarm was silenced
    assert len(connections) == 2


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


def test_k2_discover_hides_another_form_of_id(capsys):
    gateways = AsyncMock(return_value=[K2Gateway("192.0.2.1", "K2_AB1234")])
    with patch.object(tool, "discover_gateways", gateways):
        assert tool.main(["k2", "discover"]) == 0
    assert "Found *** at 192.0.2.1" in capsys.readouterr().out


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
