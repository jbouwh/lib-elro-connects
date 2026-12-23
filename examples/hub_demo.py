"""Example code to use a K1 or a K2 hub through the shared hub interface.

    python -m examples.hub_demo k1 192.168.1.10 ST_xxxxxxxxxx
    python -m examples.hub_demo k2 192.168.1.10 ST_xxxxxxxxxx

A hub is identified by its connector ID (ST_xxxxxxxxxx). A K1 also has an API
key, which the hub hands out over the local network. Use --api-key if the K1
reports a wrong or no key. The K2 uses no API key.

K2 support is experimental and requires Python 3.12.
Add --test DEVICE_ID to sound the alarm of one device for a few seconds.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import logging

from elro.hub import DeviceData, ElroHub, HubError

INTERVAL = 5
TEST_DURATION = 4


def create_hub(args: argparse.Namespace) -> ElroHub:
    """Create the hub. This is the only part that differs between K1 and K2."""
    if args.model == "k1":
        from elro.k1.hub import K1Hub

        return K1Hub(args.host, args.hub_id, api_key=args.api_key)

    # Imported here because it needs Python 3.12
    from elro.k2.hub import K2Hub

    return K2Hub(args.host, args.hub_id)


def print_device(device_id: int, data: DeviceData, prefix: str = "") -> None:
    """Print the state of a device."""
    print(
        f"{prefix}{device_id} ({data.get('name', '-')}): {data['device_type']}"
        f" state={data.get('device_state')} battery={data.get('battery')}"
    )


async def async_demo(hub: ElroHub, test_device: int | None, count: int) -> None:
    """Show the devices and follow their state."""
    await hub.connect()
    stop_listening = None
    try:
        if hub.supports_push:
            # Called for every report of the hub, also while polling
            stop_listening = hub.add_listener(
                lambda device_id, data: print_device(device_id, data, "push: ")
            )

        devices = await hub.get_devices()
        if test_device is not None:
            print(f"Test alarm of device {test_device}")
            await hub.test_alarm(test_device)
            try:
                await asyncio.sleep(TEST_DURATION)
            finally:
                await hub.silence_alarm(test_device)

        updates = 0
        while True:
            print(f"=={datetime.now()}")
            for device_id, data in devices.items():
                print_device(device_id, data)
            updates += 1
            if count and updates >= count:
                break
            # A K2 hub also pushes changes, polling keeps the session alive
            await asyncio.sleep(INTERVAL)
            try:
                devices = await hub.get_devices()
            except HubError as err:
                print(f"Update failed: {err}")
    finally:
        if stop_listening:
            stop_listening()
        await hub.disconnect()


def main() -> None:
    """Run the demo."""
    parser = argparse.ArgumentParser(description="Elro Connects hub demo")
    parser.add_argument("model", choices=("k1", "k2"))
    parser.add_argument("host", help="IP address of the hub")
    parser.add_argument("hub_id", help="connector ID of the hub, starts with ST_")
    parser.add_argument(
        "--api-key", help="API key of a K1, replaces the key the hub reports"
    )
    parser.add_argument("--test", type=int, metavar="DEVICE_ID", help="test an alarm")
    parser.add_argument(
        "--count", type=int, default=0, help="stop after this many updates"
    )
    parser.add_argument("--debug", action="store_true", help="show the communication")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING)
    try:
        asyncio.run(async_demo(create_hub(args), args.test, args.count))
    except KeyboardInterrupt:
        pass
    except HubError as err:
        raise SystemExit(f"Error: {err}") from err


if __name__ == "__main__":
    main()
