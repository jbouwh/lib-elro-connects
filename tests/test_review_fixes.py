"""Regression tests for concurrency, caching and decoding."""

import asyncio
import dataclasses
import gc
import json
import socket
import weakref
from unittest.mock import AsyncMock

import pytest

from elro.k1.hub import K1Hub
from elro.k2 import gateway as gateway_mod
from elro.k2 import transport as transport_mod
from elro.k2.gateway import K2Gateway
from elro.k2.hub import device_data
from elro.k2.models import AlarmState
from elro.k2.parser import parse_status_record, parse_sub_device_info_response
from elro.k2.protocol import decrypt_message, encrypt_message
from elro.utils import decode_name

# sub 1, smoke alarm, clear
SMOKE = "0100134057AA55"


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, payload, _addr):
        self.sent.append(decrypt_message(payload)[1])

    def close(self):
        pass


def make_gateway():
    gateway = K2Gateway("192.0.2.1", "ST_1234567890")
    gateway._transport = FakeTransport()
    return gateway


def frame(code, data_str1, data_str2=""):
    return {"msg": {"CMD_CODE": code, "data_str1": data_str1, "data_str2": data_str2}}


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SYNC_RETRY_AFTER", 0.01)
    monkeypatch.setattr(gateway_mod, "_SYNC_COLLECT_SECONDS", 0.05)


async def test_sync_keeps_an_alarm_pushed_during_name_collection(fast):
    gateway = make_gateway()

    async def names():
        gateway._on_push_update(frame(19, "00010013", "04575500"))
        return {1: "Kitchen"}

    gateway.sync_device_names = names
    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_sync_response(frame(55, SMOKE))

    device = (await task)[1]
    assert device.alarm_state is AlarmState.ALARM
    assert device.nickname == "Kitchen"


async def test_overlapping_syncs_both_get_the_devices(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})

    def reply(payload, _addr):
        asyncio.get_running_loop().call_later(
            0.02, gateway._on_sync_response, frame(55, SMOKE)
        )

    gateway._transport.sendto = reply
    first, second = await asyncio.gather(gateway.sync_devices(), gateway.sync_devices())
    assert list(first) == list(second) == [1]


def test_reused_slot_does_not_inherit_from_another_device_type():
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    gateway._devices[1] = dataclasses.replace(gateway._devices[1], nickname="Kitchen")
    gateway._on_sync_response(frame(55, "0100044057AA55"))
    assert gateway.devices[1].nickname is None


def test_sub_device_info_keeps_the_name():
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    gateway._devices[1] = dataclasses.replace(gateway._devices[1], nickname="Kitchen")
    gateway._on_sub_device_info(frame(66, "00010013", "045755"))
    assert gateway.devices[1].nickname == "Kitchen"


async def test_device_joining_before_the_ack_is_reported():
    gateway = make_gateway()
    task = asyncio.ensure_future(gateway.pair_new_device(timeout=1))
    await asyncio.sleep(0)
    gateway._on_add_sub_device(frame(62, "0004001301"))
    gateway._on_ack(frame(11, "000200000", "OK"))
    assert (await task).device.sub_id == 4


async def test_cancel_before_the_ack_closes_the_window():
    gateway = make_gateway()
    task = asyncio.ensure_future(gateway.pair_new_device())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [f["msg"]["CMD_CODE"] for f in gateway._transport.sent] == [2, 7]


def test_thermostat_is_decoded_from_a_sync_record():
    device = parse_status_record("01" + "0215" + "4" + "0" + "57" + "54" + "52")
    assert device.temperature_setpoint == 20.0
    assert device.valve_open is True
    assert device.temperature_c == 20.0


@pytest.mark.parametrize(
    ("code", "device_type"),
    [("0005", "FIRE_ALARM"), ("0109", "PIR_CHECK"), ("0214", "SOCKET")],
)
def test_k2_type_codes(code, device_type):
    record = "01" + code + "4057AA55"
    assert device_data(parse_status_record(record))["device_type"] == device_type


def test_temperature_checker_reports_readings():
    data = device_data(parse_status_record("01" + "0102" + "4057" + "1532"))
    assert (data["temperature"], data["humidity"]) == (21, 50)


def test_braces_inside_strings_do_not_truncate_a_frame():
    message = {"action": "NODE_SEND", "msg": {"data_str1": "Office}}WiFi"}}
    assert decrypt_message(encrypt_message(json.dumps(message) + "noise"))[1] == message


@pytest.mark.parametrize(
    ("padded", "name"), [("@@@Kitchen@Home$", "Kitchen@Home"), ("@@@Hall$", "Hall")]
)
def test_only_the_padding_is_stripped_from_names(padded, name):
    assert decode_name(padded.encode("gbk").hex()) == name


async def test_k1_names_of_unreported_devices_are_ignored():
    hub = K1Hub("192.0.2.1", "ST_1234567890ab")
    hub.api.async_process_command = AsyncMock(
        side_effect=[{1: {"device_type": "CO_ALARM"}}, {1: {"name": "a"}, 2: {"name": "b"}}]
    )
    assert await hub.get_devices() == {1: {"device_type": "CO_ALARM", "name": "a"}}


async def test_port_is_exclusive_and_can_be_reopened(monkeypatch):
    monkeypatch.setattr(transport_mod, "UDP_PORT", 0)
    first = transport_mod._SharedSocket()
    await first.acquire()
    port = first._transport.get_extra_info("sockname")[1]
    monkeypatch.setattr(transport_mod, "UDP_PORT", port)
    with pytest.raises(OSError):
        await transport_mod._SharedSocket().acquire()
    first.release()
    await first.acquire()
    first.release()


async def test_cancelled_connect_releases_the_socket(monkeypatch):
    handle = FakeTransport()
    closed = []
    handle.close = lambda: closed.append(True)
    monkeypatch.setattr(gateway_mod, "open_transport", AsyncMock(return_value=handle))
    gateway = K2Gateway("192.0.2.1", "ST_1234567890")
    task = asyncio.ensure_future(gateway.connect())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True]


async def test_cancelled_reconnect_does_not_block_the_port(monkeypatch):
    monkeypatch.setattr(transport_mod, "UDP_PORT", 0)
    shared = transport_mod._SharedSocket()
    # The previous transport has not released the port yet
    closed = shared._closed = asyncio.get_running_loop().create_future()
    task = asyncio.ensure_future(shared.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not closed.cancelled()
    closed.set_result(None)
    await shared.acquire()
    shared.release()


def _named_gateway():
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    gateway._devices[1] = dataclasses.replace(gateway._devices[1], nickname="Old")
    return gateway


@pytest.mark.parametrize(("complete", "nickname"), [(True, None), (False, "Old")])
async def test_removed_name_is_cleared_after_a_complete_batch(complete, nickname):
    gateway = _named_gateway()
    gateway._collect_names = AsyncMock(return_value=complete)
    assert await gateway.sync_device_names() == {}
    assert gateway.devices[1].nickname == nickname


async def test_name_is_not_given_to_a_device_that_took_the_slot(fast):
    gateway = make_gateway()

    async def names():
        gateway._on_sync_response(frame(55, "0100044057AA55"))
        return {1: "Kitchen"}

    gateway.sync_device_names = names
    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_sync_response(frame(55, SMOKE))

    assert (await task)[1].nickname is None


async def test_joined_device_is_returned_when_the_ack_is_lost(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_ACK_TIMEOUT", 0.05)
    gateway = make_gateway()
    task = asyncio.ensure_future(gateway.pair_new_device(timeout=1))
    await asyncio.sleep(0)
    gateway._on_add_sub_device(frame(62, "0004001301"))
    assert (await task).device.sub_id == 4


async def test_cancelling_a_superseded_round_keeps_the_window_open():
    gateway = make_gateway()
    first = asyncio.ensure_future(gateway.pair_new_device())
    await asyncio.sleep(0)
    second = asyncio.ensure_future(gateway.pair_new_device())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert 7 not in [f["msg"]["CMD_CODE"] for f in gateway._transport.sent]
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second


def test_leading_whitespace_before_a_frame_is_accepted():
    assert decrypt_message(encrypt_message(' \r\n{"action":"x"}'))[1] == {"action": "x"}


async def test_cancelled_connect_keeps_the_new_connection(monkeypatch):
    handles = []

    async def open_transport(_name, _listener):
        handles.append(FakeTransport())
        return handles[-1]

    monkeypatch.setattr(gateway_mod, "open_transport", open_transport)
    gateway = K2Gateway("192.0.2.1", "ST_1234567890")
    gateway.activate = AsyncMock(side_effect=asyncio.Event().wait)
    first = asyncio.ensure_future(gateway.connect())
    await asyncio.sleep(0)
    await gateway.disconnect()
    gateway.activate = AsyncMock(return_value=True)
    await gateway.connect()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert gateway._transport is handles[1]


def test_short_thermostat_status_keeps_the_temperature():
    record = "01" + "0215" + "4" + "0" + "57" + "54" + "52"
    existing = parse_status_record(record)

    device = parse_sub_device_info_response(
        frame(66, "00010215", "045754"), existing
    )

    assert existing.temperature_c is not None
    assert device.temperature_c == existing.temperature_c


def test_close_without_a_running_loop(monkeypatch):
    monkeypatch.setattr(transport_mod, "UDP_PORT", 0)
    loop = asyncio.new_event_loop()
    try:

        async def open_sniffer():
            handle = await transport_mod.open_sniffer(lambda *_: None)
            sock = handle._shared._transport.get_extra_info("sockname")
            return handle, sock[1]

        handle, port = loop.run_until_complete(open_sniffer())
        handle.close()
        loop.run_until_complete(asyncio.sleep(0))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("0.0.0.0", port))
    finally:
        loop.close()


@pytest.mark.parametrize(
    ("push", "attribute", "value"),
    [
        (frame(19, "00010018", "0801F4"), "co2_ppm", 500),
        (frame(19, "00010018", "04575500"), "alarm_state", AlarmState.ALARM),
    ],
)
async def test_query_response_keeps_a_newer_push(push, attribute, value):
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, "0100184057AA55"))
    task = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_push_update(push)
    gateway._on_sub_device_info(
        frame(66, "00010018", "0457AA0000D2040037080190000000")
    )

    assert getattr(await task, attribute) == value
    assert getattr(gateway.devices[1], attribute) == value


def test_zero_reading_of_a_temperature_sensor_is_not_a_deleted_slot():
    device = parse_status_record("01" + "0102" + "4" + "0" + "57" + "0000")

    data = device_data(device)
    assert (data["temperature"], data["humidity"]) == (0, 0)
    # A slot without a battery level is empty
    assert parse_status_record("01" + "0102" + "0" + "0" + "00" + "0000") is None


# sub 1, smoke alarm, clear and alarm
CLEAR_STATUS = "0457AA00"
ALARM_STATUS = "04575500"
SMOKE_ALARMING = "01001340575500"


async def test_older_sync_response_keeps_a_push(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway._on_sync_response(frame(55, SMOKE))
    notified = []
    gateway.add_update_callback(lambda _id, device, _source: notified.append(device))

    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))
    gateway._on_sync_response(frame(55, SMOKE))

    assert (await task)[1].alarm_state is AlarmState.ALARM
    assert notified[-1].alarm_state is AlarmState.ALARM


@pytest.mark.parametrize("reply", ["045755", "0457AA"])
async def test_query_response_does_not_undo_a_newer_sync(fast, reply):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway._on_sync_response(frame(55, SMOKE))

    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_push_update(frame(19, "00010013", CLEAR_STATUS))
    sync = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_sync_response(frame(55, SMOKE_ALARMING))
    gateway._on_sub_device_info(frame(66, "00010013", reply))

    assert (await query).alarm_state is AlarmState.ALARM
    assert (await sync)[1].alarm_state is AlarmState.ALARM


async def test_query_response_for_a_replaced_slot_is_ignored(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.05)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_push_update(frame(19, "00010013", CLEAR_STATUS))
    # A water alarm takes the slot
    gateway._on_add_sub_device(frame(62, "0001000401"))
    gateway._on_sub_device_info(frame(66, "00010013", "045755"))

    assert await query is None
    assert gateway.devices[1].device_type == "004"
    assert gateway.devices[1].alarm_state is AlarmState.CLEAR


async def test_one_query_at_a_time_per_slot():
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, "0100184057AA55"))
    first = asyncio.ensure_future(gateway.get_sub_device_info(1))
    second = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    assert len(gateway._transport.sent) == 1

    gateway._on_push_update(frame(19, "00010018", "0801F4"))
    old_reply = frame(66, "00010018", "0457AA0000D2040037080190000000")
    gateway._on_sub_device_info(old_reply)
    assert (await first).co2_ppm == 500
    await asyncio.sleep(0)
    assert len(gateway._transport.sent) == 2

    gateway._on_sub_device_info(old_reply)
    # The second query was sent after the push, its response is newer
    assert (await second).co2_ppm == 400


def test_loop_closed_right_after_close_is_not_kept(monkeypatch):
    monkeypatch.setattr(transport_mod, "UDP_PORT", 0)
    loop = asyncio.new_event_loop()
    handle = loop.run_until_complete(transport_mod.open_sniffer(lambda *_: None))
    handle.close()
    loop.close()

    reference = weakref.ref(loop)
    del loop, handle
    gc.collect()

    assert reference() is None


async def test_broadcast_after_the_collection_is_news(fast):
    gateway = make_gateway()

    async def names():
        gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))
        gateway._on_sync_response(frame(55, SMOKE))
        return {}

    gateway.sync_device_names = names
    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_sync_response(frame(55, SMOKE))

    assert (await task)[1].alarm_state is AlarmState.CLEAR


async def test_short_reply_does_not_make_the_temperature_newer(fast, monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    old, new = "01021540575452", "01021540575456"
    expected = parse_status_record(new).temperature_c
    assert expected != parse_status_record(old).temperature_c
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway._on_sync_response(frame(55, old))

    sync = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(frame(66, "00010215", "045754"))
    gateway._on_sync_response(frame(55, new))

    await query
    assert (await sync)[1].temperature_c == expected


async def test_reply_about_another_type_does_not_complete_the_query(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    # A water alarm takes the slot, and alarms
    gateway._on_add_sub_device(frame(62, "0001000401"))
    gateway._on_push_update(frame(19, "00010004", ALARM_STATUS))

    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 1)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    # The reply to the first query, about the smoke alarm that is gone
    gateway._on_sub_device_info(frame(66, "00010013", "0457AA"))
    await asyncio.sleep(0.01)
    assert not query.done()
    assert gateway.devices[1].alarm_state is AlarmState.ALARM

    gateway._on_sub_device_info(frame(66, "00010004", "045755"))
    assert (await query).device_type == "004"


async def test_older_sync_record_cannot_change_the_type(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway._on_sync_response(frame(55, SMOKE))

    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))
    gateway._on_sync_response(frame(55, "0100044057AA55"))

    device = (await task)[1]
    assert device.device_type == "013"
    assert device.alarm_state is AlarmState.ALARM


async def test_name_is_not_given_to_a_same_type_device_that_joined(fast):
    gateway = make_gateway()

    async def names():
        gateway._on_add_sub_device(frame(62, "0001001301"))
        return {1: "Kitchen"}

    gateway.sync_device_names = names
    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_sync_response(frame(55, SMOKE))

    assert (await task)[1].nickname is None


async def test_only_co2_detectors_are_queried(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway.get_sub_device_info = AsyncMock(return_value=None)

    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    for record in ("01001840" "57AA55", "02010240" "571532", "03021540" "575452"):
        gateway._on_sync_response(frame(55, record))
    await task

    gateway.get_sub_device_info.assert_awaited_once_with(1)


async def test_reply_from_before_a_rejoin_keeps_a_push(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    # The same kind of device takes the slot, and alarms
    gateway._on_add_sub_device(frame(62, "0001001301"))
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))

    gateway._on_sub_device_info(frame(66, "00010013", "0457AA"))

    assert gateway.devices[1].alarm_state is AlarmState.ALARM


async def test_lost_reply_does_not_age_the_next_one(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_REPLY_WINDOW", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, "0100184057AA55"))
    assert await gateway.get_sub_device_info(1) is None
    gateway._on_push_update(frame(19, "00010018", "0801F4"))
    await asyncio.sleep(0.02)

    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 1)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(
        frame(66, "00010018", "0457AA0000D2040037080190000000")
    )

    assert (await query).co2_ppm == 400


async def test_dropped_reply_of_another_type_uses_up_its_query(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    gateway._on_add_sub_device(frame(62, "0001000401"))
    # The late reply about the smoke alarm that is gone
    gateway._on_sub_device_info(frame(66, "00010013", "0457AA"))

    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 1)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(frame(66, "00010004", "045755"))

    assert (await query).alarm_state is AlarmState.ALARM


async def test_reply_from_before_a_rejoin_does_not_complete_the_query(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    gateway._on_add_sub_device(frame(62, "0001001301"))

    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 1)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(frame(66, "00010013", "0457AA"))
    await asyncio.sleep(0.01)
    assert not query.done()

    gateway._on_sub_device_info(frame(66, "00010013", "045755"))
    assert (await query).alarm_state is AlarmState.ALARM


@pytest.mark.parametrize("data_str1", ["00010018", "0001"])
async def test_measurement_push_does_not_confirm_an_inherited_type(fast, data_str1):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway.get_sub_device_info = AsyncMock(return_value=None)
    gateway._on_sync_response(frame(55, SMOKE))

    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    # A CO2 detector took the slot, its join was missed
    gateway._on_push_update(frame(19, data_str1, "0801F4"))
    gateway._on_sync_response(frame(55, "0100184057AA55"))

    assert (await task)[1].device_type == "018"


async def test_lost_reply_about_the_replaced_device_is_skipped(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_REPLY_WINDOW", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    gateway._on_add_sub_device(frame(62, "0001000401"))
    await asyncio.sleep(0.02)

    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 1)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(frame(66, "00010004", "045755"))

    assert (await query).alarm_state is AlarmState.ALARM


async def test_records_of_a_cancelled_sync_stay_old_for_a_while(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway._on_sync_response(frame(55, SMOKE))

    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))

    gateway._on_sync_response(frame(55, SMOKE))
    assert gateway.devices[1].alarm_state is AlarmState.ALARM

    # Later records are broadcasts again, which are news
    await asyncio.sleep(0.1)
    gateway._on_sync_response(frame(55, SMOKE))
    assert gateway.devices[1].alarm_state is AlarmState.CLEAR


async def test_next_query_waits_for_the_reply_to_the_last_one(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))

    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 1)
    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0.02)
    # Not sent yet, the two replies could not be told apart
    assert len(gateway._transport.sent) == 1

    # The late reply to the first query, sent before the alarm
    gateway._on_sub_device_info(frame(66, "00010013", "0457AA"))
    assert gateway.devices[1].alarm_state is AlarmState.ALARM
    await asyncio.sleep(0.01)
    assert len(gateway._transport.sent) == 2

    gateway._on_sub_device_info(frame(66, "00010013", "045755"))
    assert (await query).alarm_state is AlarmState.ALARM


def numbered(msg_id, data_str1, data_str2):
    reply = frame(66, data_str1, data_str2)
    reply["msg"]["msg_ID"] = msg_id
    return reply


async def test_next_sync_waits_for_the_records_of_a_cancelled_one(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway._on_sync_response(frame(55, SMOKE))

    first = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))

    second = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0.01)
    assert len(gateway._transport.sent) == 1
    gateway._on_sync_response(frame(55, SMOKE))
    assert gateway.devices[1].alarm_state is AlarmState.ALARM

    await asyncio.sleep(0.06)
    gateway._on_sync_response(frame(55, SMOKE))
    assert (await second)[1].alarm_state is AlarmState.CLEAR


async def test_retransmitted_reply_does_not_answer_the_next_query():
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    first = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(numbered(7, "00010013", "0457AA"))
    await first
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))

    second = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(numbered(7, "00010013", "0457AA"))
    await asyncio.sleep(0.01)
    assert not second.done()
    assert gateway.devices[1].alarm_state is AlarmState.ALARM

    gateway._on_sub_device_info(numbered(8, "00010013", "045755"))
    assert (await second).alarm_state is AlarmState.ALARM


async def test_reply_about_another_type_leaves_the_query_open(monkeypatch):
    monkeypatch.setattr(gateway_mod, "_SUB_INFO_TIMEOUT", 0.01)
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    assert await gateway.get_sub_device_info(1) is None
    gateway._on_sub_device_info(frame(66, "00010004", "0457AA"))

    query = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0.02)
    # Still waiting for the reply to the first query
    assert len(gateway._transport.sent) == 1
    query.cancel()


async def test_older_retransmitted_reply_is_recognised():
    gateway = make_gateway()
    gateway._on_sync_response(frame(55, SMOKE))
    for msg_id in (7, 8):
        query = asyncio.ensure_future(gateway.get_sub_device_info(1))
        await asyncio.sleep(0)
        gateway._on_sub_device_info(numbered(msg_id, "00010013", "0457AA"))
        await query
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))

    third = asyncio.ensure_future(gateway.get_sub_device_info(1))
    await asyncio.sleep(0)
    gateway._on_sub_device_info(numbered(7, "00010013", "0457AA"))
    await asyncio.sleep(0.01)

    assert not third.done()
    assert gateway.devices[1].alarm_state is AlarmState.ALARM
    third.cancel()


async def test_late_reply_after_a_sync_retry_keeps_a_push(fast):
    gateway = make_gateway()
    gateway._activated = True
    gateway.sync_device_names = AsyncMock(return_value={})
    gateway._on_sync_response(frame(55, SMOKE))

    task = asyncio.ensure_future(gateway.sync_devices())
    await asyncio.sleep(0)
    gateway._on_push_update(frame(19, "00010013", ALARM_STATUS))
    await asyncio.sleep(0.02)
    assert len(gateway._transport.sent) == 2
    # The reply to the first request, from before the alarm
    gateway._on_sync_response(frame(55, SMOKE))

    assert (await task)[1].alarm_state is AlarmState.ALARM
