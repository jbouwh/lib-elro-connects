"""Tests for the frames that a K1 sends on its own."""

import asyncio
import json
import logging
from unittest.mock import patch

import pytest

from elro import __main__ as tool
from elro.command import GET_ALL_EQUIPMENT_STATUS
from elro.device import (
    STATE_ALARM,
    STATE_CLOSED,
    STATE_FIRE_ALARM,
    STATE_NORMAL,
    STATE_OPEN,
    STATE_TEMPERATURE_ALARM,
    STATE_TEST_ALARM,
    STATES_ON,
)
from elro.hub import HubConnectionError
from elro.k1.api import K1
from elro.k1.hub import K1Hub
from elro.utils import crc_maker_char, parse_alarm_report

HUB_ID = "ST_1234567890ab"
CONNECT_REPLY = b"NAME:%b\nBIND:beef\nKEY:dead\n" % HUB_ID.encode()
ACK = b"APP_answer_OK"

# Sent by a K1 when the test button of fire alarm 2 was pressed
ALARM_MESSAGE = "000BAD00020013042317B1EB4E"
STATUS_ALARM = "042317B1"
STATUS_CLEAR = "0423AA4D"
STATUS_LATER = "0464AAFF"
# Sent by a K1 when water alarm 7 got wet, this message has no device value
WATER_MESSAGE = "000AAD00070012042F55475C"
WATER_CLEAR = "0438AAFF"
WATER_ALARM = "042F55FF"


def frame(**data):
    """Return a frame of the K1."""
    params = {"devTid": HUB_ID, "appTid": [], "data": data}
    message = {"msgId": 25, "action": "devSend", "params": params}
    return json.dumps(message).encode() + b"\n"


def status(device_id, device_status, device_type="0013"):
    """Return the frame with the status of a device."""
    return frame(
        cmdId=19,
        device_ID=device_id,
        device_name=device_type,
        device_status=device_status,
    )


def name(device_id, text):
    """Return the frame with the name of a device."""
    content = f"{device_id:04X}" + (text.rjust(15, "@") + "$").encode().hex()
    return frame(cmdId=17, answer_content=content)


ALARM = frame(cmdId=25, answer_content=ALARM_MESSAGE)
STATUS_END = status(65535, "OVER", "STATUES")
NAMES_END = frame(cmdId=17, answer_content="NAME_OVER")
NAMES = [name(1, "Hall"), name(2, "Attic"), NAMES_END]
NORMAL = [status(1, "041FAA28"), status(2, STATUS_CLEAR), STATUS_END]


class FakeK1(asyncio.DatagramProtocol):
    """A K1 that sends all frames of an answer at once."""

    def __init__(self):
        self.statuses = NORMAL
        self.names = NAMES
        self.received = []
        self.client = None

    def connection_made(self, transport):
        self.transport = transport

    def send(self, *frames):
        """Send frames to the client that connected last."""
        for data in frames:
            self.transport.sendto(data, self.client)

    def datagram_received(self, data, addr):
        self.received.append(data)
        if data.startswith(b"IOT_KEY?"):
            self.client = addr
            self.send(CONNECT_REPLY)
        elif data != ACK:
            command = json.loads(data)["params"]["data"]["cmdId"]
            self.send(*{15: self.statuses, 14: self.names}.get(command, ()))


@pytest.fixture
async def k1():
    loop = asyncio.get_running_loop()
    transport, server = await loop.create_datagram_endpoint(
        FakeK1, local_addr=("127.0.0.1", 0)
    )
    yield server
    transport.close()


@pytest.fixture
async def hub(k1):
    port = k1.transport.get_extra_info("sockname")[1]
    hub = K1Hub("127.0.0.1", HUB_ID, port)
    # The lock is shared by all hubs, each test has its own event loop
    with (
        patch("elro.k1.api.TIME_OUT", 1),
        patch.object(K1, "_lock", asyncio.Lock()),
    ):
        yield hub
    await hub.disconnect()


@pytest.fixture
def updates(hub):
    """Return the list of updates that a listener gets."""
    updates = []
    hub.add_listener(lambda device_id, data: updates.append((device_id, data)))
    return updates


def states(updates):
    return [(device_id, data["device_state"]) for device_id, data in updates]


async def wait_for(condition):
    async with asyncio.timeout(2):
        while not condition():  # noqa: ASYNC110, the server has no event for it
            await asyncio.sleep(0.001)


async def acknowledged(k1):
    """Wait until the frames of a request are acknowledged, and forget them."""
    frames = len(k1.statuses) + len(k1.names)
    await wait_for(lambda: k1.received.count(ACK) >= frames)
    assert k1.received.count(ACK) == frames
    k1.received.clear()


def test_alarm_message_is_decoded():
    assert parse_alarm_report(ALARM_MESSAGE) == (2, "0013", STATUS_ALARM)
    assert parse_alarm_report(WATER_MESSAGE) == (7, "0012", "042F55")
    # The example of protocol.md
    assert parse_alarm_report("000BAD00030013046419A551EA") == (3, "0013", "046419A5")


@pytest.mark.parametrize(
    "message", [ALARM_MESSAGE, WATER_MESSAGE, "000BAD00030013046419A551EA"]
)
def test_alarm_message_ends_with_a_crc(message):
    """So these bytes are not a part of the status."""
    assert crc_maker_char(message[:-4]) == message[-4:]


async def test_water_alarm(hub, k1, updates):
    """The frames of a real alarm, that the K1 kept reporting after it."""
    k1.statuses = [status(7, WATER_CLEAR, "0012"), STATUS_END]
    await hub.get_devices()

    k1.send(frame(cmdId=25, answer_content=WATER_MESSAGE))
    await wait_for(lambda: updates)
    k1.statuses = [status(7, WATER_ALARM, "0012"), STATUS_END]
    for _ in range(2):
        assert (await hub.get_devices())[7]["device_state"] == STATE_ALARM

    # The answers have the same status, with the last known value
    ((device_id, data),) = updates
    assert device_id == 7
    assert data["device_type"] == "WATER_ALARM"
    assert (data["device_state"], data["battery"]) == (STATE_ALARM, 47)
    assert (data["device_value"], data["device_value_data"]) == ("0xff", 0xFF)


async def test_alarm_without_a_known_value(hub, k1, updates):
    await hub.connect()
    k1.send(frame(cmdId=25, answer_content=WATER_MESSAGE))
    await wait_for(lambda: updates)
    assert states(updates) == [(7, STATE_ALARM)]
    assert "device_value" not in updates[0][1]


async def test_answers_are_not_reported(hub, updates):
    assert hub.supports_push
    for _ in range(2):
        devices = await hub.get_devices()
        assert {key: data["name"] for key, data in devices.items()} == {
            1: "Hall",
            2: "Attic",
        }
    assert updates == []


async def test_alarm_between_requests(hub, k1, updates):
    await hub.get_devices()
    await acknowledged(k1)

    # The K1 repeated the alarm, missing one is worse than reporting it twice
    k1.send(ALARM, ALARM, ALARM)
    await wait_for(lambda: len(k1.received) == 3)

    assert k1.received == [ACK] * 3
    assert states(updates) == [(2, STATE_TEST_ALARM)] * 3
    data = updates[0][1]
    assert data["device_state"] in STATES_ON
    assert data["device_type"] == "FIRE_ALARM"
    assert (data["signal"], data["battery"], data["name"]) == (4, 35, "Attic")


# Composed frames: a real alarm was only recorded for a water alarm
@pytest.mark.parametrize("request_first", [True, False])
@pytest.mark.parametrize("command", [19, 25])
@pytest.mark.parametrize(
    ("type_code", "device_type"),
    [
        ("0013", "FIRE_ALARM"),
        ("0009", "SMOKE_ALARM"),
        ("0011", "HEAT_ALARM"),
        ("000E", "CO_ALARM"),
        ("000A", "GAS_ALARM"),
        ("0012", "WATER_ALARM"),
    ],
)
@pytest.mark.parametrize(
    ("code", "state"),
    [
        ("55", STATE_ALARM),
        ("19", STATE_FIRE_ALARM),
        ("22", STATE_FIRE_ALARM),
        ("18", STATE_TEMPERATURE_ALARM),
        ("BB", STATE_TEST_ALARM),
    ],
)
async def test_composed_alarm(
    hub, k1, updates, code, state, type_code, device_type, command, request_first
):
    """Each alarm is reported once, between requests and in an answer."""
    device_status = f"0423{code}00"
    if command == 19:
        alarm = status(2, device_status, type_code)
    else:
        content = f"000BAD0002{type_code}{device_status}0000"
        alarm = frame(cmdId=25, answer_content=content)

    if request_first:
        await hub.get_devices()
        k1.send(alarm)
    else:
        k1.statuses = [NORMAL[0], alarm, STATUS_END]
        assert (await hub.get_devices())[2]["device_state"] == state
    await wait_for(lambda: updates)

    assert states(updates) == [(2, state)]
    assert state in STATES_ON
    assert updates[0][1]["device_type"] == device_type


async def test_alarm_that_ends_during_the_first_request(hub, k1, updates):
    k1.statuses = [status(2, STATUS_ALARM), status(2, STATUS_CLEAR), STATUS_END]
    devices = await hub.get_devices()
    assert states(updates) == [(2, STATE_TEST_ALARM), (2, STATE_NORMAL)]
    assert devices[2]["device_state"] == STATE_NORMAL


async def test_socket_that_switches_during_a_request(hub, k1, updates):
    """The state of a socket is always normal, it is on or off in the value."""
    off, on = status(3, "04FF0100", "1200"), status(3, "04FF0101", "1200")
    k1.statuses = [off, STATUS_END]
    await hub.get_devices()
    assert updates == []
    k1.statuses = [on, off, STATUS_END]
    devices = await hub.get_devices()
    assert [data["device_value"] for _, data in updates] == ["on", "off"]
    assert devices[3]["device_value"] == "off"


async def test_temperature_that_changes_during_a_request(hub, k1, updates):
    cold, warm = status(3, "04641432", "0102"), status(3, "04641532", "0102")
    k1.statuses = [cold, STATUS_END]
    await hub.get_devices()
    k1.statuses = [warm, cold, STATUS_END]
    await hub.get_devices()
    assert [data["temperature"] for _, data in updates] == [21, 20]


@pytest.mark.parametrize("closes_in_names", [False, True])
async def test_new_door_that_closes_during_a_request(hub, k1, updates, closes_in_names):
    """The device is new, so get_devices would be the only one with the opening."""
    opened, closed = status(3, "04FF6600", "0101"), status(3, "04FFAA00", "0101")
    k1.statuses = [opened, closed, STATUS_END]
    if closes_in_names:
        k1.statuses, k1.names = [opened, STATUS_END], [closed, NAMES_END]
    devices = await hub.get_devices()
    assert states(updates) == [(3, STATE_OPEN), (3, STATE_CLOSED)]
    assert devices[3]["device_state"] == STATE_CLOSED


async def test_returned_state_is_not_reported_later(hub, k1, updates):
    k1.statuses = [status(3, "04FF6600", "0101"), STATUS_END]
    assert (await hub.get_devices())[3]["device_state"] == STATE_OPEN
    k1.send(status(3, "04FFAA00", "0101"))
    await wait_for(lambda: updates)
    assert states(updates) == [(3, STATE_CLOSED)]


async def test_removed_device_that_is_added_again(hub, k1, updates):
    """An alarm in the first answer about it is reported, also if it had one."""
    alarm = [NORMAL[0], status(2, "04235500"), STATUS_END]
    for k1.statuses in (alarm, [NORMAL[0], STATUS_END], alarm):
        await hub.get_devices()
    assert states(updates) == [(2, STATE_ALARM)] * 2


async def test_removed_device_with_overlapping_requests(hub, k1):
    """The second request does not return a device that only the first one had."""
    k1.names = []
    first = asyncio.ensure_future(hub.get_devices())
    second = asyncio.ensure_future(hub.get_devices())
    await wait_for(lambda: b'"cmdId": 14,' in b"".join(k1.received))
    k1.statuses, k1.names = [NORMAL[0], STATUS_END], NAMES
    k1.send(*NAMES)
    assert (await first).keys() == {1, 2}
    assert (await second).keys() == {1}


async def test_report_before_the_request_starts(hub, k1, updates):
    """A request that waits for another command is newer than a report then."""
    await hub.get_devices()
    k1.statuses = [NORMAL[0], STATUS_END]
    silence = asyncio.ensure_future(hub.silence_alarm(1))
    await wait_for(lambda: b'"cmdId": 1,' in k1.received[-1])
    request = asyncio.ensure_future(hub.get_devices())
    k1.send(ALARM)
    await wait_for(lambda: updates)
    k1.send(frame(cmdId=11, answer_yes_or_no=2))
    await silence
    assert (await request).keys() == {1}
    assert states(updates) == [(2, STATE_TEST_ALARM)]


async def test_alarm_that_lasts(hub, k1, updates):
    """An alarm in each answer is reported once, and returned each time."""
    await hub.get_devices()
    k1.statuses = [NORMAL[0], status(2, "04235500"), STATUS_END]
    for _ in range(2):
        assert (await hub.get_devices())[2]["device_state"] == STATE_ALARM
    assert states(updates) == [(2, STATE_ALARM)]


async def test_status_between_requests(hub, k1, updates):
    await hub.get_devices()
    await acknowledged(k1)
    k1.send(status(2, STATUS_LATER))
    await wait_for(lambda: k1.received)
    assert k1.received == [ACK]
    assert states(updates) == [(2, STATE_NORMAL)]
    assert updates[0][1]["battery"] == 100


async def test_alarm_that_ends_during_a_request(hub, k1, updates):
    """The listener gets the alarm, get_devices the state after it."""
    await hub.get_devices()
    k1.statuses = [
        status(1, "041FAA28"),
        status(2, STATUS_ALARM),
        status(4, "041FAAFF"),
        status(2, STATUS_CLEAR),
        STATUS_END,
    ]
    devices = await hub.get_devices()
    assert states(updates) == [(2, STATE_TEST_ALARM), (2, STATE_NORMAL)]
    assert devices[2]["device_state"] == STATE_NORMAL
    assert devices.keys() == {1, 2, 4}


@pytest.mark.parametrize(
    ("statuses", "names", "before"),
    [
        pytest.param([*NORMAL[:2], ALARM, STATUS_END], NAMES, True, id="status"),
        pytest.param(NORMAL, [NAMES[0], ALARM, *NAMES[1:]], True, id="names"),
        pytest.param([NORMAL[0], ALARM, STATUS_END], NAMES, False, id="no other"),
    ],
)
async def test_alarm_during_a_request(hub, k1, updates, statuses, names, before):
    """An older answer does not hide the alarm."""
    # The state of a new device that get_devices does not return
    expected = [(2, STATE_NORMAL)] * before + [(2, STATE_TEST_ALARM)]
    await hub.connect()
    k1.received.clear()
    k1.statuses, k1.names = statuses, names

    devices = await hub.get_devices()

    assert states(updates) == expected
    assert devices.keys() == {1, 2}
    assert devices[2]["device_state"] == STATE_TEST_ALARM
    assert devices[2]["name"] == "Attic"
    await acknowledged(k1)

    # The next answer is newer than the alarm
    k1.statuses, k1.names = NORMAL, NAMES
    assert (await hub.get_devices())[2]["device_state"] == STATE_NORMAL
    assert states(updates) == [*expected, (2, STATE_NORMAL)]


async def test_alarm_during_a_request_of_the_api(hub, k1):
    """Also without the hub class the request does not fail."""
    k1.statuses = [*NORMAL[:2], ALARM, STATUS_END]
    devices = await hub.api.async_process_command(GET_ALL_EQUIPMENT_STATUS)
    assert devices[2]["device_state"] == STATE_TEST_ALARM


async def test_alarm_during_another_command(hub, k1, updates):
    await hub.get_devices()
    silence = asyncio.ensure_future(hub.silence_alarm(1))
    await wait_for(lambda: b'"cmdId": 1,' in k1.received[-1])
    k1.send(ALARM, frame(cmdId=11, answer_yes_or_no=2))
    await silence
    assert states(updates) == [(2, STATE_TEST_ALARM)]


@pytest.mark.parametrize(
    ("content", "warnings"),
    [
        pytest.param("000BAD000200", 1, id="too short"),
        pytest.param(f"no hex {HUB_ID}", 1, id="no hex"),
        pytest.param(None, 1, id="nothing"),
        pytest.param("000BAC00020013042317B1EB4E", 0, id="scene"),
        pytest.param("000BAD00000013042317B1EB4E", 0, id="hub"),
    ],
)
async def test_other_alarm_messages(hub, k1, updates, caplog, content, warnings):
    """These do not break the request, and a possible alarm is logged."""
    k1.statuses = [NORMAL[0], frame(cmdId=25, answer_content=content), *NORMAL[1:]]
    with caplog.at_level(logging.WARNING):
        devices = await hub.get_devices()
    assert devices.keys() == {1, 2}
    assert updates == []
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == warnings
    assert all("please report it" in message for message in messages)
    assert HUB_ID[3:] not in "".join(messages)


async def test_other_frames_between_requests(hub, k1, updates):
    """Frames that cannot be decoded, or are not about a device, are ignored."""
    await hub.get_devices()
    k1.send(
        b"\xff", b"[]", b"{}", STATUS_END, frame(cmdId=999), NAMES[0], status(2, "x")
    )
    k1.send(ALARM)
    await wait_for(lambda: updates)
    assert states(updates) == [(2, STATE_TEST_ALARM)]
    assert (await hub.get_devices()).keys() == {1, 2}


async def test_listener_that_fails(hub, k1, caplog):
    updates = []

    def fail(device_id, data):
        raise RuntimeError("broken")

    hub.add_listener(fail)
    remove = hub.add_listener(lambda *args: updates.append(args))
    k1.statuses = [*NORMAL[:2], ALARM, STATUS_END]
    assert (await hub.get_devices())[2]["device_state"] == STATE_TEST_ALARM
    assert states(updates) == [(2, STATE_NORMAL), (2, STATE_TEST_ALARM)]
    assert "Error in a listener" in caplog.text

    remove()
    await acknowledged(k1)
    k1.send(ALARM)
    await wait_for(lambda: k1.received)
    assert len(updates) == 2


async def test_update_does_not_change_returned_devices(hub, k1, updates):
    devices = await hub.get_devices()
    k1.send(ALARM)
    await wait_for(lambda: updates)
    assert devices[2]["device_state"] == STATE_NORMAL


async def test_lost_connection_fails_the_request(hub, k1):
    await hub.connect()
    k1.statuses = []
    request = asyncio.ensure_future(hub.get_devices())
    await wait_for(lambda: b'"cmdId": 15,' in k1.received[-1])
    hub.api._transport.abort()
    with pytest.raises(HubConnectionError, match="was closed"):
        await request
    k1.statuses = NORMAL
    assert (await hub.get_devices()).keys() == {1, 2}


async def test_connection_lost_between_requests(hub, k1):
    """The next request connects again, it does not wait for an answer."""
    await hub.get_devices()
    protocol = hub.api._protocol
    hub.api._transport.abort()
    await wait_for(protocol.on_con_lost.done)
    async with asyncio.timeout(0.5):
        assert (await hub.get_devices()).keys() == {1, 2}


async def test_watch_shows_the_alarm(k1, capsys):
    port = k1.transport.get_extra_info("sockname")[1]
    args = tool.create_parser().parse_args(
        f"k1 watch --host 127.0.0.1 --id {HUB_ID} --port {port}"
        " --interval 0.2 --count 1".split()
    )
    args.api_key = None
    watch = asyncio.ensure_future(tool.run_hub(args, tool.Output()))
    output = ""

    def following():
        nonlocal output
        output += capsys.readouterr().out
        return "Following" in output

    await wait_for(following)
    k1.send(ALARM)
    assert await watch == 0

    lines = [line[24:] for line in capsys.readouterr().out.splitlines()]
    assert lines[0].startswith("push: 2 (Attic): FIRE_ALARM signal=4 battery=35")
    assert f"device_state={STATE_TEST_ALARM}" in lines[0]
    # The next answer of the K1 has another state
    assert lines[1].startswith("push: 2 (Attic): ")
    assert f"device_state={STATE_NORMAL}" in lines[1]
    assert lines[2:] == ["poll: no changes"]
