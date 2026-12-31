"""Both hubs report devices in the same format."""

import asyncio
import dataclasses
import json
from unittest.mock import AsyncMock

import pytest

from elro.command import SET_DEVICE_NAME, SILENCE_ALARM, TEST_ALARM, TEST_ALARM_ALT
from elro.device import (
    DEVICE_VALUE_OFF,
    DEVICE_VALUE_ON,
    SOCKET,
    STATE_OFFLINE,
    device_type_name,
)
from elro.hub import HubError, InvalidNameError, UnsupportedError
from elro.k1.hub import K1Hub
from elro.k2 import gateway as gateway_mod
from elro.k2.device_profiles import DEVICE_PROFILES
from elro.k2.hub import K2_TYPES, K2Hub, device_data
from elro.k2.models import UpdateSource
from elro.k2.parser import parse_status_record
from elro.utils import get_device_states


@pytest.mark.parametrize(
    ("code", "device_type"),
    [("013", "FIRE_ALARM"), ("0013", "FIRE_ALARM"), ("101", "DOOR_WINDOW_SENSOR")],
)
def test_type_codes_are_shared(code, device_type):
    assert device_type_name(code) == device_type


@pytest.mark.parametrize("state", ["AA", "55", "BB", "11"])
def test_same_status_gives_the_same_data(state):
    k1 = get_device_states(
        [{"device_ID": 1, "device_name": "0013", "device_status": f"0457{state}00"}]
    )[1]
    del k1["device_status_data"]
    k2 = device_data(parse_status_record(f"010013{'4'}057{state}00"))
    assert k2 == k1 | {
        "device_value": k2["device_value"],
        "device_value_data": k2["device_value_data"],
    }


async def test_k1_test_alarm_depends_on_the_device_type():
    hub = K1Hub("192.0.2.1", "ST_1234567890ab")
    hub.api.async_process_command = AsyncMock()
    hub._devices = {1: {"device_type": "FIRE_ALARM"}, 2: {"device_type": "CO_ALARM"}}
    await hub.test_alarm(1)
    await hub.test_alarm(2)
    await hub.silence_alarm(2)
    assert [c.args[0] for c in hub.api.async_process_command.call_args_list] == [
        TEST_ALARM,
        TEST_ALARM_ALT,
        SILENCE_ALARM,
    ]


async def test_k1_set_name():
    hub = K1Hub("192.0.2.1", "ST_1234567890ab")
    hub.api.async_process_command = AsyncMock()
    await hub.set_name(1, "Kitchen")
    hub.api.async_process_command.assert_awaited_once_with(
        SET_DEVICE_NAME, device_ID=1, device_name="Kitchen"
    )


@pytest.mark.parametrize(
    "name", ["", "  ", "a name that is too long", "\xe9" * 8, "a$b", "\U0001f525"]
)
async def test_k1_set_name_refuses_an_invalid_name(name):
    hub = K1Hub("192.0.2.1", "ST_1234567890ab")
    hub.api.async_process_command = AsyncMock()
    with pytest.raises(InvalidNameError, match="The name") as error:
        await hub.set_name(1, name)
    assert isinstance(error.value, HubError)
    hub.api.async_process_command.assert_not_called()


async def test_k2_actions_come_from_the_device_profile():
    hub = K2Hub("192.0.2.1", "ST_1234567890")
    sent = []
    hub.gateway.connect = AsyncMock()
    hub.gateway._activated = True
    await hub.connect()
    hub.gateway.send_device_action = lambda *args: sent.append(args)
    hub.gateway._devices = {1: parse_status_record("0100134057AA00")}
    await hub.test_alarm(1)
    await hub.silence_alarm(1)
    assert sent == [(1, "17000000"), (1, "50000000")]
    with pytest.raises(UnsupportedError):
        await hub.test_alarm(9)


async def k2_hub_with(*records):
    """Return a connected K2 with these devices, and the list of sent commands."""
    hub = K2Hub("192.0.2.1", "ST_1234567890")
    sent = []
    hub.gateway.connect = AsyncMock()
    hub.gateway._activated = True
    await hub.connect()
    hub.gateway._send = lambda message: sent.append(json.loads(message)["msg"])
    devices = [parse_status_record(record) for record in records]
    hub.gateway._devices = {device.sub_id: device for device in devices}
    return hub, sent


@pytest.mark.parametrize("code", ["0200", "1200", "0214", "0218"])
async def test_k2_set_socket(code):
    hub, sent = await k2_hub_with(f"03{code}40FF0100")
    await hub.set_socket(3, True)
    await hub.set_socket(3, False)
    assert [(m["CMD_CODE"], m["rev_str1"], m["rev_str2"]) for m in sent] == [
        (1, "0003", "01010000"),
        (1, "0003", "01000000"),
    ]


@pytest.mark.parametrize(
    "code",
    # 0018 and 0019 are detectors, and not the socket types 18 and 19 of the app
    ["0013", "0018", "0019", "0101", "0201", "0215", "0216", "020E", "0FFF"],
)
async def test_k2_set_socket_refuses_another_device(code):
    hub, sent = await k2_hub_with(f"03{code}4064AAFF")
    for device_id in (3, 9):
        with pytest.raises(UnsupportedError, match=f"{device_id} is not a socket"):
            await hub.set_socket(device_id, True)
    assert not sent


def test_k2_detectors_are_not_sockets():
    sockets = {
        code
        for code, profile in DEVICE_PROFILES.items()
        if (K2_TYPES.get(code) or device_type_name(code)) == SOCKET
        and (profile.capabilities or profile.test_action)
    }
    assert not sockets


@pytest.mark.parametrize(
    ("status", "value"),
    [("FF0101", DEVICE_VALUE_ON), ("FF0100", DEVICE_VALUE_OFF), ("64AAFF", "0xff")],
)
def test_k2_socket_reports_its_value_like_a_k1(status, value):
    k1 = get_device_states(
        [{"device_ID": 3, "device_name": "1200", "device_status": f"04{status}"}]
    )[3]
    polled = device_data(parse_status_record(f"03021440{status}"))
    hub = K2Hub("192.0.2.1", "ST_1234567890")
    pushed = []
    hub.add_listener(lambda device_id, data: pushed.append((device_id, data)))
    hub.gateway._on_push_update(
        {"msg": {"CMD_CODE": 19, "data_str1": "0003021400", "data_str2": f"04{status}"}}
    )
    assert pushed == [(3, polled)]
    for key in ("device_type", "device_state", "device_value"):
        assert polled[key] == k1[key]
    assert polled["device_value"] == value


K2_RECORD = "0100134064AAFF"


def test_k2_offline_device_is_reported_as_offline():
    device = dataclasses.replace(parse_status_record(K2_RECORD), raw_status="NULL")

    data = device_data(device)

    assert data["device_state"] == STATE_OFFLINE
    assert "battery" not in data


def test_k2_listener_ignores_poll_records():
    hub = K2Hub("192.0.2.1", "ST_1234567890")
    device = parse_status_record(K2_RECORD)
    updates = []
    remove = hub.add_listener(lambda device_id, data: updates.append(device_id))

    for source in UpdateSource:
        for callback in hub.gateway._callbacks:
            callback(device.sub_id, device, source)
    remove()

    assert updates == [device.sub_id] * (len(UpdateSource) - 1)
    assert not hub.gateway._callbacks


async def test_k2_listener_gets_status_records_nobody_asked_for(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SYNC_RETRY_AFTER", 0.01)
    monkeypatch.setattr(gateway_mod, "_SYNC_COLLECT_SECONDS", 0.05)
    hub = K2Hub("192.0.2.1", "ST_1234567890")
    hub.gateway._send = lambda message: None
    hub.gateway._activated = True
    hub.gateway.sync_device_names = AsyncMock(return_value={})
    updates = []
    hub.add_listener(lambda device_id, data: updates.append(device_id))
    frame = {"msg": {"CMD_CODE": 55, "data_str1": K2_RECORD, "data_str2": ""}}

    hub.gateway._on_sync_response(frame)
    assert updates == [1]

    # The records that answer a sync are returned by it
    sync = asyncio.ensure_future(hub.gateway.sync_devices())
    await asyncio.sleep(0)
    hub.gateway._on_sync_response(frame)
    assert list(await sync) == [1]
    assert updates == [1]

    # Nobody gets what a cancelled sync asked for, so report it
    sync = asyncio.ensure_future(hub.gateway.sync_devices())
    await asyncio.sleep(0)
    sync.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sync
    hub.gateway._on_sync_response(frame)
    assert updates == [1, 1]


async def test_k2_listener_gets_late_records_while_a_new_sync_waits(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SYNC_RETRY_AFTER", 0.01)
    monkeypatch.setattr(gateway_mod, "_SYNC_COLLECT_SECONDS", 0.05)
    hub = K2Hub("192.0.2.1", "ST_1234567890")
    hub.gateway._send = lambda message: None
    hub.gateway._activated = True
    updates = []
    hub.add_listener(lambda device_id, data: updates.append(device_id))

    first = asyncio.ensure_future(hub.gateway.sync_devices())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.ensure_future(hub.gateway.sync_devices())
    await asyncio.sleep(0.01)
    # The second sync has not asked yet, so it will not return these records
    hub.gateway._on_sync_response(
        {"msg": {"CMD_CODE": 55, "data_str1": K2_RECORD, "data_str2": ""}}
    )

    assert updates == [1]
    second.cancel()
