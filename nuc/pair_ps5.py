#!/usr/bin/env python3
"""Scans on the chosen Bluetooth adapter and pairs + trusts a PS5 DualSense controller."""
import sys
import time
import threading
import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

AGENT_PATH = "/pair/ps5_agent"


class AutoAgent(dbus.service.Object):
    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self): pass
    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid): pass
    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
    def RequestPinCode(self, device): return "0000"
    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
    def RequestPasskey(self, device): return dbus.UInt32(0)
    @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered): pass
    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode): pass
    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey): pass
    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device): pass
    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self): pass


def main():
    adapter_mac = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:DD:EE:02"
    target_mac = (sys.argv[2] if len(sys.argv) > 2 else "11:22:33:44:55:66").upper()

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    agent = AutoAgent(bus, AGENT_PATH)
    am = dbus.Interface(bus.get_object("org.bluez", "/org/bluez"), "org.bluez.AgentManager1")
    try:
        am.RegisterAgent(AGENT_PATH, "NoInputNoOutput")
        am.RequestDefaultAgent(AGENT_PATH)
    except Exception as e:
        print(f"Agent warning: {e}", flush=True)

    loop = GLib.MainLoop()
    threading.Thread(target=loop.run, daemon=True).start()

    om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    adapter_path = None
    for path, ifaces in om.GetManagedObjects().items():
        a = ifaces.get("org.bluez.Adapter1")
        if a and str(a.get("Address", "")).upper() == adapter_mac.upper():
            adapter_path = path
            break
    if not adapter_path:
        print(f"ERROR: Adapter {adapter_mac} not found", flush=True)
        sys.exit(1)

    adapter_obj = bus.get_object("org.bluez", adapter_path)
    adapter = dbus.Interface(adapter_obj, "org.bluez.Adapter1")
    adapter_props = dbus.Interface(adapter_obj, "org.freedesktop.DBus.Properties")
    adapter_props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True, variant_level=1))

    print(f"Adapter {adapter_path} ({adapter_mac}) bereit. Suche {target_mac} ...", flush=True)
    try:
        adapter.StartDiscovery()
    except Exception as e:
        print(f"StartDiscovery note: {e}", flush=True)

    dev_path = None
    deadline = time.time() + 18.0
    while time.time() < deadline:
        for path, ifaces in om.GetManagedObjects().items():
            if not path.startswith(adapter_path + "/"):
                continue
            d = ifaces.get("org.bluez.Device1")
            if not d:
                continue
            addr = str(d.get("Address", "")).upper()
            name = str(d.get("Name", ""))
            if addr == target_mac or "DualSense" in name:
                dev_path = path
                print(f"Gefunden: {path} addr={addr} name={name} paired={bool(d.get('Paired'))}", flush=True)
                break
        if dev_path:
            break
        time.sleep(0.5)

    try:
        adapter.StopDiscovery()
    except Exception:
        pass

    if not dev_path:
        print("NOT_FOUND: DualSense nicht im Scan gefunden (noch im Pairing-Modus?).", flush=True)
        sys.exit(2)

    dev_obj = bus.get_object("org.bluez", dev_path)
    dev = dbus.Interface(dev_obj, "org.bluez.Device1")
    dev_props = dbus.Interface(dev_obj, "org.freedesktop.DBus.Properties")

    dev_props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True, variant_level=1))
    paired = bool(dev_props.Get("org.bluez.Device1", "Paired"))
    if not paired:
        print("Starte Pair() ...", flush=True)
        dev.Pair()
        print("Pair() erfolgreich!", flush=True)
    else:
        print("Bereits gepairt!", flush=True)

    dev_props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True, variant_level=1))
    print("OK: DualSense gepairt & vertraut.", flush=True)


if __name__ == "__main__":
    main()
