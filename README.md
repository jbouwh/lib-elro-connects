![PyPI version](https://badge.fury.io/py/lib-elro-connects.svg)

# lib-elro-connects

A Python library for the Elro Connects hubs on your local network:

- **K1** (SF40GA)
- **K2** (SF50GA), **experimental**, see [K2 support](#k2-support-experimental)

It is used by the [Elro Connects integration](https://github.com/jbouwh/ha-elro-connects)
for Home Assistant. A [command line tool](#command-line-tool) to test a hub is
included.

The K1 code is based on an idea of Bas van den Berg, see
[elro_connects](https://github.com/dib0/elro_connects).

## Installation

Python 3.12 or higher is required.

```bash
pip install "lib-elro-connects>=0.7.0.0b3"
```

This README describes version 0.7, which is only available as a pre-release so
far. Without the version you get 0.6, which has no K2 support, no command line tool
and not the interface that is described below.

## Supported devices

These devices are supported with a K1:

| Type | Model |
| -- | -- |
| Fire alarm | Elro FZ5002R |
| Heat alarm | Elro FH3801R |
| CO alarm | Elro FC4801R |
| Water alarm | Elro FW3801R |
| Window and door sensor | Elro SF40MA11 |

The BASE smart home gateway SWM188A and the Siterwell GS198 might work as a K1.
Both have not been tested. The version GS198A-C works as a K2, see below.

## Command line tool

`python -m elro` tests a K1 or a K2. It is available from version `0.7.0.0b3`.

A K1 needs its IP address and its connector ID, which starts with `ST_`:

```bash
python -m elro k1 devices --host 192.168.1.10 --id ST_xxxxxxxxxxxx
```

A K2 is searched for on the network. If it is not found, use `--host` and
`--id` as well:

```bash
python -m elro k2 devices
```

Disable the integration in Home Assistant while you use the tool:

- A K1 can miss requests or send incomplete answers if two programs use it at the
  same time.
- For a K2, the tool needs UDP port 1025 of your own computer. Also stop other
  programs on it that use this port.

| Command | Hub | Description |
| -- | -- | -- |
| `devices` | K1, K2 | Show the devices once |
| `watch` | K1, K2 | Show the devices and follow their state, until you press Ctrl+C. A line with `push:` is a change that the hub reported |
| `test DEVICE_ID` | K1, K2 | **Sound the alarm** of a device, and silence it after 10 seconds |
| `silence DEVICE_ID` | K1, K2 | Silence the alarm of a device |
| `socket DEVICE_ID on\|off` | K1, K2 | Switch a socket. The state is read back from the hub up to 3 times, and the exit code is 1 if it does not report the new state |
| `send DEVICE_ID CODE` | K1, K2 | Send a hex code to a device, see below |
| `rename DEVICE_ID NAME` | K1, K2 | Change the name of a device. On a K2 the name is read back from the hub, see below |
| `discover` | K2 | Search for hubs |
| `info` | K2 | Show information about the hub |
| `pair` | K2 | Add a new device to the hub |

Some examples:

```bash
# Follow the state, and show the frames that are sent and received
python -m elro k2 watch --raw

# Test the alarm of device 3 for 5 seconds
python -m elro k1 test 3 --duration 5 --host 192.168.1.10 --id ST_xxxxxxxxxxxx

# Show the options of a command
python -m elro k1 test -h
```

`python -m elro cloud` shows the K1 connectors of your Elro Connects account. It
asks for your username and password. Add `--show-secrets` to see the connector ID
and API key.

A K1 reports its API key itself. If that key is missing or wrong, add
`--ask-api-key` to enter it.

On a K1, `test` only sounded the device itself, at a low volume. With the test button
on the device, all linked alarms sounded as well, at full volume in the end. This was
seen with the fire alarms of one K1.

### Change the name of a device

A name has at most 15 bytes, see the limits [below](#use-the-library). Put it between
quotes if it has a space. `rename` works for a K2 from version `0.7.0.0b4`:

```bash
python -m elro k2 rename 3 "Living room"
```

A K2 does not confirm a new name, so the tool asks the hub for its names up to 3
times. It only reports that the device was renamed if the hub sends the new name.
A K2 can leave out names, so if it sends no name for the device, renaming can still
have worked: check it later with `devices`.

### Send a code to a device

`send` sends a code of 1 to 8 hex digits, zeros are added to it. The device does not
have to be known, so you can use this to find out how a new device works. **A code
can sound an alarm**, which the tool does not silence: use `silence` for that. The
test alarm of a fire alarm on a K1 was seen to stop by itself after it had sounded 3
times. Do not count on this: other types of devices can be different, and it is not
known for a K2.

On a K2, `silence` only works for a type of device that the library knows. For
another one you can try `send DEVICE_ID 50`, which silences most alarms, but this
might not work. Make sure that you can stop the alarm on the device itself before you
try a code.

| Code | Hub | Action |
| -- | -- | -- |
| `0101`, `0100` | K1, K2 | Switch a socket on or off. Not confirmed on a K2 |
| `17` | K1, K2 | Test a fire alarm, and some smoke alarms |
| `BB` | K1, K2 | Test most other alarms |
| `50` | K2 | Silence most alarms |

```bash
# Switch socket 3 on, and show the frames
python -m elro k1 send 3 0101 --raw --host 192.168.1.10 --id ST_xxxxxxxxxxxx
```

The scripts in the `examples` folder keep working. `socket_demo.py` does the same as
`send`, with `k2` in front of the IP address for a K2:

```bash
# Switch socket 3 of a K1 on
python examples/socket_demo.py 192.168.1.10 ST_xxxxxxxxxxxx 3 0101

# Silence alarm 3 of a K2
python examples/socket_demo.py k2 192.168.1.10 ST_xxxxxxxxxxxx 3 50
```

The scripts do not hide the connector ID and API key. Check their output before you
share it, or use `python -m elro` instead.

### Share the output

Every line has a timestamp. The connector ID, API key and Wi-Fi name are replaced
by `***`, so you can add the output to an issue. Before you post it:

- Do not use `--show-secrets`.
- Leave out the command itself, as it can contain your connector ID.
- Check the rest of the output. It shows the names and states of your devices,
  like an open door, and the IP address of the hub.

## Use the library

`K1Hub` and `K2Hub` have the same interface, `elro.hub.ElroHub`, and report
devices in the same format:

```python
import asyncio

from elro.hub import HubError
from elro.k1.hub import K1Hub


async def main() -> None:
    hub = K1Hub("192.168.1.10", "ST_xxxxxxxxxxxx")
    # For a K2, import K2Hub from elro.k2.hub:
    # hub = K2Hub("192.168.1.10", "ST_xxxxxxxxxxxx")
    try:
        await hub.connect()
        for device_id, device in (await hub.get_devices()).items():
            print(device_id, device.get("name"), device["device_state"])
    except HubError as err:
        print(f"Failed: {err}")
    finally:
        await hub.disconnect()


asyncio.run(main())
```

| Method | Hub | Description |
| -- | -- | -- |
| `connect()`, `disconnect()` | K1, K2 | Open and close the connection |
| `get_devices()` | K1, K2 | Return the devices by device ID |
| `test_alarm(device_id)` | K1, K2 | Sound the alarm of a device |
| `silence_alarm(device_id)` | K1, K2 | Silence the alarm of a device |
| `set_socket(device_id, on)` | K1, K2 | Switch a socket |
| `send_code(device_id, code)` | K1, K2 | Send a hex code of at most 8 digits to a device. It is not checked, and can sound an alarm |
| `set_name(device_id, name)` | K1, K2 | Change the name of a device, see the limits below |
| `add_listener(listener)` | K1, K2 | Call `listener(device_id, device)` on changes that the hub reports. Returns a function to stop |

- `supports_push` is true if the hub reports changes. Keep calling
  `get_devices()` as well, this also keeps the session with a K2 alive.
- `supports_push` and `add_listener()` work for a K1 from version `0.7.0.0b4`. A
  test alarm can end before the next `get_devices()`, so use a listener to not miss
  it. The listener can get the same alarm more than once.
- A K1 only reported the alarm of the device where it started, not of the linked
  alarms that sounded after it. This was seen once, with the test button of a fire
  alarm.
- A water alarm can stay in alarm after it is dry and silent. It can be needed to take
  its battery out for a moment.
- Call `get_devices()` before `test_alarm()`, and on a K2 also before
  `silence_alarm()` and `set_socket()`. The command depends on the type of the
  device, and an unknown device raises `UnsupportedError`.
- The methods raise `HubConnectionError` if the hub cannot be reached, and
  `UnsupportedError` if the hub or device does not support the action. Both are a
  `HubError`.
- `send_code()` raises a `ValueError`, which is not a `HubError`, if the code does
  not have 1 to 8 hex digits. On a K2 it also does so for a device ID outside 0 to
  65535.
- On a K2, `test_alarm()`, `silence_alarm()`, `set_socket()` and `send_code()` only
  send the command. The hub does not confirm it, so there is no error if the command
  does not arrive.
- `set_socket()` works for a K2 from version `0.7.0.0b4`. The `device_value` of a
  socket is `on` or `off`: call `get_devices()` after `set_socket()` to see if the
  socket was switched.
- A name has at most 15 bytes in the GBK encoding, in which characters like `é` take
  2 bytes. It cannot be empty, have a `$` or start with `@`. On a K1 it also cannot
  have characters above U+00FF, such as Chinese ones. On a K2, `set_name()` raises an
  `InvalidNameError` for a name that is not allowed, which is a `HubError` and a
  `ValueError`. On a K1 it does not check the name.
- `set_name()` works for a K2 from version `0.7.0.0b4`. Call `get_devices()` before
  it, an unknown device raises `UnsupportedError`. It only sends the name:
  `K2Hub.get_names()` returns the names that the hub sends after it. A name that is
  missing there does not mean that renaming failed, as the hub can leave names out.
- `K1Hub` has an optional `api_key`, for a hub that reports a wrong or no key.

The shared code is in `elro/device.py`, `elro/utils.py` and `elro/hub.py`, the
specifics are in `elro/k1` and `elro/k2`. The `elro.api` and `elro.command`
imports of older versions keep working. The protocols are described in
[protocol.md](https://github.com/jbouwh/lib-elro-connects/blob/main/protocol.md)
(K1) and
[protocol_reference.md](https://github.com/jbouwh/lib-elro-connects/blob/main/elro/k2/protocol_reference.md)
(K2).

## Security

A K1 hands out its API key to a client on the local network that asks for it
with the connector ID. The connector ID of a K1 can also be requested through
the Elro cloud. The key therefore does not protect the hub against other devices
on that network. This is how the hub works and the library cannot change it. Keep
the hub on a network you trust, and do not share the key or the connector ID.

The local K2 protocol uses no key at all. The K2 uses a different app, and
whether its cloud works the same way as for the K1 is unknown.

## K2 support (experimental)

**Do not rely on a K2 for alarm notifications yet.**

The `elro.k2` package supports the K2 hub (SF50GA) and related hubs over UDP
port 1025. It is based on
[elro-connects-k2-protocol](https://github.com/ldebruijn/elro-connects-k2-protocol)
(Apache-2.0, see `elro/k2/NOTICE`).

This library has not been tested with an Elro K2. One user
[reports](https://github.com/jbouwh/ha-elro-connects/issues/108)
that a Siterwell GS198A-C works as a K2: 8 fire alarms were found, with their
name, battery and signal.

Alarms that the hub pushes are processed, but this is only confirmed with frames
of that hub for the test button of a smoke alarm. Not known yet is:

- what the hub sends for a real alarm
- if `get_devices()` reports an alarm as long as it lasts. If it does not, the
  state returns to `NORMAL` at the next call
- if a socket can be switched with the codes of a K1, and reports its state in the
  same way

Test results are welcome, see [Share the output](#share-the-output).
