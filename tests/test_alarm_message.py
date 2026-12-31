"""Tests for the alarm frames of a K2, which have no CMD_CODE."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest

from elro.device import STATE_NORMAL, STATE_TEST_ALARM, STATES_ON
from elro.k2 import gateway as gateway_mod
from elro.k2.hub import K2Hub
from elro.k2.models import AlarmState, UpdateSource
from elro.k2.parser import (
    parse_alarm_message,
    parse_push_update,
    parse_status_record,
    parse_sub_device_info_response,
)

HUB_ID = "ST_1234567890"
IP = "192.0.2.1"

# Sent by a GS198A-C hub when the test button of a smoke alarm was pressed
TEST_FRAMES = [
    ("000CA100060013045317DF00C63A", 6, 4, 83),
    ("000CA10006001304531771007ABB", 6, 4, 83),
    ("000CA100050013032717C6FE6289", 5, 3, 39),
]
# sub 6, smoke alarm, clear
CLEAR_RECORD = "0600134053AADF"


def alarm_frame(message, counter=1):
    return {
        "action": "NODE_SEND",
        "devID": HUB_ID,
        "msg": {"deviceID": counter, "alarmMessage": message},
    }


def sync_frame(record):
    return {
        "action": "NODE_SEND",
        "devID": HUB_ID,
        "msg": {"CMD_CODE": 55, "data_str1": record, "data_str2": ""},
    }


@pytest.fixture
def hub():
    hub = K2Hub(IP, HUB_ID)
    hub.gateway._sent = []
    hub.gateway._send = hub.gateway._sent.append
    return hub


@pytest.fixture
def updates(hub):
    updates = []
    hub.add_listener(lambda device_id, data: updates.append((device_id, data)))
    return updates


def test_test_button_reaches_the_listener(hub, updates):
    for counter, (message, *_) in enumerate(TEST_FRAMES, 1):
        hub.gateway._on_message(alarm_frame(message, counter), IP)

    assert [device_id for device_id, _ in updates] == [6, 6, 5]
    for (_, data), (_, _, signal, battery) in zip(updates, TEST_FRAMES, strict=True):
        assert data["device_type"] == "FIRE_ALARM"
        assert data["device_state"] == STATE_TEST_ALARM
        assert data["device_state"] in STATES_ON
        assert data["signal"] == signal
        assert data["battery"] == battery
    assert hub.gateway.devices[6].alarm_state is AlarmState.TEST


def test_alarm_frame_is_acknowledged_and_reported_as_push(hub):
    sources = []
    hub.gateway.add_update_callback(lambda *args: sources.append(args[2]))
    hub.gateway._on_message(alarm_frame(TEST_FRAMES[0][0]), IP)
    assert sources == [UpdateSource.PUSH]
    assert [json.loads(ack)["msg"]["CMD_CODE"] for ack in hub.gateway._sent] == [11]


def test_repeated_alarm_frame_is_reported_again(hub, updates):
    for _ in range(2):
        hub.gateway._on_message(alarm_frame(TEST_FRAMES[0][0]), IP)
    assert len(updates) == 2


def test_alarm_message_beside_msg(hub, updates):
    message = TEST_FRAMES[0][0]
    hub.gateway._on_message(
        {"action": "NODE_SEND", "devID": HUB_ID, "alarmMessage": message}, IP
    )
    assert [device_id for device_id, _ in updates] == [6]


def test_alarm_message_does_not_hide_the_cmd_code(hub, updates):
    frame = sync_frame("0100134064AAFF")
    frame["msg"]["alarmMessage"] = TEST_FRAMES[0][0]
    hub.gateway._on_message(frame, IP)
    assert [device_id for device_id, _ in updates] == [6, 1]


async def test_alarm_is_not_overwritten_by_an_older_poll(hub, updates, monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SYNC_RETRY_AFTER", 0.01)
    monkeypatch.setattr(gateway_mod, "_SYNC_COLLECT_SECONDS", 0.05)
    hub.gateway._activated = True
    hub.gateway.sync_device_names = AsyncMock(return_value={6: "Kitchen"})

    poll = asyncio.ensure_future(hub.gateway.sync_devices())
    await asyncio.sleep(0)
    hub.gateway._on_message(alarm_frame(TEST_FRAMES[0][0]), IP)
    # The hub made this record before the alarm
    hub.gateway._on_message(sync_frame(CLEAR_RECORD), IP)
    assert (await poll)[6].alarm_state is AlarmState.TEST

    # A newer poll does, and the alarm keeps the name
    poll = asyncio.ensure_future(hub.gateway.sync_devices())
    await asyncio.sleep(0)
    hub.gateway._on_message(sync_frame(CLEAR_RECORD), IP)
    assert (await poll)[6].alarm_state is AlarmState.CLEAR
    hub.gateway._on_message(alarm_frame(TEST_FRAMES[0][0]), IP)
    assert updates[-1][1]["name"] == "Kitchen"


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("000CAC00060013045317DF00C63A", id="scene"),
        pytest.param("000Cac00060013045317DF00C63A", id="scene_lower_case"),
        pytest.param("000CBC00060013045317DF00C63A", id="reminder"),
        pytest.param("000CAC", id="short_scene"),
        pytest.param("000CA10000000000000700C63A00", id="gateway"),
        pytest.param("000CA10000", id="short_gateway"),
    ],
)
def test_event_without_a_device_changes_nothing(hub, updates, caplog, message):
    hub.gateway._on_message(sync_frame(CLEAR_RECORD), IP)
    updates.clear()
    before = dict(hub.gateway.devices)
    with caplog.at_level(logging.INFO):
        hub.gateway._on_message(alarm_frame(message), IP)
    assert hub.gateway.devices == before
    assert not updates
    assert message in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "message",
    [
        "0",
        "000CA1",
        "000CA10006",
        "000CA100060013045317D",
        "000CA100060401045317DF",
        # A character of the battery level is missing
        "000CA10006001304517DF00C63A",
        "000CA10006FFFF045317DF00C63A",
        "000CA100060013045317DF00C63Z",
        "000CA1 00060013045317DF00C63A",
        "000CA100060013045317DF00C63A\n",
        123,
        0,
        False,
        [],
        {},
        ["000CA100060013045317DF00C63A"],
        {"a": 1},
    ],
)
def test_malformed_alarm_message_is_logged(hub, updates, caplog, message):
    hub.gateway._on_message(sync_frame(CLEAR_RECORD), IP)
    updates.clear()
    before = dict(hub.gateway.devices)
    hub.gateway._on_message(alarm_frame(message), IP)
    assert hub.gateway.devices == before
    assert not updates
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert repr(message) in record.getMessage()
    # People post this line
    assert HUB_ID not in record.getMessage()


@pytest.mark.parametrize("hub_id", [HUB_ID, HUB_ID.lower(), HUB_ID[3:]])
def test_malformed_alarm_message_hides_the_connector_id(hub, caplog, hub_id):
    hub.gateway._on_message(alarm_frame({"devID": hub_id, "a": "0006"}), IP)
    assert "Cannot decode alarm message" in caplog.text
    assert "0006" in caplog.text
    assert HUB_ID[3:].lower() not in caplog.text.lower()


@pytest.mark.parametrize("message", [None, ""])
def test_empty_alarm_message_is_no_alarm(hub, updates, caplog, message):
    frame = sync_frame(CLEAR_RECORD)
    frame["msg"]["alarmMessage"] = message
    hub.gateway._on_message(frame, IP)
    assert [data["device_state"] for _, data in updates] == [STATE_NORMAL]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_alarm_without_battery_level_is_reported(hub, updates, caplog):
    hub.gateway._on_message(alarm_frame("000CA100060013040017DF00C63A"), IP)
    ((device_id, data),) = updates
    assert device_id == 6
    assert data["device_state"] == STATE_TEST_ALARM
    assert "without battery level" in caplog.text


@pytest.mark.parametrize(
    ("raw_type", "state"),
    [
        pytest.param("0013", AlarmState.TEST, id="smoke_alarm"),
        pytest.param("0018", AlarmState.TEST, id="co2_detector"),
        # The same byte is a temperature or a setpoint
        pytest.param("0102", AlarmState.UNKNOWN, id="temperature_sensor"),
        pytest.param("0215", AlarmState.UNKNOWN, id="thermostat"),
    ],
)
def test_only_an_alarm_can_be_tested(raw_type, state):
    """The state byte 17 is a test alarm, but not for each type of device."""
    status = "04571732"
    pushed = {"data_str1": f"0001{raw_type}", "data_str2": status}
    for device in (
        parse_status_record(f"01{raw_type}40571732"),
        parse_push_update({"msg": pushed}),
        parse_sub_device_info_response({"msg": pushed}),
        parse_alarm_message(f"000CA10001{raw_type}{status}00C63A"),
    ):
        assert device.alarm_state is state


def test_repeater_has_a_longer_status():
    device = parse_alarm_message("000CA1000604010453AADF1200C63A")
    assert device.device_type == "401"
    assert device.raw_status == "0453AADF12"
    assert device.battery_pct == 83
