# Based on https://github.com/ldebruijn/elro-connects-k2-protocol (Apache-2.0),
# modified for lib-elro-connects. See elro/k2/NOTICE.
"""Async K2 gateway client.

Shares one process-wide UDP socket on port 1025 with every other gateway
(see ``transport.py``, which explains why it has to be shared).  Frames
addressed to this gateway's ``devID`` arrive at ``_on_message``, where they are
routed by (action, CMD_CODE, payload shape) — never by device type — matching
how the official Android app's ``ReceiveHandler`` works.

## CMD_CODE 19 push routing

Every sub-device sends unsolicited status updates via CMD_CODE 19, but
there are two distinct payload shapes:

  • 8-char ``data_str2`` — the universal alarm/status format used by all
    alarm and sensor devices (smoke, CO, gas, heat, water, PIR, door, socket,
    button, …).  Routed to ``_on_push_update`` → ``parse_push_update``.

  • 6-char ``data_str2`` — used exclusively by the CO2/temp/humidity detector
    (type "018").  It carries one measurement at a time, tagged with a 2-char
    prefix, and cannot be decoded into a full ``SubDevice`` without merging
    with existing cached state.  Routed to ``_on_co2_th_push`` →
    ``decode_co2_th_measurement``.

This split is confirmed in ``ReceiveHandler.uploadDeviceStatus``,
which dispatches on ``len(data_str2)`` before doing anything else.

## Alarm frames

An alarm can also arrive in a frame with an ``alarmMessage`` and no CMD_CODE.
``_on_alarm_message`` handles its status like that of an 8-char CMD_CODE 19 push.

## CMD_CODE 55/56 sync routing

All device types use the same 14-char record layout in sync responses, so
``parse_sync_response`` handles them uniformly.  After the sync, any device
whose profile includes CO2/TH capabilities is queried individually via
CMD_CODE 16 → 66 (``get_sub_device_info``) because the 14-char record only
carries signal + battery, not measurement values.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import dataclasses
import itertools
import logging
import time
from typing import Any

from elro.k2.models import GatewayInfo, PairingResult, SubDevice, UpdateSource
from elro.k2.parser import (
    decode_co2_th_measurement,
    decode_device_name,
    normalize_type,
    parse_add_sub_device,
    parse_alarm_message,
    parse_gateway_info,
    parse_push_update,
    parse_sub_device_info_response,
    parse_sync_response,
)
from elro.k2.protocol import (
    PLAINTEXT_MARKER,
    UDP_PORT,
    build_ack,
    build_activation,
    build_app_send,
    build_discovery,
    device_name_code,
    encode_message,
    timezone_offset_code,
)
from elro.k2.transport import K2Transport, open_sniffer, open_transport
from elro.utils import hide_hub_id

_LOGGER = logging.getLogger(__name__)

UpdateCallback = Callable[[int, SubDevice, UpdateSource], None]

# Optional SubDevice fields hold state that arrives out-of-band from the frames
# that rebuild the device: CO2/TH measurements arrive one per 6-char CMD_CODE 19
# push, thermostat detail rides its own push, and nicknames come from
# CMD_CODE 24 → 17.  Neither a 14-char CMD_CODE 55 sync record nor an 8-char
# status push carries any of them, so rebuilding a device from those frames
# alone would discard everything accumulated so far and entities would flip to
# "unknown" until the next measurement push.  Deriving the list from the
# dataclass means new optional fields become sticky automatically.
_STICKY_FIELDS: tuple[str, ...] = tuple(
    f.name for f in dataclasses.fields(SubDevice) if f.default is None
)


def _carry_forward(existing: SubDevice | None, incoming: SubDevice) -> SubDevice:
    """Return ``incoming`` with out-of-band fields it did not carry restored.

    A field is only inherited when the incoming frame left it unset, so a frame
    that genuinely reports a new value always wins.
    """
    if existing is None or existing.device_type != incoming.device_type:
        # A slot can be reused by another kind of device
        return incoming
    retained = {
        name: value
        for name in _STICKY_FIELDS
        if getattr(incoming, name) is None
        and (value := getattr(existing, name)) is not None
    }
    return dataclasses.replace(incoming, **retained) if retained else incoming


# How long to collect CMD_CODE 55/56 packets before declaring sync complete.
_SYNC_COLLECT_SECONDS: float = 3.0
# Length of a well-formed CMD_CODE 17 name record: 2-byte sub_id plus a
# 16-byte GBK name field, hex-encoded.  Kept here rather than inlined so the
# diagnostic in _on_device_name and the parser agree on what "expected" means.
_NAME_RECORD_LEN: int = 36

# Name sync is bounded by silence, not by a total budget.  The hub answers
# CMD_CODE 24 with one CMD_CODE 17 frame per sub-device at its own pace,
# terminated by NAME_OVER, and nothing the client does speeds that up -- an A/B
# run against the reference hub found no difference between ACKing each frame
# with the acked code and with the app's fixed "11".  A fixed overall budget
# therefore has to grow with the size of the device table, and silently
# truncates the tail of the batch when it does not.  Waiting for a gap in the
# stream instead makes the cost independent of device count.
#
# How long the hub may stay silent before name sync is considered finished.
_NAME_IDLE_SECONDS: float = 2.0
# Absolute cap on one name sync, so a hub that streams forever still returns.
_NAME_MAX_SECONDS: float = 30.0
# How many times to ask for names.  Measured on healthy hardware: 2 of 18 name
# syncs ended without NAME_OVER -- one returned nothing at all, one stopped
# after 2 of 3 records -- so roughly one in nine users silently loses nicknames
# without a retry.  Records are keyed by sub_id, so a re-ask that repeats what
# already arrived costs nothing.
_NAME_ATTEMPTS: int = 2
# How long to wait for the hub's CMD_CODE 11 ACK confirming a command was taken.
_ACK_TIMEOUT: float = 5.0
# How long to wait for the NODE_ACK confirming the hub processed an activation
# ping.  Hubs have been observed answering in anywhere from 4 ms to 344 ms.
_ACTIVATION_TIMEOUT: float = 2.0
# How many activation pings to send before giving up and sending anyway.
_ACTIVATION_ATTEMPTS: int = 3
# How long to wait for a CMD_CODE 13 answer to a CMD_CODE 12 query.  Measured at
# 10-30 ms on the reference hub, so 3.0 s is ~100x the observed latency.
# Deliberately more generous than the sub-device timeout below despite being the
# faster command: this answer is the signal that decides whether the user is
# told their hub is ignoring commands or that it has nothing paired, and a false
# "not answering" is a worse outcome than a slow refresh.
_GATEWAY_INFO_TIMEOUT: float = 3.0
# How long to wait for a CMD_CODE 66 answer to a CMD_CODE 16 query.  Measured
# on the reference hub: 8-17 ms across 12 queries, every one answered.  2.0 s is
# ~120x that, and still clears the slowest reply of any kind seen from this hub
# (a 700 ms activation ack) by nearly 3x.
#
# It used to be 5.0 s, and it was paid in full on every refresh -- not because
# the hub was slow but because parse_sub_device_info_response only understood
# the 30-char CO2/TH payload and returned None for the short form, leaving the
# future unresolved.  With both shapes handled this timeout should now be
# unreachable in normal operation; it exists to bound the pathological case, not
# to be waited on.
_SUB_INFO_TIMEOUT: float = 2.0
# How long a reply to a query can still be expected.  Until then the next query
# for the same slot is held back, after that the reply is considered lost.
_SUB_INFO_REPLY_WINDOW: float = 5.0
# How long to listen after a command before deciding nothing is coming and
# re-sending it.  The vendor waits 1.0 s (UdpControlProxy.onResendMessage); the
# reference hub answered CMD_CODE 54 in 26-105 ms in every measured exchange, so
# this is generous by more than an order of magnitude and a retry that fires is
# strong evidence the request or its reply was genuinely lost.
_SYNC_RETRY_AFTER: float = 1.0
# How long to hold a pairing window open.  Matches the vendor app's countdown
# for adding a sub-device (DistributeNetRequest.onStartCountDown(false) → 60 s;
# the 120 s branch is the gateway-onboarding flow, not this one).
PAIRING_TIMEOUT_SECONDS: float = 60.0


def _decode_acked_code(data_str1: str) -> int | None:
    """Return the CMD_CODE that a CMD_CODE 11 ACK refers to.

    The app reads the first two bytes of ``data_str1`` as hex
    (``CoderUtils.getAnswerResult``), which is the interpretation that holds
    for the hub's own longer ACK payloads.  Shorter values are accepted too so
    a bare ``"2"`` or ``"02"`` still resolves — all three spellings agree for
    the low command codes anything here actually waits on.
    """
    head = data_str1[:4] if len(data_str1) >= 4 else data_str1
    try:
        return int(head, 16)
    except ValueError:
        return None


class K2Gateway:
    """Async client for the ELRO Connects K2 local UDP protocol."""

    def __init__(self, ip: str, device_name: str) -> None:
        """Initialize the gateway."""
        self._ip = ip
        self._device_name = device_name
        self._transport: K2Transport | None = None
        self._devices: dict[int, SubDevice] = {}
        self._callbacks: list[UpdateCallback] = []
        self._msg_id: int = 0
        # Sync state: filled by _on_sync_response while CMD_CODE 54 is in
        # flight.  There is no completion event to wait on -- the hub never
        # signals that a status batch is finished -- so sync_devices times the
        # collection window instead.
        self._sync_buffer: dict[int, SubDevice] = {}
        # Name sync state: set while CMD_CODE 24 is in flight
        self._name_buffer: dict[int, str] = {}
        self._name_event: asyncio.Event | None = None
        # Monotonic timestamp of the last CMD_CODE 17 frame, for the idle timeout
        self._name_last_frame: float = 0.0
        # Sub-device info state: one future per sub_id, set while CMD_CODE 16 is in flight
        self._pending_sub_info: dict[int, asyncio.Future[SubDevice]] = {}
        self._sub_info_locks: dict[int, asyncio.Lock] = {}
        # The hub answers at its own pace, so a response can hold older
        # information than what was received before it.  Every update is dated:
        # a push when it arrives, a response when its request was sent.
        self._stamps = itertools.count(1)
        self._field_stamps: dict[int, dict[str, int]] = {}
        # Since when a slot holds the device that is in it now
        self._slot_since: dict[int, int] = {}
        self._sync_stamp: int | None = None
        # Whether a sync is collecting status records, which it then returns
        self._collecting = False
        # Until when records of an abandoned sync can still arrive
        self._abandoned_until: float = 0.0
        # The hub numbers its own frames, so a reply cannot be matched to its
        # query.  A slot has one open query at a time instead: its stamp, when it
        # is given up, a future that completes when it is answered and the type
        # of the device that was asked about.
        self._open_queries: dict[
            int, tuple[int, float, asyncio.Future[None], str | None]
        ] = {}
        # Recent replies per slot with the time they are forgotten, to recognise
        # retransmissions
        self._recent_replies: dict[int, dict[tuple[Any, ...], float]] = {}
        self._replied_stamps: dict[int, int] = {}
        # Gateway info state: set while CMD_CODE 12 is in flight
        self._pending_gateway_info: asyncio.Future[GatewayInfo] | None = None
        # Command ACK state: one future per awaited CMD_CODE, resolved by CMD_CODE 11
        self._pending_acks: dict[int, asyncio.Future[bool]] = {}
        # Pairing state: set while a CMD_CODE 2 join window is open
        self._pending_new_device: asyncio.Future[PairingResult | None] | None = None
        # Activation state: set while a targeted IOT_KEY? awaits its NODE_ACK
        self._activation_ack: asyncio.Future[None] | None = None
        # True once the hub has acked an activation ping, i.e. the session is
        # armed and the hub will act on APP_SEND rather than dropping it.
        self._activated: bool = False
        # Framing this hub uses, learned from how it answers the activation ping
        self._plaintext: bool = False
        # The buffers and futures above belong to one operation at a time
        self._activation_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._name_lock = asyncio.Lock()

    # ── lifecycle ─────────────────────────────────────────────────────────────

    @property
    def connection_lost(self) -> bool:
        """Return if the socket was closed without a call to disconnect."""
        return self._transport is not None and not self._transport.is_open

    async def connect(self) -> None:
        """Attach to the shared UDP socket and send the activation ping.

        The socket lives in ``transport.py`` and is shared with every other
        gateway in the process; this only registers ``_on_message`` against this
        hub's devID and takes a reference, so port 1025 is bound exactly once no
        matter how many hubs are configured.
        """
        if self.connection_lost:
            await self.disconnect()
        if self._transport is not None:
            _LOGGER.debug("Gateway %s is already connected", self._device_name)
            if not self._activated:
                # Also while an update is waiting for its ACK
                await self.activate()
            return
        transport = await open_transport(self._device_name, self._on_message)
        self._transport = transport
        _LOGGER.debug(
            "Gateway %s (%s) attached to the shared UDP socket on port %d",
            self._device_name,
            self._ip,
            UDP_PORT,
        )
        try:
            await self.activate()
        except BaseException:
            # Also on cancellation, or port 1025 stays open. Release only the
            # handle of this call, a reconnect can have a new one by now.
            if self._transport is transport:
                await self.disconnect()
            else:
                transport.close()
            raise

    async def disconnect(self) -> None:
        """Close the connection with the gateway."""
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        # A reconnect has to re-arm: the hub drops APP_SEND until it has acked a
        # fresh IOT_KEY?, so carrying the old flag across a reload would let the
        # first command afterwards be discarded silently.
        self._activated = False
        _LOGGER.debug("Disconnected from K2 gateway %s", self._device_name)

    # ── commands ──────────────────────────────────────────────────────────────

    async def activate(self) -> bool:
        """Send a targeted IOT_KEY? and wait for the hub to acknowledge it.

        The K2 ignores APP_SEND commands until it has received a targeted
        IOT_KEY? from the controlling host, and it does not arm the session at
        the moment the ping arrives but at the moment it finishes processing
        it — the NODE_ACK is the only observable signal that this has happened.

        Waiting for that ACK is what makes this correct rather than merely
        usually-correct.  Hubs have been seen taking anywhere from 4 ms to
        344 ms to answer, so a caller that sends its first APP_SEND immediately
        after this returns would otherwise race ahead of activation on a slow
        hub, and the hub drops such commands *silently* — no error, no ACK, no
        response at all.  That failure mode looks exactly like "the hub has no
        devices", which is precisely how it was reported.

        This doubles as a session keepalive.  Returns True once the hub has
        acked; False if it never did, in which case the caller may still try to
        send — an un-acked ping is not proof the hub missed it.
        """
        async with self._activation_lock:
            return await self._activate()

    async def _activate(self) -> bool:
        loop = asyncio.get_running_loop()
        # Distinguishes "the session just came up" from a routine keepalive, so
        # the first arming is visible at INFO without the per-minute re-pings
        # spamming the log.
        was_activated = self._activated
        # Unknown until the ACK, also if this is cancelled
        self._activated = False
        ping = build_activation(self._device_name)

        for attempt in range(1, _ACTIVATION_ATTEMPTS + 1):
            self._activation_ack = loop.create_future()
            started = loop.time()
            # Every other attempt tries the other framing.  Only the ACK changes
            # it for other commands: one that is sent meanwhile, or after this is
            # cancelled, still has to be readable for the hub.
            if attempt % 2:
                self._send(ping)
            else:
                self._send_framed(ping, not self._plaintext)
            _LOGGER.debug(
                "Sent activation ping to %s (attempt %d/%d)",
                self._ip,
                attempt,
                _ACTIVATION_ATTEMPTS,
            )
            try:
                await asyncio.wait_for(
                    self._activation_ack, timeout=_ACTIVATION_TIMEOUT
                )
            except TimeoutError:
                _LOGGER.debug(
                    "No NODE_ACK from %s within %.1f s (attempt %d/%d)%s",
                    self._ip,
                    _ACTIVATION_TIMEOUT,
                    attempt,
                    _ACTIVATION_ATTEMPTS,
                    "; retrying" if attempt < _ACTIVATION_ATTEMPTS else "",
                )
                continue
            finally:
                self._activation_ack = None

            # Worth logging even on success: this number is the hub's real
            # processing latency, and it is what distinguishes a hub that arms
            # comfortably from one that only just makes the timeout.
            elapsed_ms = (loop.time() - started) * 1000
            self._activated = True
            if was_activated:
                _LOGGER.debug(
                    "Gateway %s re-acknowledged activation in %.0f ms (attempt %d/%d)",
                    self._ip,
                    elapsed_ms,
                    attempt,
                    _ACTIVATION_ATTEMPTS,
                )
            else:
                _LOGGER.info(
                    "Gateway %s activated in %.0f ms (attempt %d/%d); session is armed "
                    "and the hub will now accept commands",
                    self._ip,
                    elapsed_ms,
                    attempt,
                    _ACTIVATION_ATTEMPTS,
                )
            return True

        _LOGGER.warning(
            "Gateway %s did not acknowledge any of %d activation pings (%.1f s each). "
            "The hub silently ignores commands until it acks, so device syncs will "
            "come back empty. Check that devID %r exactly matches the hub, that "
            "UDP port %d is reachable in both directions, and that nothing is "
            "silently dropping the hub's own outbound internet traffic — while a "
            "blocked call home is stalling it, the hub stops answering locally "
            "until that attempt times out on its own",
            self._ip,
            _ACTIVATION_ATTEMPTS,
            _ACTIVATION_TIMEOUT,
            self._device_name,
            UDP_PORT,
        )
        return False

    async def sync_devices(self) -> dict[int, SubDevice]:
        """Send CMD_CODE 54 and collect the CMD_CODE 55/56 responses.

        Collection is a fixed window rather than a handshake: the hub sends its
        status records at its own pace across one or more frames and never
        signals that it is finished, so the only way to know the batch is
        complete is to stop hearing from it.

        A single re-send mirrors ``UdpControlProxy.onResendMessage``, which puts
        the identical command on the wire again a second later if nothing has
        come back.  UDP has no delivery guarantee and a lost request is
        indistinguishable from a hub with nothing paired, so one cheap retry
        buys a real reduction in false "no devices" reports.  It costs nothing
        on the happy path: the retry only fires when the first second produced
        no records at all, and the hub answered within 26-105 ms in every
        measured exchange.

        Deliberately *not* copied from the vendor: its retry is cancelled by a
        flag on a process-wide singleton that any inbound frame sets, so on a
        two-hub install the other hub's traffic silences the retry.  This tracks
        one command at a time.
        """
        async with self._sync_lock:
            loop = asyncio.get_running_loop()
            # Records of an abandoned request would pass for those of this one
            if (left := self._abandoned_until - loop.time()) > 0:
                await asyncio.sleep(left)
            try:
                return await self._sync_devices()
            finally:
                self._collecting = False
                if self._sync_stamp is not None:
                    # Left early: the records can still arrive, and stay as old
                    # as their request
                    self._abandoned_until = loop.time() + _SYNC_COLLECT_SECONDS
                    loop.call_later(
                        _SYNC_COLLECT_SECONDS, self._end_collection, self._sync_stamp
                    )

    def _end_collection(self, stamp: int) -> None:
        """Stop dating status records to an abandoned request."""
        # A newer sync has a stamp of its own
        if self._sync_stamp == stamp:
            self._sync_stamp = None

    async def _sync_devices(self) -> dict[int, SubDevice]:
        self._sync_buffer = {}
        self._sync_stamp = next(self._stamps)
        self._collecting = True

        crc = "00020000"
        tz = timezone_offset_code()

        self._send(
            build_app_send(self._device_name, self._next_msg_id(), 54, crc, tz, "")
        )
        _LOGGER.debug("Sent CMD_CODE 54 sync request")

        # First a short listen, only long enough to tell "answering" from
        # "silent" -- not to collect the whole batch.
        await asyncio.sleep(_SYNC_RETRY_AFTER)

        if self._sync_buffer:
            # Answering.  Spend what is left of the budget collecting the rest,
            # so the happy path still takes exactly _SYNC_COLLECT_SECONDS.
            await asyncio.sleep(_SYNC_COLLECT_SECONDS - _SYNC_RETRY_AFTER)
        else:
            # Silent.  A hub that never armed drops CMD_CODE 54 without a trace,
            # so re-arm before re-asking -- otherwise the retry is dropped for
            # the same reason the first attempt was.
            if not self._activated:
                _LOGGER.debug(
                    "No status records from %s and activation was never acked; "
                    "re-activating before the retry",
                    self._ip,
                )
                await self.activate()
            # A fresh msg_ID rather than the vendor's identical resend: if the
            # *reply* was lost rather than the request, a hub that deduplicated
            # on msg_ID would ignore a byte-identical retry.  No hub has been
            # seen doing that -- the reference hub answers duplicates in full --
            # but a fresh id costs nothing and does not depend on that holding.
            # The stamp stays that of the first request, its reply may still
            # come and cannot be told apart from the one to the retry
            self._send(
                build_app_send(self._device_name, self._next_msg_id(), 54, crc, tz, "")
            )
            _LOGGER.debug(
                "No status records from %s within %.1f s; re-sent CMD_CODE 54",
                self._ip,
                _SYNC_RETRY_AFTER,
            )
            await asyncio.sleep(_SYNC_COLLECT_SECONDS)
            if not self._sync_buffer:
                # Now meaningful: the hub was asked twice, re-armed in between if
                # needed, and said nothing either time.
                _LOGGER.debug(
                    "Still no status records from %s after a re-send; the hub is "
                    "either ignoring commands or has no sub-devices paired",
                    self._ip,
                )

        # The buffer only tells which devices the hub reported.  Their state is
        # read from the cache, which may have received newer pushes meanwhile.
        device_ids = list(self._sync_buffer)
        # Records that show up from here on are broadcasts, which are news
        self._sync_stamp = None
        self._collecting = False
        _LOGGER.debug("Sync complete (source=POLL): %d devices", len(device_ids))

        # The universal 14-char sync records only carry signal + battery for
        # CO2/TH devices — not actual measurements.  Query each one individually
        # via CMD_CODE 16 → 66 to populate co2_ppm, temperature_c, humidity_pct.
        # Other devices with a temperature report their readings in the sync
        # record, and their reply would replace that status with a shorter one.
        co2_th_ids = [
            sid
            for sid in device_ids
            if any(c.key == "co2" for c in self._devices[sid].profile.capabilities)
        ]
        if co2_th_ids:
            _LOGGER.debug(
                "Querying CMD_CODE 16 for %d CO2/TH device(s): %s",
                len(co2_th_ids),
                co2_th_ids,
            )
            # The responses are cached as they arrive
            await asyncio.gather(
                *(self.get_sub_device_info(sid) for sid in co2_th_ids),
                return_exceptions=True,
            )

        await self.refresh_names()

        return {sid: self._devices[sid] for sid in device_ids}

    async def refresh_names(self) -> dict[int, str]:
        """Get the names like ``sync_device_names``, and store them in the devices."""
        slots = {sid: self._slot_since.get(sid) for sid in self._devices}
        names = await self.sync_device_names()
        for sid, name in names.items():
            # A slot can be reused by another kind of device in the meantime
            if sid in slots and self._slot_since.get(sid) == slots[sid]:
                self._devices[sid] = dataclasses.replace(
                    self._devices[sid], nickname=name
                )
        return names

    async def sync_device_names(self) -> dict[int, str]:
        """Send CMD_CODE 24 and collect the CMD_CODE 17 name responses.

        Sends a "no known names" CRC block (``"00020000"``) which causes the
        hub to push back all stored sub-device names one per CMD_CODE 17 frame,
        terminating with ``data_str2 == "NAME_OVER"``.

        The hub does NOT push name changes unsolicited — names only update
        when this method is called (i.e. on startup / integration reload).

        Collection ends on the NAME_OVER sentinel, after _NAME_IDLE_SECONDS
        without a name frame, or at the _NAME_MAX_SECONDS cap -- whichever comes
        first.  Names already collected are always returned, so a hub that goes
        quiet mid-batch still yields the names it did send.

        Completion is deliberately not defined as "a name for every known
        sub_id": the hub only stores names that were explicitly set, so a
        sub-device the owner never renamed produces no frame at all and that
        condition would never be satisfied.

        An incomplete batch is retried once.  On healthy hardware 2 of 18
        measured name syncs ended without NAME_OVER — one delivered nothing, one
        stopped after 2 of 3 records — and the visible result is a detector
        whose name never appears in Home Assistant, with nothing in the UI to
        suggest a reload would fix it.  The buffer is keyed by sub_id and is
        deliberately *not* cleared between attempts, so a batch split across two
        tries still yields the union of both.

        Returns a sub_id → nickname mapping; empty dict if the hub has no
        custom names set or never answered.
        """
        async with self._name_lock:
            return await self._sync_device_names()

    async def _sync_device_names(self) -> dict[int, str]:
        self._name_buffer = {}
        # One budget for the whole operation, not one per attempt.  A retry that
        # reset the cap would let a hub that streams forever hold a Home
        # Assistant refresh for _NAME_ATTEMPTS x _NAME_MAX_SECONDS, and the cap
        # exists precisely to bound that.
        overall_deadline = time.monotonic() + _NAME_MAX_SECONDS

        complete = False
        for attempt in range(1, _NAME_ATTEMPTS + 1):
            complete = await self._collect_names(attempt, overall_deadline)
            if complete:
                break
            if attempt < _NAME_ATTEMPTS:
                if time.monotonic() >= overall_deadline:
                    _LOGGER.debug(
                        "CMD_CODE 24 hit the %.0f s cap; not re-asking",
                        _NAME_MAX_SECONDS,
                    )
                    break
                _LOGGER.debug(
                    "CMD_CODE 24 ended without NAME_OVER after %d nickname(s); re-asking",
                    len(self._name_buffer),
                )

        result = dict(self._name_buffer)
        if complete:
            _LOGGER.debug("Name sync complete: %d nickname(s) found", len(result))
            # A name that is not reported anymore was removed
            for sid, device in self._devices.items():
                if sid not in result and device.nickname is not None:
                    self._devices[sid] = dataclasses.replace(device, nickname=None)
        elif result:
            # Partial results are indistinguishable from "the hub has no names
            # set" to the caller, so say so loudly rather than at debug level.
            _LOGGER.warning(
                "CMD_CODE 24 name sync ended without NAME_OVER after %d attempt(s) "
                "and %d nickname(s); the device list may be missing names",
                _NAME_ATTEMPTS,
                len(result),
            )
        else:
            _LOGGER.debug(
                "CMD_CODE 24 name sync timed out after %d attempt(s) "
                "(no CMD_CODE 17 frames received)",
                _NAME_ATTEMPTS,
            )
        return result

    async def _collect_names(self, attempt: int, hard_deadline: float) -> bool:
        """Send one CMD_CODE 24 and consume frames until NAME_OVER or silence.

        Returns True when the hub sent NAME_OVER, i.e. the batch is known
        complete.  Adds to ``self._name_buffer`` rather than replacing it, so
        the caller can retry and keep whatever the earlier attempt delivered.

        ``hard_deadline`` is a monotonic timestamp shared by every attempt, so
        the cap bounds the whole operation rather than each try.
        """
        self._name_event = asyncio.Event()
        self._name_last_frame = time.monotonic()

        self._send(
            build_app_send(
                self._device_name, self._next_msg_id(), 24, "00020000", "", ""
            )
        )
        _LOGGER.debug(
            "Sent CMD_CODE 24 name sync request (attempt %d/%d)",
            attempt,
            _NAME_ATTEMPTS,
        )

        complete = False
        while True:
            # Re-read _name_last_frame each pass: every name frame that arrives
            # pushes the idle deadline out, so a slow hub is waited out as long
            # as it keeps talking.
            timeout = (
                min(self._name_last_frame + _NAME_IDLE_SECONDS, hard_deadline)
                - time.monotonic()
            )
            if timeout <= 0:
                break
            try:
                await asyncio.wait_for(self._name_event.wait(), timeout=timeout)
            except TimeoutError:
                continue
            complete = True
            break

        self._name_event = None
        return complete

    def send_device_action(self, sub_id: int, action: str) -> None:
        """Send CMD_CODE 1 to trigger a device action (test, mute/silence, etc.).

        ``action`` is the 8-char hex payload placed in ``rev_str2``, e.g.:
          ``"BB000000"`` — trigger alarm test on most smoke/CO/gas/heat/water detectors
          ``"50000000"`` — silence an active alarm on those same devices
          ``"02BB0000"`` — trigger test on CO2/TH detector (GS241A)
          ``"02500000"`` — silence an active alarm on the CO2/TH detector

        These payloads come from ``DeviceProfile.test_action`` and
        ``DeviceProfile.mute_action``; the profiles are the single source of
        truth so callers never need to hardcode them.

        Fire-and-forget: nothing is awaited, and on the reference hub nothing
        comes back.  A CMD_CODE 11 ACK is *not* guaranteed — see ``_on_ack``,
        where a hardware run found that hub answering CMD_CODE 12, 24 and 54
        with their data frames and never with an ACK.  CMD_CODE 1 was not part
        of that run (it actuates a real detector), so treat "no ACK" as the
        expectation here rather than as a symptom.
        """
        sub_id_hex = f"{sub_id:04X}"
        self._send(
            build_app_send(
                self._device_name,
                self._next_msg_id(),
                1,
                rev_str1=sub_id_hex,
                rev_str2=action,
            )
        )
        _LOGGER.debug("Sent device action: sub_id=%d action=%s", sub_id, action)

    def send_device_name(self, sub_id: int, name: str) -> None:
        """Send CMD_CODE 5 to change the name of a sub-device.

        Raises ValueError if the hub cannot store the name.

        Fire-and-forget, like ``send_device_action``.  It is not known if the hub
        answers this with a CMD_CODE 11 ACK, so ``_on_ack`` only logs it.  Read the
        name back with ``sync_device_names``.
        """
        self._send(
            build_app_send(
                self._device_name,
                self._next_msg_id(),
                5,
                rev_str1=f"{sub_id:04X}",
                rev_str2=device_name_code(name),
            )
        )
        _LOGGER.debug("Sent device name: sub_id=%d name=%r", sub_id, name)

    async def get_gateway_info(self) -> GatewayInfo | None:
        """Send CMD_CODE 12 and return the first CMD_CODE 13 response."""
        future: asyncio.Future[GatewayInfo] = asyncio.get_running_loop().create_future()
        self._pending_gateway_info = future
        self._send(
            build_app_send(self._device_name, self._next_msg_id(), 12, "00", "00", "")
        )
        try:
            return await asyncio.wait_for(future, timeout=_GATEWAY_INFO_TIMEOUT)
        except TimeoutError:
            _LOGGER.debug(
                "No CMD_CODE 13 from %s within %.1f s; the hub is not answering commands",
                self._ip,
                _GATEWAY_INFO_TIMEOUT,
            )
            return None
        finally:
            self._pending_gateway_info = None

    async def get_sub_device_info(self, sub_id: int) -> SubDevice | None:
        """Send CMD_CODE 16 and return the CMD_CODE 66 response for a CO2/TH device.

        CMD_CODE 16 (GET_SUB_DEVICE_INFO) requests the full current state of a
        single sub-device.  For CO2/TH detectors the response (CMD_CODE 66)
        carries all three measurement values in one 30-char payload, which
        ``parse_sub_device_info_response`` decodes.

        This is called automatically by ``sync_devices`` for every device whose
        profile includes a CO2 capability, because the universal 14-char
        CMD_CODE 55/56 sync records only carry signal + battery — not actual
        measurement readings.

        The ``existing`` device from the cache is passed to the parser so that
        ``raw_type`` and ``profile`` are inherited rather than re-derived, and
        any fields absent from the CMD_CODE 66 response are preserved.

        When the previous query for this slot got no reply yet, this one is only
        sent after that reply arrived or can no longer be expected.
        """
        # One query per slot at a time, the responses cannot be told apart
        async with self._sub_info_locks.setdefault(sub_id, asyncio.Lock()):
            return await self._get_sub_device_info(sub_id)

    async def _get_sub_device_info(self, sub_id: int) -> SubDevice | None:
        loop = asyncio.get_running_loop()
        if open_query := self._open_queries.get(sub_id):
            # Its reply may still come, and would pass for the one to this query
            _, given_up_at, answered, _ = open_query
            if (left := given_up_at - loop.time()) > 0:
                await asyncio.wait([answered], timeout=left)
        future: asyncio.Future[SubDevice] = loop.create_future()
        self._pending_sub_info[sub_id] = future
        existing = self._devices.get(sub_id)
        self._open_queries[sub_id] = (
            next(self._stamps),
            loop.time() + _SUB_INFO_REPLY_WINDOW,
            loop.create_future(),
            existing and existing.device_type,
        )
        sub_id_hex = f"{sub_id:04X}"
        self._send(
            build_app_send(
                self._device_name, self._next_msg_id(), 16, sub_id_hex, "", ""
            )
        )
        _LOGGER.debug("Sent CMD_CODE 16 sub-device info request for sub_id=%d", sub_id)
        try:
            return await asyncio.wait_for(future, timeout=_SUB_INFO_TIMEOUT)
        except TimeoutError:
            _LOGGER.debug(
                "CMD_CODE 66 response timed out for sub_id=%d after %.1f s",
                sub_id,
                _SUB_INFO_TIMEOUT,
            )
            return None
        finally:
            self._pending_sub_info.pop(sub_id, None)

    # ── pairing ───────────────────────────────────────────────────────────────

    async def start_pairing(self) -> bool:
        """Open a join window on the hub (CMD_CODE 2) and wait for its ACK.

        ``rev_str1`` is always ``"00"``, exactly as the app sends it in
        ``BootSubDeviceActivity.onStartNetworking``.  The device-type picker in
        the app's add-device screen is never transmitted — it only selects which
        physical-trigger instructions to display, and is compared afterwards
        against the type that actually joined.  So there is nothing to choose
        here: the hub accepts whatever detector shows up.

        Returns True when the hub answered ``"OK"``.  The app only starts its
        countdown on that ACK (``getAnswerResult`` returning the command code),
        so a False means the hub is not listening and pressing the detector's
        pairing button would achieve nothing.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        self._pending_acks[2] = future
        self._send(
            build_app_send(self._device_name, self._next_msg_id(), 2, "00", "", "")
        )
        _LOGGER.debug("Sent CMD_CODE 2 to open a pairing window")
        try:
            accepted = await asyncio.wait_for(future, timeout=_ACK_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning("Hub did not ACK the pairing request (CMD_CODE 2)")
            return False
        finally:
            if self._pending_acks.get(2) is future:
                del self._pending_acks[2]
        if not accepted:
            _LOGGER.warning(
                "Hub refused the pairing request (CMD_CODE 2 ACK was not OK)"
            )
        return accepted

    def cancel_pairing(self) -> None:
        """Close an open join window (CMD_CODE 7, all fields empty).

        Fire-and-forget.  The app sends this when the user backs out of the
        add-device screen, but deliberately *not* when the window times out
        (``onCancelNetworking`` is guarded by ``mTimeOut``) — the hub is
        expected to close an expired window by itself.
        """
        self._send(
            build_app_send(self._device_name, self._next_msg_id(), 7, "", "", "")
        )
        _LOGGER.debug("Sent CMD_CODE 7 to close the pairing window")

    async def wait_for_new_device(
        self, timeout: float = PAIRING_TIMEOUT_SECONDS
    ) -> PairingResult | None:
        """Wait for a sub-device to announce itself (CMD_CODE 62).

        Returns None on timeout.  Only one wait can be outstanding at a time;
        starting a second one supersedes the first, which then also returns
        None.  The loser is resolved rather than cancelled so that it stays
        distinguishable from the caller itself being cancelled — which is the
        one case that has to close the join window.
        """
        future = self._expect_new_device()
        try:
            return await self._await_new_device(future, timeout)
        finally:
            self._forget_new_device(future)

    def _expect_new_device(self) -> asyncio.Future[PairingResult | None]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[PairingResult | None] = loop.create_future()
        previous = self._pending_new_device
        if previous is not None and not previous.done():
            _LOGGER.debug("A pairing wait was already in flight; superseding it")
            previous.set_result(None)
        self._pending_new_device = future
        return future

    async def _await_new_device(
        self, future: asyncio.Future[PairingResult | None], timeout: float
    ) -> PairingResult | None:
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            _LOGGER.debug("No sub-device joined within %.0f s", timeout)
            return None

    def _forget_new_device(self, future: asyncio.Future[PairingResult | None]) -> None:
        if self._pending_new_device is future:
            self._pending_new_device = None

    async def pair_new_device(
        self, timeout: float = PAIRING_TIMEOUT_SECONDS
    ) -> PairingResult | None:
        """Run one full pairing round: open the window, wait for a device.

        The window is only useful while someone is physically triggering the
        detector's pairing action, so this is inherently an interactive,
        long-running call.

        Returns None if the hub refused to open the window or nothing joined in
        time.  If the caller is cancelled the window is closed explicitly; a
        plain timeout leaves it to expire on its own, matching the app.
        """
        # Wait before opening the window: a device can join before the ACK
        future = self._expect_new_device()
        try:
            if not await self.start_pairing():
                # The device may have joined while the ACK got lost
                return future.result() if future.done() else None
            return await self._await_new_device(future, timeout)
        except asyncio.CancelledError:
            # A later round owns the join window now
            if self._pending_new_device is future:
                self.cancel_pairing()
            raise
        finally:
            self._forget_new_device(future)

    # ── subscriptions ─────────────────────────────────────────────────────────

    def add_update_callback(self, cb: UpdateCallback) -> None:
        """Call the callback on every device update."""
        self._callbacks.append(cb)

    def remove_update_callback(self, cb: UpdateCallback) -> None:
        """Stop calling the callback."""
        self._callbacks.remove(cb)

    @property
    def devices(self) -> dict[int, SubDevice]:
        """Return the known sub-devices by id."""
        return dict(self._devices)

    @property
    def ip(self) -> str:
        """Return the IP address of the gateway."""
        return self._ip

    @property
    def device_name(self) -> str:
        """Return the device name of the gateway."""
        return self._device_name

    @property
    def activated(self) -> bool:
        """Whether the hub has acked an activation ping on this session.

        The only positive proof that this hub exists at this address under this
        devID: the hub answers a targeted IOT_KEY? with a NODE_ACK naming
        itself, and a frame naming a devID nothing is registered for is
        dropped.  So a caller that connects and finds this False has learned
        that the address or the name is wrong -- which is what makes it usable
        for validating hand-entered gateway details.
        """
        return self._activated

    @property
    def plaintext(self) -> bool:
        """Whether this hub exchanges plain JSON instead of obfuscated frames."""
        return self._plaintext

    # ── internal message routing ──────────────────────────────────────────────

    def _on_message(self, obj: dict[str, Any], source_ip: str) -> None:
        action = obj.get("action")
        msg = obj.get("msg")
        cmd_code = msg.get("CMD_CODE") if isinstance(msg, dict) else None

        # Follow the hub if DHCP moved it.  The frame is only trusted to say
        # where *this* hub lives when it names this hub, because the shared
        # socket's no-devID fallback can deliver an unlabelled frame here.
        # This is what the vendor app does too: UdpControlProxy.onNodeAckDeal
        # rewrites the stored IntranetBean address from the datagram's source
        # on every ACK.
        if obj.get("devID") == self._device_name and source_ip != self._ip:
            _LOGGER.info(
                "Gateway %s answered from %s, not %s; following it to the new address",
                self._device_name,
                source_ip,
                self._ip,
            )
            self._ip = source_ip

        # NODE_ACK/CMD_CODE 0 is the hub confirming it processed an IOT_KEY?.
        # It carries no device data, but it is the signal activate() waits on.
        if action == "NODE_ACK" and cmd_code == 0:
            self._plaintext = bool(obj.get(PLAINTEXT_MARKER))
            if self._activation_ack is not None and not self._activation_ack.done():
                self._activation_ack.set_result(None)
            return

        # Auto-ACK every NODE_SEND to stop K2 retransmission
        if action == "NODE_SEND":
            device_name = obj.get("devID")
            if isinstance(device_name, str):
                ack = build_ack(device_name, self._next_msg_id(), cmd_code or 11)
                self._send(ack)

        # Not a CMD_CODE of its own, the vendor app looks for it first as well
        alarm_messages = [
            container["alarmMessage"]
            for container in (msg, obj)
            if isinstance(container, dict)
            and container.get("alarmMessage") not in (None, "")
        ]
        for message in alarm_messages:
            self._on_alarm_message(message)
        if alarm_messages and cmd_code is None:
            return

        if cmd_code == 19:
            self._on_push_update(obj)
        elif cmd_code in {55, 56}:
            self._on_sync_response(obj)
        elif cmd_code == 17:
            self._on_device_name(obj)
        elif cmd_code == 13:
            self._on_gateway_info(obj, source_ip)
        elif cmd_code == 66:
            self._on_sub_device_info(obj)
        elif cmd_code == 11:
            self._on_ack(obj)
        elif cmd_code == 62:
            self._on_add_sub_device(obj)
        else:
            # A frame that reached this gateway — so it named this devID — and
            # matched no handler.  Silence here reads exactly like silence on
            # the wire, and the two call for opposite investigations: an
            # unhandled CMD_CODE means the hub is talking and we are not
            # listening, while nothing at all means the hub is not talking.
            _LOGGER.debug(
                "Unhandled frame from %s: action=%s CMD_CODE=%s",
                source_ip,
                action,
                cmd_code,
            )

    def _on_push_update(self, obj: dict[str, Any]) -> None:
        """Route a CMD_CODE 19 push to the correct handler based on payload shape.

        The K2 protocol distinguishes push types by the length of ``data_str2``,
        not by device type — this is confirmed in ``ReceiveHandler.uploadDeviceStatus``
        in the vendor Android app.  See the module docstring for the full rationale.

          6-char  →  CO2/TH one-measurement push  →  ``_on_co2_th_push``
          8-char  →  universal alarm/status push   →  ``parse_push_update``
          "NULL"  →  device offline                →  ``parse_push_update``
          other   →  unknown shape, logged only
        """
        msg = obj.get("msg", obj)
        data_str2 = (
            msg.get("data_str2") or msg.get("rev_str2")
            if isinstance(msg, dict)
            else None
        )

        if isinstance(data_str2, str) and len(data_str2) == 6:
            self._on_co2_th_push(obj)
            return

        device = parse_push_update(obj)
        if device is None:
            return

        # An 8-char status push carries only signal/battery/alarm, so anything
        # accumulated out-of-band (CO2/TH measurements, nickname) must survive.
        self._report_push(device)

    def _on_alarm_message(self, message: Any) -> None:
        """Handle an ``alarmMessage``, which holds the status of one device.

        A repeated message is reported again: missing an alarm is worse than
        reporting it twice.
        """
        try:
            device = parse_alarm_message(message)
        except ValueError as err:
            # It can be an alarm, so make sure it does not go unnoticed
            _LOGGER.warning(
                "Cannot decode alarm message, please report it: %s (%s)",
                hide_hub_id(message, self._device_name),
                err,
            )
            return
        if device is None:
            _LOGGER.info("Ignoring event that is not about a device: %s", message)
            return
        if device.raw_status[2:4] == "00":
            # The vendor app ignores these, but that could hide an alarm
            _LOGGER.warning(
                "Alarm message without battery level, please report it: %s", message
            )
        self._report_push(device)

    def _report_push(self, device: SubDevice) -> None:
        """Store the status that a device pushed and report it."""
        device = self._store(device)

        _LOGGER.info(
            "Push update received: sub_id=%d type=%s alarm=%s status=%s "
            "battery=%d%% signal=%d bars source=PUSH",
            device.sub_id,
            device.device_type,
            device.alarm_state.name,
            device.raw_status,
            device.battery_pct,
            device.signal_bars,
        )
        for cb in self._callbacks:
            cb(device.sub_id, device, UpdateSource.PUSH)

    def _store(
        self,
        report: SubDevice,
        stamp: int | None = None,
        carried: set[str] | None = None,
    ) -> SubDevice:
        """Merge a report into the cache and return the cached device.

        Without a stamp the report is news.  A field that holds younger
        information than the report keeps its value.  ``carried`` limits the
        fields the report tells something about.
        """
        if stamp is None:
            stamp = next(self._stamps)
        sub_id = report.sub_id
        existing = self._devices.get(sub_id)
        if existing is not None:
            since = self._slot_since.get(sub_id, 0)
            if existing.device_type != report.device_type:
                # Only information that is younger than the last that confirmed
                # the type can change it
                confirmed = self._field_stamps.get(sub_id, {}).get("device_type", 0)
                since = max(since, confirmed)
            if stamp < since:
                # Asked before the device that is in the slot now took it
                return existing
        if existing is None or existing.device_type != report.device_type:
            self._slot_since[sub_id] = stamp
            self._field_stamps[sub_id] = {}
        stamps = self._field_stamps.setdefault(sub_id, {})
        device = _carry_forward(existing, report)
        younger = {}
        for field in dataclasses.fields(report):
            if carried is not None and field.name not in carried:
                continue
            if getattr(report, field.name) is None:
                continue
            if stamps.get(field.name, 0) > stamp:
                younger[field.name] = getattr(existing, field.name)
            else:
                stamps[field.name] = stamp
        if younger:
            device = dataclasses.replace(device, **younger)
        self._devices[sub_id] = device
        return device

    def _on_co2_th_push(self, obj: dict[str, Any]) -> None:
        """Handle a CMD_CODE 19 push from a CO2/temp/humidity device.

        The CO2/TH detector sends one measurement at a time in a 6-char
        ``data_str2``.  Because a single push carries only one field, we merge
        the new value into the existing cached ``SubDevice`` using
        ``dataclasses.replace`` rather than constructing a fresh object.

        If the device is not yet in the cache (e.g. push arrived before the
        initial sync completed), the update is dropped with a debug log.  The
        next ``sync_devices`` call will fetch the full state including a
        CMD_CODE 16 → 66 query for the measurement values.
        """
        msg = obj.get("msg", obj)
        if not isinstance(msg, dict):
            return

        data_str1: Any = msg.get("data_str1") or msg.get("rev_str1")
        data_str2: Any = msg.get("data_str2") or msg.get("rev_str2")
        if not isinstance(data_str1, str) or len(data_str1) < 4:
            return
        if not isinstance(data_str2, str):
            return

        try:
            sub_id = int(data_str1[0:4], 16)
        except ValueError:
            return

        result = decode_co2_th_measurement(data_str2)
        if result is None:
            _LOGGER.debug(
                "CMD_CODE 19 CO2/TH: unknown tag in data_str2=%r sub_id=%d",
                data_str2,
                sub_id,
            )
            return

        existing = self._devices.get(sub_id)
        if existing is None:
            _LOGGER.debug(
                "CMD_CODE 19 CO2/TH: sub_id=%d not in cache yet, skipping", sub_id
            )
            return

        wire_type = normalize_type(data_str1[4:8]) if len(data_str1) >= 8 else None
        if wire_type not in (None, existing.device_type):
            _LOGGER.debug(
                "CMD_CODE 19 CO2/TH: sub_id=%d is about another device", sub_id
            )
            return

        field, value = result
        if field == "co2_ppm":
            device = dataclasses.replace(existing, co2_ppm=int(value))
        elif field == "temperature_c":
            device = dataclasses.replace(existing, temperature_c=float(value))
        elif field == "humidity_pct":
            device = dataclasses.replace(existing, humidity_pct=float(value))
        else:
            return
        carried = {field, "device_type"} if wire_type else {field}
        device = self._store(device, carried=carried)
        _LOGGER.info(
            "Push update (CO2/TH) received: sub_id=%d %s=%s source=PUSH",
            sub_id,
            field,
            value,
        )
        for cb in self._callbacks:
            cb(sub_id, device, UpdateSource.PUSH)

    def _answered_stamp(self, sub_id: int, wire_type: str | None) -> int | None:
        """Return the stamp of the query that a reply about ``wire_type`` answers.

        A reply about another type than was asked about is not the answer, so
        the query stays open; the reply is dated to it all the same.  A reply
        without open query belongs to the last answered one.
        """
        if open_query := self._open_queries.get(sub_id):
            stamp, _, answered, queried = open_query
            if queried and wire_type and wire_type != queried:
                return stamp
            del self._open_queries[sub_id]
            self._replied_stamps[sub_id] = stamp
            if not answered.done():
                answered.set_result(None)
        return self._replied_stamps.get(sub_id)

    def _is_retransmission(self, sub_id: int, msg: dict[str, Any]) -> bool:
        """Return whether the hub sent this reply before, and remember it.

        The hub repeats a frame with its own message number when it missed the
        acknowledgement.  Frames without a number cannot be recognised.
        """
        if (msg_id := msg.get("msg_ID")) is None:
            return False
        keys = ("data_str1", "data_str2", "rev_str1", "rev_str2")
        frame = (msg_id, *(msg.get(key) for key in keys))
        now = time.monotonic()
        recent = {
            known: until
            for known, until in self._recent_replies.get(sub_id, {}).items()
            if now < until
        }
        repeated = frame in recent
        recent[frame] = now + _SUB_INFO_REPLY_WINDOW
        self._recent_replies[sub_id] = recent
        return repeated

    def _on_sub_device_info(self, obj: dict[str, Any]) -> None:
        """Handle a CMD_CODE 66 sub-device info response.

        This arrives in response to a CMD_CODE 16 request sent by
        ``get_sub_device_info``.  For CO2/TH devices the 30-char payload
        carries the current signal, battery, and all three measurement values.

        The existing cached device is passed to the parser so that fields
        not present in the response (e.g. ``raw_type``, ``profile``) are
        inherited rather than re-derived.  The resolved ``SubDevice`` is
        stored in the cache and used to resolve the pending future so that
        ``get_sub_device_info`` can return it to the caller.
        """
        msg: Any = obj.get("msg", obj)
        if not isinstance(msg, dict):
            return
        data_str1: Any = msg.get("data_str1") or msg.get("rev_str1")
        if not isinstance(data_str1, str) or len(data_str1) < 4:
            return
        try:
            sub_id = int(data_str1[0:4], 16)
        except ValueError:
            return

        if self._is_retransmission(sub_id, msg):
            return

        wire_type = normalize_type(data_str1[4:8]) if len(data_str1) >= 8 else None
        # Taken before the reply can be dropped, it answers a query either way
        stamp = self._answered_stamp(sub_id, wire_type)
        if stamp is not None and stamp < self._slot_since.get(sub_id, 0):
            _LOGGER.debug(
                "CMD_CODE 66: sub_id=%d was asked before the device took the slot",
                sub_id,
            )
            return

        existing = self._devices.get(sub_id)
        if existing is not None and wire_type not in (None, existing.device_type):
            _LOGGER.debug("CMD_CODE 66: sub_id=%d is about another device", sub_id)
            return
        # Readings the response does not hold are left unset, _store keeps the
        # cached ones without dating them as new
        device = parse_sub_device_info_response(
            obj,
            existing
            and dataclasses.replace(
                existing, co2_ppm=None, temperature_c=None, humidity_pct=None
            ),
        )
        if device is None:
            return

        carried = None
        if wire_type is None:
            # An inherited type does not confirm what is in the slot
            carried = {f.name for f in dataclasses.fields(device)} - {"device_type"}
        device = self._store(device, stamp, carried)
        _LOGGER.debug(
            "Sub-device info received: sub_id=%d co2=%s temp=%s humidity=%s",
            sub_id,
            device.co2_ppm,
            device.temperature_c,
            device.humidity_pct,
        )
        future = self._pending_sub_info.get(sub_id)
        if future is not None and not future.done():
            future.set_result(device)

    def _on_ack(self, obj: dict[str, Any]) -> None:
        """Resolve a pending command ACK (CMD_CODE 11) from the hub.

        ``data_str1`` names the command being acknowledged and ``data_str2``
        carries ``"OK"`` on success — the pair the app checks in
        ``CoderUtils.getAnswerResult`` before letting a pairing round proceed.

        ACKs for commands nobody is waiting on are ignored; most commands here
        are fire-and-forget.

        **An APP_SEND does not reliably draw an ACK.**  A parity run against the
        reference hub (``tools/k2_app_parity.py``, 2026-09-10) sent 14 commands
        — 9 x CMD_CODE 54, 3 x 24, 2 x 12 — and received zero CMD_CODE 11 frames
        in reply.  Each command was answered directly with its data frame (55,
        17, 13) or not at all.  CMD_CODE 2 is the one code confirmed to ACK, via
        the app's own ``getAnswerResult`` gate on the pairing countdown, and
        ``start_pairing`` is the only caller that awaits one.

        This matters mainly as a diagnostic: the *absence* of an ACK for
        CMD_CODE 54 says nothing about whether the hub processed it, so it
        cannot be used to tell an armed hub from a deaf one.  Nothing in the
        sync path depends on the ACK, so there is no behavioural bug here.
        """
        msg: Any = obj.get("msg", obj)
        if not isinstance(msg, dict):
            return
        data_str1: Any = msg.get("data_str1") or msg.get("rev_str1")
        data_str2: Any = msg.get("data_str2") or msg.get("rev_str2")
        if not isinstance(data_str1, str):
            return
        acked_code = _decode_acked_code(data_str1)
        if acked_code is None:
            return
        accepted = isinstance(data_str2, str) and data_str2.upper() == "OK"
        # Logged before the waiter is consulted, and for every ACK rather than
        # only the awaited ones.  Most commands here are fire-and-forget, so an
        # ACK nobody waits on used to leave no trace -- and for CMD_CODE 54
        # that trace is the whole diagnosis: an ACKed sync that returns no
        # records means the hub processed the request and its device table is
        # genuinely empty, while an un-ACKed one means it never listened.
        _LOGGER.debug(
            "ACK for CMD_CODE %d: %s", acked_code, "OK" if accepted else data_str2
        )
        future = self._pending_acks.get(acked_code)
        if future is None or future.done():
            return
        future.set_result(accepted)

    def _on_add_sub_device(self, obj: dict[str, Any]) -> None:
        """Handle a CMD_CODE 62 frame announcing that a sub-device joined.

        Arrives unsolicited during a pairing window opened by CMD_CODE 2.  The
        frame carries only the slot and the device type, so the SubDevice is
        seeded with the same placeholder status the app uses; the caller is
        expected to follow up with a sync for real signal/battery values.
        """
        device = parse_add_sub_device(obj)
        if device is None:
            return

        already_known = device.sub_id in self._devices
        # A detector re-paired into its old slot keeps what was learned about it
        # before — the join frame carries no measurements and no nickname.
        # Responses to earlier requests are about what was in the slot before.
        # Their stamps are kept, so they are recognised as older than the join
        stamp = next(self._stamps)
        self._slot_since[device.sub_id] = stamp
        self._field_stamps.pop(device.sub_id, None)
        device = self._store(device, stamp)
        _LOGGER.info(
            "Sub-device joined: sub_id=%d type=%s profile=%s already_known=%s source=PAIRED",
            device.sub_id,
            device.device_type,
            device.profile.name,
            already_known,
        )

        for cb in self._callbacks:
            cb(device.sub_id, device, UpdateSource.PAIRED)

        future = self._pending_new_device
        if future is not None and not future.done():
            future.set_result(PairingResult(device=device, already_known=already_known))

    def _on_device_name(self, obj: dict[str, Any]) -> None:
        """Handle a CMD_CODE 17 sub-device name frame from the hub.

        Arrives in response to CMD_CODE 24.  Each frame carries one name record
        in ``data_str2`` until the hub sends the sentinel ``"NAME_OVER"``.

        Every record is logged raw before decoding, and a record that does not
        decode is reported rather than dropped in silence.  Without that, a
        nickname that never turns up is indistinguishable from one the hub
        never sent -- and only one of those is a bug on this side.  See
        docs/research.md on the missing sub_id=1 nickname.
        """
        msg: Any = obj.get("msg", obj)
        if not isinstance(msg, dict):
            return
        data_str2: Any = msg.get("data_str2") or msg.get("rev_str2")
        # Any frame at all means the hub is still streaming, so push the idle
        # deadline out -- including one that fails to decode below, which is
        # evidence of activity even though it yields no name.
        self._name_last_frame = time.monotonic()
        if data_str2 == "NAME_OVER":
            _LOGGER.debug("Name record: NAME_OVER sentinel")
            if self._name_event is not None:
                self._name_event.set()
            return
        if not isinstance(data_str2, str):
            _LOGGER.warning("CMD_CODE 17 frame carried no name record: %r", data_str2)
            return
        # Raw first: a record we cannot decode is still evidence, and the hex is
        # what makes it diagnosable off a user's log.
        _LOGGER.debug(
            "Name record: sub_id_field=%s len=%d raw=%s",
            data_str2[:4] or "(empty)",
            len(data_str2),
            data_str2,
        )
        result = decode_device_name(data_str2)
        if result is None:
            # A record of the expected size that yields nothing is usually a
            # sub-device the owner never renamed -- the hub stores no name and
            # the field is all padding.  That is normal, so it stays at debug
            # rather than warning on every sync.  A record of any other size is
            # a real anomaly: the vendor encoder only produces 36 when the name
            # fits in 15 GBK bytes, and its pairing-time naming screen enforces
            # no such limit.
            if len(data_str2) == _NAME_RECORD_LEN:
                _LOGGER.debug(
                    "Name record yielded no nickname (no name set, or unparseable): %s",
                    data_str2,
                )
            else:
                _LOGGER.warning(
                    "CMD_CODE 17 name record is %d chars, expected %d: %s -- "
                    "sub-device %s will have no nickname",
                    len(data_str2),
                    _NAME_RECORD_LEN,
                    data_str2,
                    data_str2[:4] or "(empty)",
                )
        else:
            sub_id, name = result
            self._name_buffer[sub_id] = name
            _LOGGER.debug("Name received: sub_id=%d nickname=%r", sub_id, name)

    def _on_sync_response(self, obj: dict[str, Any]) -> None:
        devices = parse_sync_response(obj)
        self._sync_buffer.update(devices)
        # The hub also sends these records on its own.  Without a sync that
        # collects them they are news, which only the callbacks report.
        source = UpdateSource.POLL if self._collecting else UpdateSource.PUSH
        _LOGGER.debug(
            "Status records received: %d in this packet source=%s",
            len(devices),
            source.name,
        )
        for sub_id, record in devices.items():
            # A 14-char sync record reports only signal/battery/alarm; without
            # this the periodic re-sync would wipe measurements and nicknames.
            device = self._store(record, self._sync_stamp)
            for cb in self._callbacks:
                cb(sub_id, device, source)

    def _on_gateway_info(self, obj: dict[str, Any], source_ip: str) -> None:
        info = parse_gateway_info(obj)
        if info is not None:
            info.ip = source_ip
        pending = getattr(self, "_pending_gateway_info", None)
        if pending is not None and not pending.done() and info is not None:
            pending.set_result(info)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _send(self, message: str) -> None:
        self._send_framed(message, self._plaintext)

    def _send_framed(self, message: str, plaintext: bool) -> None:
        if self._transport is None:
            _LOGGER.warning("Attempted to send before connect(); message dropped")
            return
        _LOGGER.debug("Sending to %s: %s", self._ip, message)
        self._transport.sendto(encode_message(message, plaintext), (self._ip, UDP_PORT))

    def _next_msg_id(self) -> int:
        self._msg_id = (self._msg_id + 1) % 1_000_000
        return self._msg_id


# ── discovery ─────────────────────────────────────────────────────────────────


def _responder(obj: dict[str, Any]) -> str | None:
    """Return the devID of a hub answering a discovery broadcast, if this is one.

    A hub answers ``IOT_KEY?`` with a ``NODE_ACK``/CMD_CODE 0 naming itself.
    ``devID`` of ``"NULL"`` is the broadcast we sent, echoed back to us because
    the shared socket also receives what it broadcasts.
    """
    msg = obj.get("msg")
    cmd_code = msg.get("CMD_CODE") if isinstance(msg, dict) else None
    dev_id = obj.get("devID")
    if obj.get("action") != "NODE_ACK" or cmd_code != 0:
        return None
    if not isinstance(dev_id, str) or dev_id == "NULL":
        return None
    return dev_id


async def _discover(
    broadcast: str,
    timeout: float,
    *,
    first_only: bool,
) -> dict[str, str]:
    """Broadcast IOT_KEY? and collect {devID: ip} from everyone who answers.

    Runs over the shared socket as a sniffer rather than opening one of its
    own, which is what lets discovery run while gateways are already connected.
    The previous implementation bound a second socket to port 1025 for the
    duration, and since an inbound unicast reply reaches only one socket bound
    there, running the two concurrently made one of them deaf.
    """
    loop = asyncio.get_running_loop()
    found: dict[str, str] = {}
    done: asyncio.Future[None] = loop.create_future()

    def _sniff(obj: dict[str, Any], source_ip: str) -> None:
        dev_id = _responder(obj)
        if dev_id is None or dev_id in found:
            return
        found[dev_id] = source_ip
        _LOGGER.debug("Discovery: %s answered from %s", dev_id, source_ip)
        if first_only and not done.done():
            done.set_result(None)

    handle = await open_sniffer(_sniff)
    try:
        for plaintext in (False, True):
            handle.sendto(
                encode_message(build_discovery(), plaintext), (broadcast, UDP_PORT)
            )
        _LOGGER.debug("Sent discovery broadcast to %s", broadcast)
        # first_only leaves `done` unresolved when nothing answers, and
        # collect-everything never resolves it at all, so in both cases the
        # timeout is the normal exit rather than an error.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(done, timeout)
    finally:
        handle.close()

    return found


async def discover_gateways(
    broadcast: str = "255.255.255.255",
    timeout: float = 5.0,
) -> list[K2Gateway]:
    """Return a gateway for every K2 that answers within ``timeout``.

    Always waits the full timeout, since there is no way to know a hub is the
    last one to answer.  The returned gateways are not connected — call
    ``connect()`` on each.
    """
    found = await _discover(broadcast, timeout, first_only=False)
    if found:
        _LOGGER.info(
            "Discovered %d K2 gateway(s): %s",
            len(found),
            ", ".join(f"{dev}@{ip}" for dev, ip in sorted(found.items())),
        )
    else:
        _LOGGER.debug("Discovery found no K2 gateways in %.1f s", timeout)
    return [K2Gateway(ip, dev) for dev, ip in sorted(found.items())]


async def discover_gateway(
    broadcast: str = "255.255.255.255",
    timeout: float = 5.0,
) -> K2Gateway | None:
    """Return a K2Gateway for the first hub to answer, or None.

    Returns as soon as one hub answers, so it stays fast on the single-hub
    setups that are the common case.  Use ``discover_gateways`` when the caller
    needs to know about all of them.
    """
    found = await _discover(broadcast, timeout, first_only=True)
    if not found:
        _LOGGER.debug("Discovery timed out after %.1f s", timeout)
        return None
    dev_id, ip = next(iter(found.items()))
    _LOGGER.info("Discovered K2 at %s devID=%s", ip, dev_id)
    return K2Gateway(ip, dev_id)
