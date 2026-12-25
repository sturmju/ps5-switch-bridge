#!/usr/bin/env python3
"""Paart & vertraut den PS5 DualSense auf dem angegebenen Bluetooth-Adapter per dbus-next (OpenWrt)."""
import asyncio
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "joycontrol"))

from dbus_next import Message, MessageType, Variant
from joycontrol.device import HidDevice, get_system_bus
from ps5_switch_bridge import register_agent


async def call(bus, path, iface, member, sig="", body=None):
    reply = await bus.call(
        Message(destination="org.bluez", path=path, interface=iface, member=member, signature=sig, body=body or [])
    )
    if reply.message_type == MessageType.ERROR:
        raise RuntimeError(f"{reply.error_name}: {reply.body}")
    return reply.body


async def main():
    adapter_mac = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:DD:EE:02"
    target_mac = (sys.argv[2] if len(sys.argv) > 2 else "11:22:33:44:55:66").upper()

    await register_agent()
    bus = await get_system_bus()
    adapter = await HidDevice.create(device_id=adapter_mac)
    await adapter.powered(True)

    print(f"Adapter {adapter.adapter_path} ({adapter.address}) bereit. Suche {target_mac} ...", flush=True)
    try:
        await call(bus, adapter.adapter_path, "org.bluez.Adapter1", "StartDiscovery")
    except Exception as e:
        print(f"StartDiscovery note: {e}", flush=True)

    dev_path = None
    deadline = time.time() + 18.0
    while time.time() < deadline:
        managed = (await call(bus, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"))[0]
        for path, ifaces in managed.items():
            if not path.startswith(adapter.adapter_path + "/"):
                continue
            d = ifaces.get("org.bluez.Device1")
            if not d:
                continue
            addr = str(d.get("Address").value).upper() if "Address" in d else ""
            name = str(d.get("Name").value) if "Name" in d else ""
            if addr == target_mac or "DualSense" in name:
                dev_path = path
                paired = bool(d["Paired"].value) if "Paired" in d else False
                print(f"Gefunden: {path} addr={addr} name={name} paired={paired}", flush=True)
                break
        if dev_path:
            break
        await asyncio.sleep(0.5)

    try:
        await call(bus, adapter.adapter_path, "org.bluez.Adapter1", "StopDiscovery")
    except Exception:
        pass

    if not dev_path:
        print("NOT_FOUND: DualSense nicht im Scan gefunden.", flush=True)
        sys.exit(2)

    await call(bus, dev_path, "org.freedesktop.DBus.Properties", "Set", "ssv", ["org.bluez.Device1", "Trusted", Variant("b", True)])
    paired = (await call(bus, dev_path, "org.freedesktop.DBus.Properties", "Get", "ss", ["org.bluez.Device1", "Paired"]))[0].value
    if not paired:
        print("Starte Pair() ...", flush=True)
        await call(bus, dev_path, "org.bluez.Device1", "Pair")
        print("Pair() erfolgreich!", flush=True)
    else:
        print("Bereits gepairt!", flush=True)

    await call(bus, dev_path, "org.freedesktop.DBus.Properties", "Set", "ssv", ["org.bluez.Device1", "Trusted", Variant("b", True)])
    print("OK: DualSense gepairt & vertraut.", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
