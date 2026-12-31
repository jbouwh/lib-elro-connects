"""Tests for a K2 hub that lost its socket, on local UDP ports."""

import asyncio
import contextlib
import json

import pytest
import pytest_asyncio

from elro.hub import HubConnectionError, HubError, InvalidNameError, UnsupportedError
from elro.k2 import gateway as gateway_mod, transport as transport_mod
from elro.k2.hub import K2Hub
from elro.k2.protocol import decrypt_message, encrypt_message
from examples.socket_demo import K2Demo

HUB_ID = "ST_1234567890"
OTHER_ID = "ST_0987654321"
SILENCE = "50000000"


class FakeK2(asyncio.DatagramProtocol):
    """A K2 with one smoke alarm."""

    def __init__(self):
        self.silent = False
        # Called when the hub is activated
        self.on_ping = None
        self.actions = asyncio.Queue()
        self.renames = asyncio.Queue()
        self.names = {}
        self.pings = 0

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        request = decrypt_message(data)[1]
        if request is None or self.silent:
            return
        if request["action"] == "IOT_KEY?":
            if request["devID"] == OTHER_ID:
                self.reply(addr, "NODE_ACK", OTHER_ID, CMD_CODE=0)
                return
            self.pings += 1
            if self.on_ping:
                self.on_ping(addr)
            self.reply(addr, "NODE_ACK", CMD_CODE=0)
            return
        message = request["msg"]
        if message["CMD_CODE"] == 1:
            self.actions.put_nowait(message["rev_str2"])
        elif message["CMD_CODE"] == 54:
            self.reply(addr, CMD_CODE=55, data_str1="0100134064AAFF", data_str2="")
        elif message["CMD_CODE"] == 5:
            assert message["rev_str3"] == ""
            # Stored without the CRC, which is not in the answer to 24
            self.names[message["rev_str1"]] = message["rev_str2"][:32]
            self.renames.put_nowait((message["rev_str1"], message["rev_str2"]))
        elif message["CMD_CODE"] == 24:
            for device_id, name in self.names.items():
                self.reply(addr, CMD_CODE=17, data_str1="", data_str2=device_id + name)
            self.reply(addr, CMD_CODE=17, data_str1="", data_str2="NAME_OVER")

    def reply(self, addr, action="NODE_SEND", hub_id=HUB_ID, **message):
        reply = {"action": action, "devID": hub_id, "msg": message}
        self.transport.sendto(encrypt_message(json.dumps(reply)), addr)


@pytest_asyncio.fixture
async def k2(monkeypatch):
    """Run a K2, and let the library use free ports."""
    loop = asyncio.get_running_loop()
    transport, k2 = await loop.create_datagram_endpoint(
        FakeK2, local_addr=("127.0.0.1", 0)
    )
    monkeypatch.setattr(
        gateway_mod, "UDP_PORT", transport.get_extra_info("sockname")[1]
    )
    monkeypatch.setattr(transport_mod, "UDP_PORT", 0)
    monkeypatch.setattr(gateway_mod, "_ACTIVATION_TIMEOUT", 0.2)
    monkeypatch.setattr(gateway_mod, "_SYNC_RETRY_AFTER", 0.05)
    monkeypatch.setattr(gateway_mod, "_SYNC_COLLECT_SECONDS", 0.1)
    yield k2
    transport.close()


@pytest_asyncio.fixture
async def hub(k2):
    """Connect to the K2 and get its devices."""
    hub = K2Hub("127.0.0.1", HUB_ID)
    await hub.connect()
    assert list(await hub.get_devices()) == [1]
    yield hub
    await hub.disconnect()
    assert not transport_mod.shared_socket_is_open()


async def lose_socket():
    """Close the socket without a request of the library."""
    transport_mod._shared_socket()._transport.abort()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not transport_mod.shared_socket_is_open()


async def test_silence_after_the_socket_was_lost(k2, hub):
    await lose_socket()
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_devices_and_pushes_after_the_socket_was_lost(k2, hub):
    updates = asyncio.Queue()
    hub.add_listener(lambda device_id, data: updates.put_nowait(data["device_state"]))
    await lose_socket()
    assert list(await hub.get_devices()) == [1]
    # The hub reports an alarm to the new socket
    port = transport_mod._shared_socket()._transport.get_extra_info("sockname")[1]
    k2.reply(
        ("127.0.0.1", port), CMD_CODE=19, data_str1="00010013", data_str2="04645500"
    )
    assert await asyncio.wait_for(updates.get(), 2) == "ALARM"


async def test_concurrent_commands_connect_once(k2, hub):
    await lose_socket()
    pings = k2.pings
    await asyncio.gather(*(hub.silence_alarm(1) for _ in range(3)))
    for _ in range(3):
        assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE
    assert k2.pings == pings + 1


async def test_failed_reconnect_is_an_error_and_is_tried_again(k2, hub):
    await lose_socket()
    k2.silent = True
    with pytest.raises(HubConnectionError):
        await hub.silence_alarm(1)
    k2.silent = False
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_command_after_disconnect_does_not_connect(k2, hub):
    await hub.disconnect()
    with pytest.raises(HubConnectionError, match="Not connected"):
        await hub.silence_alarm(1)
    assert not transport_mod.shared_socket_is_open()


async def test_disconnect_while_connecting_again(k2, hub):
    await lose_socket()
    k2.silent = True
    command = asyncio.ensure_future(hub.silence_alarm(1))
    await asyncio.sleep(0.05)
    assert transport_mod.shared_socket_is_open()
    await hub.disconnect()
    k2.silent = False
    with pytest.raises(HubConnectionError):
        await command
    assert not transport_mod.shared_socket_is_open()


async def test_command_after_a_failed_update_activates_the_hub(k2, hub):
    k2.silent = True
    with pytest.raises(HubConnectionError):
        await hub.get_devices()
    # The socket is still open, but the hub would ignore the command
    with pytest.raises(HubConnectionError, match="does not respond"):
        await hub.silence_alarm(1)
    k2.silent = False
    pings = k2.pings
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE
    assert k2.pings == pings + 1


async def test_new_socket_of_another_hub(k2, hub):
    other = K2Hub("127.0.0.1", OTHER_ID)
    await other.connect()
    await lose_socket()
    await other._restore_connection()
    assert transport_mod.shared_socket_is_open()
    # The hub does not know the new socket yet
    pings = k2.pings
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE
    assert k2.pings == pings + 1
    await other.disconnect()


async def test_device_is_replaced_while_connecting_again(k2, hub):
    await lose_socket()
    # A report of another type of device in the same slot, just before the reply
    k2.on_ping = lambda addr: k2.reply(
        addr, CMD_CODE=19, data_str1="00010018", data_str2="0464AA00"
    )
    await hub.silence_alarm(1)
    assert hub.gateway.devices[1].profile.mute_action == "02500000"
    assert await asyncio.wait_for(k2.actions.get(), 2) == "02500000"


def after_activation(hub, action):
    """Run an action between the reply to an activation and its result."""
    activate = hub.gateway.activate

    async def activate_and_act():
        result = await activate()
        hub.gateway.activate = activate
        await action()
        return result

    hub.gateway.activate = activate_and_act


async def test_disconnect_right_after_the_activation(k2, hub):
    await hub.disconnect()
    after_activation(hub, hub.disconnect)
    with pytest.raises(HubConnectionError, match="Disconnected while connecting"):
        await hub.connect()
    with pytest.raises(HubConnectionError, match="Not connected"):
        await hub.silence_alarm(1)
    assert not transport_mod.shared_socket_is_open()


@pytest.mark.parametrize("reconnect", [False, True])
@pytest.mark.parametrize("lost", [False, True])
async def test_connection_closed_right_before_a_command(k2, hub, reconnect, lost):
    if reconnect:
        await lose_socket()
    else:
        k2.silent = True
        with pytest.raises(HubConnectionError):
            await hub.get_devices()
        k2.silent = False
    after_activation(hub, lose_socket if lost else hub.disconnect)
    with pytest.raises(HubConnectionError, match=r"closed|Disconnected"):
        await hub.silence_alarm(1)
    if lost:
        await hub.silence_alarm(1)
        assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_connect_after_disconnect_during_a_connect(k2, hub):
    await hub.disconnect()
    k2.silent = True
    first = asyncio.ensure_future(hub.connect())
    await asyncio.sleep(0.05)
    await hub.disconnect()
    second = asyncio.ensure_future(hub.connect())
    await asyncio.sleep(0.05)
    k2.silent = False
    with pytest.raises(HubConnectionError):
        await first
    await second
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_command_after_a_cancelled_activation(k2, hub):
    k2.silent = True
    update = asyncio.ensure_future(hub.get_devices())
    await asyncio.sleep(0.05)
    update.cancel()
    with pytest.raises(asyncio.CancelledError):
        await update
    with pytest.raises(HubConnectionError, match="does not respond"):
        await hub.silence_alarm(1)
    k2.silent = False
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_connect_again_during_an_update(k2, hub):
    k2.silent = True
    update = asyncio.ensure_future(hub.get_devices())
    await asyncio.sleep(0.05)
    connect = asyncio.ensure_future(hub.connect())
    await asyncio.sleep(0.05)
    # Answers the next ping
    k2.silent = False
    await connect
    assert list(await update) == [1]
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_send_code(k2, hub):
    # Also to an unknown device, and after the socket was lost
    await hub.send_code(9, "0101")
    assert await asyncio.wait_for(k2.actions.get(), 2) == "01010000"
    await lose_socket()
    await hub.send_code(1, "BB000000")
    assert await asyncio.wait_for(k2.actions.get(), 2) == "BB000000"
    for code in ("", "xx", "010100000"):
        with pytest.raises(ValueError, match="hex digits"):
            await hub.send_code(1, code)
    for device_id in (-1, 0x10000):
        with pytest.raises(ValueError, match="two bytes"):
            await hub.send_code(device_id, "0101")
    await hub.disconnect()
    with pytest.raises(HubConnectionError):
        await hub.send_code(1, "0101")


async def test_set_name(k2, hub):
    assert await hub.get_names() == {}
    await hub.set_name(1, "Kitchen")
    assert await asyncio.wait_for(k2.renames.get(), 2) == (
        "0001",
        "40404040404040404b69746368656e2493AE",
    )
    assert await hub.get_names() == {1: "Kitchen"}
    assert (await hub.get_devices())[1]["name"] == "Kitchen"
    await lose_socket()
    await hub.set_name(1, "Hall")
    await asyncio.wait_for(k2.renames.get(), 2)
    await lose_socket()
    assert await hub.get_names() == {1: "Hall"}


async def test_set_name_sends_nothing_after_an_error(k2, hub):
    pings = k2.pings
    # A name that is not allowed is refused before connecting again
    await lose_socket()
    for name in ("", "a name that is too long", "\xe9" * 8, "a$b", "\U0001f525"):
        with pytest.raises(InvalidNameError, match="The name") as error:
            await hub.set_name(1, name)
        # A program that only handles a HubError also handles this one
        assert isinstance(error.value, HubError)
    assert k2.pings == pings
    with pytest.raises(UnsupportedError, match="Unknown device 9"):
        await hub.set_name(9, "Kitchen")
    # The hub handles the messages in order
    await hub.get_names()
    assert k2.renames.empty()
    await hub.disconnect()
    with pytest.raises(HubConnectionError):
        await hub.set_name(1, "Kitchen")
    with pytest.raises(HubConnectionError):
        await hub.get_names()


async def test_push_after_a_rename_has_the_new_name(k2, hub):
    pushed = asyncio.Queue()
    hub.add_listener(lambda device_id, data: pushed.put_nowait((device_id, data)))
    await hub.set_name(1, "Kitchen")
    await asyncio.wait_for(k2.renames.get(), 2)
    await hub.get_names()
    k2.on_ping = lambda addr: k2.reply(
        addr, CMD_CODE=19, data_str1="00010013", data_str2="0464BB00"
    )
    await hub.gateway.activate()
    device_id, data = await asyncio.wait_for(pushed.get(), 2)
    assert (device_id, data["name"]) == (1, "Kitchen")


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("waiting", [False, True])
async def test_connection_closed_while_reading_the_names(
    k2, hub, monkeypatch, lost, waiting
):
    monkeypatch.setattr(gateway_mod, "_NAME_IDLE_SECONDS", 0.1)
    k2.silent = True
    # Another request for the names is busy, or none
    async with hub.gateway._name_lock if waiting else contextlib.nullcontext():
        names = asyncio.ensure_future(hub.get_names())
        await asyncio.sleep(0.05)
        await (lose_socket if lost else hub.disconnect)()
    with pytest.raises(HubConnectionError, match="closed"):
        await names


@pytest.mark.parametrize(
    ("stored", "name"),
    [
        # The hub ignores the command
        ("404040404040404040404048616c6c24", "Hall"),
        # It stores something else: with the CRC, without an end, or no hex
        ("40404040404040404b69746368656e2493AE", None),
        ("40404040404040404040404040404040", None),
        ("not a name in hex, but 32 digits", None),
    ],
)
async def test_devices_after_a_failed_rename(k2, hub, stored, name):
    await hub.set_name(1, "Kitchen")
    await asyncio.wait_for(k2.renames.get(), 2)
    k2.names["0001"] = stored
    device = (await hub.get_devices())[1]
    assert device["device_state"] == "NORMAL"
    assert device.get("name") == name
    await hub.silence_alarm(1)
    assert await asyncio.wait_for(k2.actions.get(), 2) == SILENCE


async def test_socket_demo(k2, monkeypatch, capsys):
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay: sleep(min(delay, 0.2)))
    demo = K2Demo("127.0.0.1", HUB_ID)
    await demo.async_test_socket(1, "0101")
    assert await asyncio.wait_for(k2.actions.get(), 2) == "01010000"
    output = capsys.readouterr().out
    assert "Send command 0101 to device with ID: 1" in output
    assert "1 (None): status=NORMAL data=0464AAFF" in output
    assert not transport_mod.shared_socket_is_open()
