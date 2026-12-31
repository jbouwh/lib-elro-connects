"""Hubs that exchange plain JSON, such as the Siterwell GS198A-C."""

from __future__ import annotations

import asyncio
import json

import pytest

from elro.k2 import gateway as gateway_module
from elro.k2.gateway import K2Gateway
from elro.k2.protocol import (
    PLAINTEXT_MARKER,
    decode_plain_message,
    decrypt_message,
    encrypt_message,
)
from elro.k2.transport import _SharedSocket

DEVICE = "ST_0000000001"
# The reply reported in jbouwh/ha-elro-connects issue 108
REPLY = b'{"action":"NODE_ACK","devID":"ST_0000000001","msg":{"CMD_CODE":0}}\n'


def test_decode_plain_reply() -> None:
    assert decode_plain_message(REPLY)["devID"] == DEVICE


def test_obfuscated_frames_are_not_plain() -> None:
    assert decode_plain_message(encrypt_message('{"action":"x"}')) is None
    assert decode_plain_message(b"{garbage") is None


def test_socket_marks_plain_frames_only() -> None:
    socket = _SharedSocket()
    received: list[dict] = []
    socket.register(DEVICE, lambda obj, ip: received.append(obj))
    socket.datagram_received(REPLY, ("192.0.2.1", 1025))
    socket.datagram_received(encrypt_message(REPLY.decode()), ("192.0.2.1", 1025))
    assert received[0][PLAINTEXT_MARKER] is True
    assert PLAINTEXT_MARKER not in received[1]


async def test_activation_falls_back_to_plain_json(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_ACTIVATION_TIMEOUT", 0.01)
    gateway = K2Gateway("192.0.2.1", DEVICE)
    sent: list[bytes] = []

    class PlainHub:
        def sendto(self, payload: bytes, addr: tuple[str, int]) -> None:
            sent.append(payload)
            obj = decode_plain_message(payload)
            if obj is not None and obj["action"] == "IOT_KEY?":
                reply = json.loads(REPLY) | {PLAINTEXT_MARKER: True}
                gateway._on_message(reply, "192.0.2.1")

        def close(self) -> None:
            pass

    gateway._transport = PlainHub()
    assert await gateway.activate()
    assert gateway.plaintext
    assert decrypt_message(sent[0])[1]["action"] == "IOT_KEY?"

    gateway.send_device_action(1, "50000000")
    assert decode_plain_message(sent[-1])["msg"]["CMD_CODE"] == 1


@pytest.mark.parametrize("plaintext", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
async def test_activation_keeps_the_framing_of_other_commands(
    monkeypatch, plaintext: bool, cancel: bool
) -> None:
    """A command, like silencing an alarm, can be sent while it tries another."""
    monkeypatch.setattr(gateway_module, "_ACTIVATION_TIMEOUT", 0.05)
    gateway = K2Gateway("192.0.2.1", DEVICE)
    gateway._plaintext = plaintext
    sent: list[bytes] = []
    second_attempt = asyncio.Event()

    class SilentHub:
        def sendto(self, payload: bytes, addr: tuple[str, int]) -> None:
            sent.append(payload)
            if len(sent) == 2:
                second_attempt.set()

    gateway._transport = SilentHub()
    task = asyncio.ensure_future(gateway.activate())
    await second_attempt.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    gateway.send_device_action(1, "50000000")
    is_plain = [decode_plain_message(payload) is not None for payload in sent]
    assert is_plain == [plaintext, not plaintext, plaintext]
    if not cancel:
        assert not await task
    assert gateway.plaintext is plaintext
