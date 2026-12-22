![PyPI version](https://badge.fury.io/py/lib-elro-connects.svg)

**NOTE**

This project is suppose to provide an API for the Elro connects K1 adapter.
Support for the Elro Connects K2 adapter is **experimental**, see [K2 support](#k2-support-experimental).

The code idea is based on the the code of Bas van den Berg https://github.com/dib0/elro_connects.

Aim of this library is to provide a API for the Elro Connects P1 connector. Example code is included.

The code requires Python 3.9 or higher.

A PyPi package wil become available. To be installed with:
`pip install lib-elro-connects`

Kind regards,

Jan Bouwhuis

## Supported Devices by ELRO K1 connects SF40GA

### Fire alarms

- Elro FZ5002R

### Heat alarms

- Elro FH3801R

### CO alarms

- Elro FC4801R

### Water alarms

- Elro FW3801R

### Window and Door sensors

- Elro SF40MA11

> lib-elro-connects might will also function on the BASE smart home gateway SWM188A and the SITERWELL GS198. Both have not been tested.

## One interface for both hubs

`K1Hub` (`elro.k1.hub`) and `K2Hub` (`elro.k2.hub`) implement `elro.hub.ElroHub`
and report devices in the same format:

```python
hub = K1Hub(host, hub_id, api_key=api_key)  # or K2Hub(host, hub_id)
await hub.connect()
devices = await hub.get_devices()
await hub.test_alarm(1)
await hub.disconnect()
```

The shared code is in `elro/device.py`, `elro/utils.py` and `elro/hub.py`, the
specifics are in `elro/k1` and `elro/k2`. The `elro.api` and `elro.command`
imports keep working.

`examples/hub_demo.py` shows the devices of either hub. Both need the connector
ID (`ST_xxxxxxxxxx`). A K1 also has an API key; use `--api-key` if the hub
reports a wrong or no key. The K2 uses no API key. Add `--test DEVICE_ID`
to sound the alarm of one device for a few seconds.

```bash
python -m examples.hub_demo k1 192.168.1.10 ST_xxxxxxxxxx
python -m examples.hub_demo k2 192.168.1.10 ST_xxxxxxxxxx
```

## Security

A K1 hands out its API key to a client on the local network that asks for it
with the connector ID. The connector ID of a K1 can also be requested through
the Elro cloud (see `examples/cloud_login_demo.py`). The key therefore does not
protect the hub against other devices on that network. This is how the hub works
and the library cannot change it. Keep the hub on a network you trust, and do
not share the key or the connector ID.

The local K2 protocol uses no key at all. The K2 uses a different app, and
whether its cloud works the same way as for the K1 is unknown.

## K2 support (experimental)

The `elro.k2` package supports the K2 hub (SF50GA) and related hubs over UDP
port 1025. It requires Python 3.12 or higher and is based on
[elro-connects-k2-protocol](https://github.com/ldebruijn/elro-connects-k2-protocol)
(Apache-2.0, see `elro/k2/NOTICE`). Hubs that exchange plain JSON, such as the
Siterwell GS198A-C, are untested.

Do not rely on it for alarm notifications yet.

```bash
python -m elro.k2 sync --gateway-ip 192.168.1.10 --device-name ST_xxxxxxxxxx --verbose
python -m elro.k2 listen --gateway-ip 192.168.1.10 --device-name ST_xxxxxxxxxx --verbose
```
