#!/usr/bin/env python3
"""
Dauerhafte Live-Bridge: PS5 DualSense (Bluetooth L2CAP auf BT-4.0-Dongle B)
-> Nintendo Switch / Switch 2 (emulierter Switch Pro Controller via joycontrol auf BT-4.0-Dongle A).

Features:
- Low-Latency: PS5-Drain + 60Hz-Pacing + L2CAP-TIOCOUTQ-Anti-Bufferbloat
- Vibration (Rumble): Switch-HD-Rumble-Pakete -> DualSense Bluetooth Output Report 0x31 (mit IEEE CRC-32)
- Status-Lichtleiste am PS5-Controller: Grün = Switch 2 verbunden, Blau = wartet auf Switch 2
- Auto-Reconnect beim Drücken der PS-Taste + manueller Reconnect-Shortcut (Create + Options 1s)
"""
import argparse
import asyncio
import logging
import os
import socket
import struct
import sys
import threading
import time
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "joycontrol"))

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from joycontrol.controller import Controller
from joycontrol.controller_state import button_push
from joycontrol.device import HidDevice
from joycontrol.memory import FlashMemory
from joycontrol.protocol import controller_protocol_factory
from joycontrol.server import PROFILE_PATH, _send_empty_input_reports, create_hid_server
from joycontrol.transport import L2CAP_Transport

AGENT_PATH = "/bridge/bt_agent"

# Status-Farben für die PS5-Lichtleiste (R, G, B)
COLOR_SWITCH_CONNECTED = (0, 190, 45)    # Grün: Switch 2 verbunden & bereit
COLOR_WAITING_SWITCH = (0, 65, 220)      # Blau: PS5 verbunden, wartet auf Switch 2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("ps5_bridge")


class AutoAcceptAgent(dbus.service.Object):
    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
        logger.info("Agent: AuthorizeService %s %s -> ACCEPT", device, uuid)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
        return "0000"

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
        return dbus.UInt32(0)

    @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey):
        logger.info("Agent: RequestConfirmation %s %06u -> ACCEPT", device, passkey)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device):
        logger.info("Agent: RequestAuthorization %s -> ACCEPT", device)

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self):
        pass


def start_agent_thread():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    agent = AutoAcceptAgent(bus, AGENT_PATH)
    obj = bus.get_object("org.bluez", "/org/bluez")
    manager = dbus.Interface(obj, "org.bluez.AgentManager1")
    try:
        manager.RegisterAgent(AGENT_PATH, "NoInputNoOutput")
        manager.RequestDefaultAgent(AGENT_PATH)
        logger.info("BlueZ AutoAcceptAgent (NoInputNoOutput) registriert")
    except Exception as e:
        logger.warning("Agent-Registrierung: %s", e)

    loop = GLib.MainLoop()
    t = threading.Thread(target=loop.run, daemon=True)
    t.start()
    return loop, agent


def decode_switch_rumble_4b(b0: int, b1: int, b2: int, b3: int):
    """Dekodiert 4 Switch-HD-Rumble-Bytes in (high_amp 0..1, low_amp 0..1)."""
    # Neutral/Aus ist typischerweise [0x00, 0x01, 0x40, 0x40]
    if (b1 & 0xFE) == 0 and (b3 & 0x7F) <= 0x40 and (b2 & 0x80) == 0:
        return 0.0, 0.0

    # High-Band Amplitude: b1 & 0xFE liegt typ. 0x00..0xC8 (0..200)
    hf_raw = b1 & 0xFE
    hf = min(1.0, hf_raw / 200.0) if hf_raw > 0 else 0.0

    # Low-Band Amplitude: (b3 & 0x7F) - 0x40 liegt typ. 0..50 (+ 0.5 wenn b2 & 0x80)
    lf_raw = (b3 & 0x7F) - 0x40
    if lf_raw < 0:
        lf = 0.0
    else:
        lf_val = lf_raw + (0.5 if (b2 & 0x80) else 0.0)
        lf = min(1.0, lf_val / 50.0)

    return hf, lf


def decode_switch_rumble_8b(rumble_bytes):
    """Wandelt 8 Switch-Rumble-Bytes (4 links + 4 rechts) in DualSense (motor_left, motor_right) 0..255."""
    if not rumble_bytes or len(rumble_bytes) < 8:
        return 0, 0
    hf_l, lf_l = decode_switch_rumble_4b(rumble_bytes[0], rumble_bytes[1], rumble_bytes[2], rumble_bytes[3])
    hf_r, lf_r = decode_switch_rumble_4b(rumble_bytes[4], rumble_bytes[5], rumble_bytes[6], rumble_bytes[7])

    # Starker (tieffrequenter) linker Motor + feiner (hochfrequenter) rechter Motor am DualSense
    left_f = max(lf_l, lf_r * 0.75, hf_l * 0.55)
    right_f = max(hf_r, hf_l * 0.75, lf_r * 0.65)

    # Leichte Verstärkung bei schwachen Switch-Impulsen, damit Vibration gut spürbar bleibt
    def to_u8(val: float) -> int:
        if val <= 0.02:
            return 0
        boosted = min(1.0, (val ** 0.75))
        return max(25, min(255, int(round(boosted * 255))))

    return to_u8(left_f), to_u8(right_f)


def build_dualsense_bt_output_0x31(
    seq: int,
    motor_left: int = 0,
    motor_right: int = 0,
    update_rumble: bool = False,
    lightbar_rgb=None,
    lightbar_setup: bool = False,
) -> bytes:
    """
    Baut das exakte 79-Byte L2CAP-Paket (0xA2 + 78-Byte struct dualsense_output_report_bt)
    gemäß Linux-Kernel drivers/hid/hid-playstation.c inkl. IEEE CRC-32.
    """
    buf = bytearray(78)
    buf[0] = 0x31                       # DS_OUTPUT_REPORT_BT
    buf[1] = (seq & 0x0F) << 4          # DS_OUTPUT_SEQ_NO | SEQ_TAG(0)
    buf[2] = 0x10                       # DS_OUTPUT_TAG

    if update_rumble:
        # DS_OUTPUT_VALID_FLAG0_COMPATIBLE_VIBRATION (0x01) | HAPTICS_SELECT (0x02)
        buf[3] |= 0x03
        buf[5] = max(0, min(255, int(motor_right)))
        buf[6] = max(0, min(255, int(motor_left)))

    if lightbar_setup:
        buf[41] |= 0x02                 # DS_OUTPUT_VALID_FLAG2_LIGHTBAR_SETUP_CONTROL_ENABLE
        buf[44] = 0x02                  # DS_OUTPUT_LIGHTBAR_SETUP_LIGHT_OUT (beendet Fade-Animation)

    if lightbar_rgb is not None:
        r, g, b = lightbar_rgb
        buf[4] |= 0x04                  # DS_OUTPUT_VALID_FLAG1_LIGHTBAR_CONTROL_ENABLE
        buf[47] = max(0, min(255, int(r)))
        buf[48] = max(0, min(255, int(g)))
        buf[49] = max(0, min(255, int(b)))

    crc = zlib.crc32(b"\xA2" + bytes(buf[:74])) & 0xFFFFFFFF
    struct.pack_into("<I", buf, 74, crc)
    return b"\xA2" + bytes(buf)


class SharedState:
    def __init__(self):
        self.controller_state = None
        self.ps5_connected = False
        self.switch_connected = False
        self.reconnect_trigger = asyncio.Event()
        self._combo_since = 0.0
        self._combo_fired = False

        # DualSense Output-Steuerung (Rumble + Status-Lightbar)
        self.ps5_itr_sock = None
        self.ps5_output_seq = 0
        self.rumble_left = 0
        self.rumble_right = 0
        self.rumble_dirty = False
        self.rumble_last_nonzero = 0.0
        self.rumble_events = 0
        self.lightbar_dirty = False
        self.lightbar_need_setup = True
        self.output_event = asyncio.Event()

    def set_switch_connected(self, connected: bool):
        if self.switch_connected != connected:
            self.switch_connected = connected
            if not connected:
                self.rumble_left = 0
                self.rumble_right = 0
                self.rumble_dirty = True
            self.lightbar_dirty = True
            self.output_event.set()

    def on_switch_rumble(self, rumble_bytes):
        ml, mr = decode_switch_rumble_8b(rumble_bytes)
        if ml > 0 or mr > 0:
            self.rumble_last_nonzero = time.monotonic()
        # Hysterese: Start (0->X), Stopp (X->0) oder deutliche Änderung (>=24) sofort übernehmen,
        # winziges Rauschen ignorieren (schont den CSR-BT-Dongle massiv!)
        start_stop = (ml == 0) != (self.rumble_left == 0) or (mr == 0) != (self.rumble_right == 0)
        big_change = abs(ml - self.rumble_left) >= 24 or abs(mr - self.rumble_right) >= 24
        if start_stop or big_change:
            self.rumble_left = ml
            self.rumble_right = mr
            self.rumble_dirty = True
            self.rumble_events += 1
            self.output_event.set()


def scale_stick(raw_x: int, raw_y: int, stick_state, deadzone: int = 5):
    cal = stick_state.get_calibration()
    dx_raw = raw_x - 128
    dy_raw = 128 - raw_y

    if abs(dx_raw) <= deadzone:
        h = cal.h_center
    elif dx_raw > 0:
        h = int(cal.h_center + (dx_raw / 127.0) * cal.h_max_above_center)
    else:
        h = int(cal.h_center + (dx_raw / 128.0) * cal.h_max_below_center)

    if abs(dy_raw) <= deadzone:
        v = cal.v_center
    elif dy_raw > 0:
        v = int(cal.v_center + (dy_raw / 128.0) * cal.v_max_above_center)
    else:
        v = int(cal.v_center + (dy_raw / 127.0) * cal.v_max_below_center)

    stick_state.set_h(max(0, min(4095, h)))
    stick_state.set_v(max(0, min(4095, v)))


def parse_dualsense_report(data: bytes):
    if len(data) < 10:
        return None
    payload = data[1:] if data[0] == 0xA1 else data
    report_id = payload[0]
    if report_id == 0x01 and len(payload) >= 10:
        return (
            payload[1], payload[2], payload[3], payload[4],
            payload[5], payload[6], payload[7], payload[8], payload[9],
        )
    if report_id == 0x31 and len(payload) >= 12:
        return (
            payload[2], payload[3], payload[4], payload[5],
            payload[9], payload[10], payload[11], payload[6], payload[7],
        )
    return None


def apply_dualsense_report(data: bytes, shared: SharedState, swap_ab: bool = False):
    parsed = parse_dualsense_report(data)
    if parsed is None:
        return False

    lx, ly, rx, ry, b1, b2, b3, l2_a, r2_a = parsed

    create_btn = bool(b2 & 0x10)
    options_btn = bool(b2 & 0x20)
    if create_btn and options_btn:
        now = time.monotonic()
        if shared._combo_since == 0.0:
            shared._combo_since = now
        elif not shared._combo_fired and (now - shared._combo_since) >= 1.0:
            shared._combo_fired = True
            if not shared.switch_connected:
                logger.info("PS5-Shortcut (Create+Options) erkannt -> löse Switch-2-Reconnect aus!")
                shared.reconnect_trigger.set()
    else:
        shared._combo_since = 0.0
        shared._combo_fired = False

    controller_state = shared.controller_state
    if controller_state is None:
        return True

    scale_stick(lx, ly, controller_state.l_stick_state)
    scale_stick(rx, ry, controller_state.r_stick_state)

    bs = controller_state.button_state

    hat = b1 & 0x0F
    bs.up(hat in (0, 1, 7))
    bs.right(hat in (1, 2, 3))
    bs.down(hat in (3, 4, 5))
    bs.left(hat in (5, 6, 7))

    square = bool(b1 & 0x10)
    cross = bool(b1 & 0x20)
    circle = bool(b1 & 0x40)
    triangle = bool(b1 & 0x80)

    if swap_ab:
        bs.a(cross)
        bs.b(circle)
        bs.x(triangle)
        bs.y(square)
    else:
        bs.a(circle)
        bs.b(cross)
        bs.x(triangle)
        bs.y(square)

    bs.l(bool(b2 & 0x01))
    bs.r(bool(b2 & 0x02))
    bs.zl(bool(b2 & 0x04) or l2_a > 30)
    bs.zr(bool(b2 & 0x08) or r2_a > 30)
    bs.minus(create_btn)
    bs.plus(options_btn)
    bs.l_stick(bool(b2 & 0x40))
    bs.r_stick(bool(b2 & 0x80))

    bs.home(bool(b3 & 0x01))
    bs.capture(bool(b3 & 0x02))
    return True


async def dualsense_output_sender(shared: SharedState):
    """Sendet Rumble- und Lightbar-Updates sanft gedrosselt (max ~12Hz, non-blocking) an den PS5-Controller."""
    min_interval = 0.085  # max ~12 Hz, schont CSR-4.0-Dongle und hält Input-Latenz bei ~10ms
    last_sent = 0.0

    while True:
        try:
            try:
                await asyncio.wait_for(shared.output_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
            shared.output_event.clear()

            sock = shared.ps5_itr_sock
            if sock is None or not shared.ps5_connected:
                continue

            now = time.monotonic()
            # Sicherheits-Auto-Stopp: Falls > 2.5s kein neues Rumble-Paket kam, Motoren aus
            if (shared.rumble_left > 0 or shared.rumble_right > 0) and (now - shared.rumble_last_nonzero) > 2.5:
                shared.rumble_left = 0
                shared.rumble_right = 0
                shared.rumble_dirty = True

            if not shared.rumble_dirty and not shared.lightbar_dirty:
                continue

            # Rate-Limiting einhalten (aber Rumble-Stopp 0/0 und Lightbar sofort priorisieren)
            dt = now - last_sent
            is_urgent = shared.lightbar_dirty or (shared.rumble_left == 0 and shared.rumble_right == 0)
            if not is_urgent and dt < min_interval:
                await asyncio.sleep(min_interval - dt)

            sock = shared.ps5_itr_sock
            if sock is None or not shared.ps5_connected:
                continue

            rgb = None
            setup = False
            if shared.lightbar_dirty:
                rgb = COLOR_SWITCH_CONNECTED if shared.switch_connected else COLOR_WAITING_SWITCH
                setup = shared.lightbar_need_setup
                shared.lightbar_need_setup = False
                shared.lightbar_dirty = False

            do_rumble = shared.rumble_dirty
            ml, mr = shared.rumble_left, shared.rumble_right
            shared.rumble_dirty = False

            pkt = build_dualsense_bt_output_0x31(
                seq=shared.ps5_output_seq,
                motor_left=ml,
                motor_right=mr,
                update_rumble=do_rumble,
                lightbar_rgb=rgb,
                lightbar_setup=setup,
            )
            shared.ps5_output_seq = (shared.ps5_output_seq + 1) & 0x0F

            try:
                sock.send(pkt, socket.MSG_DONTWAIT)
                last_sent = time.monotonic()
                if rgb is not None:
                    logger.info("PS5-Lightbar gesetzt: RGB=%s (Switch verbunden=%s)", rgb, shared.switch_connected)
            except BlockingIOError:
                pass
            except OSError as e:
                logger.debug("PS5-Output-Send Fehler: %s", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("dualsense_output_sender Fehler: %s", e)
            await asyncio.sleep(0.2)


async def dualsense_server_loop(ps5_adapter_mac: str, ps5_mac: str, shared: SharedState, swap_ab: bool, enable_output: bool = False):
    loop = asyncio.get_running_loop()

    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    for path, ifaces in om.GetManagedObjects().items():
        a = ifaces.get("org.bluez.Adapter1")
        if a and str(a.get("Address", "")).upper() == ps5_adapter_mac.upper():
            props = dbus.Interface(bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
            props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True, variant_level=1))
            props.Set("org.bluez.Adapter1", "Pairable", dbus.Boolean(True, variant_level=1))
            break

    srv_ctl = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    srv_itr = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    srv_ctl.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_itr.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_ctl.bind((ps5_adapter_mac, 17))
    srv_itr.bind((ps5_adapter_mac, 19))
    srv_ctl.listen(2)
    srv_itr.listen(2)
    srv_ctl.setblocking(False)
    srv_itr.setblocking(False)

    logger.info("PS5-Listener BEREIT auf %s (PSM 17/19) — drücke einfach die PS-Taste!", ps5_adapter_mac)

    try:
        while True:
            c_ctl = c_itr = None
            try:
                c_ctl, addr1 = await loop.sock_accept(srv_ctl)
                logger.info("PS5 verbunden (PSM 17) von %s", addr1)
                c_itr, addr2 = await asyncio.wait_for(loop.sock_accept(srv_itr), timeout=6.0)
                logger.info("PS5 verbunden (PSM 19) von %s -> DualSense AKTIV!", addr2)
                c_ctl.setblocking(False)
                c_itr.setblocking(False)
                try:
                    c_itr.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                except OSError:
                    pass

                # Bewusst KEIN Feature-Report 0x05 senden -> DualSense bleibt im schlanken 11-Byte-0x01-Modus!
                shared.ps5_itr_sock = c_itr
                shared.ps5_connected = True
                shared.ps5_output_seq = 0
                shared.lightbar_need_setup = True
                shared.rumble_left = 0
                shared.rumble_right = 0

                # Erst nach 350ms Pause die Status-Lightbar setzen (nur wenn Output aktiviert)
                async def _delayed_lightbar():
                    if not enable_output:
                        return
                    await asyncio.sleep(0.35)
                    if shared.ps5_connected and shared.ps5_itr_sock is c_itr:
                        shared.lightbar_dirty = True
                        shared.output_event.set()

                lb_task = asyncio.create_task(_delayed_lightbar())

                if not shared.switch_connected:
                    logger.info("PS5 eingeschaltet -> stoße Switch-2-Reconnect an!")
                    shared.reconnect_trigger.set()

                async def _drain_ctl(sock):
                    try:
                        while True:
                            d = await loop.sock_recv(sock, 128)
                            if not d:
                                break
                    except Exception:
                        pass

                ctl_task = asyncio.create_task(_drain_ctl(c_ctl))

                first_logged = False
                pkt_count = 0
                drained_count = 0
                last_log = time.monotonic()

                try:
                    while True:
                        try:
                            data = await asyncio.wait_for(loop.sock_recv(c_itr, 128), timeout=6.0)
                        except asyncio.TimeoutError:
                            logger.warning("PS5-Watchdog: 6s kein Eingabe-Paket -> Verbindung wird sauber zurückgesetzt.")
                            break
                        if not data:
                            logger.warning("PS5 DualSense getrennt (EOF).")
                            break
                        while True:
                            try:
                                newer = c_itr.recv(128, socket.MSG_DONTWAIT)
                                if not newer:
                                    break
                                data = newer
                                drained_count += 1
                            except BlockingIOError:
                                break
                        if not first_logged:
                            logger.info("Erstes DualSense-Paket (%d Bytes): %s", len(data), data[:16].hex(" "))
                            first_logged = True
                        apply_dualsense_report(data, shared, swap_ab=swap_ab)
                        pkt_count += 1
                        now = time.monotonic()
                        if now - last_log >= 60.0:
                            logger.info(
                                "PS5->Switch aktiv: %d angewendet (+%d gedraint)/60s | Rumble-Updates=%d (Switch verbunden=%s)",
                                pkt_count, drained_count, shared.rumble_events, shared.switch_connected,
                            )
                            pkt_count = 0
                            drained_count = 0
                            shared.rumble_events = 0
                            last_log = now
                finally:
                    lb_task.cancel()
                    ctl_task.cancel()
                    shared.ps5_connected = False
                    shared.ps5_itr_sock = None
                    if shared.controller_state is not None:
                        shared.controller_state.button_state.clear()
                        shared.controller_state.l_stick_state.set_center()
                        shared.controller_state.r_stick_state.set_center()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("PS5-Verbindung unterbrochen (%s) — warte weiter auf PS-Taste...", e)
                await asyncio.sleep(0.5)
            finally:
                for s in (c_itr, c_ctl):
                    if s is not None:
                        try:
                            s.close()
                        except Exception:
                            pass
    finally:
        srv_ctl.close()
        srv_itr.close()


async def try_switch_reconnect(loop, switch_adapter_mac: str, switch_mac: str, factory):
    hid = HidDevice(device_id=switch_adapter_mac)
    hid.powered(True)
    hid.discoverable(False)
    await hid.set_name(Controller.PRO_CONTROLLER.device_name())
    await hid.set_class()

    def _do_reconnect():
        c_ctl = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        c_itr = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        c_ctl.settimeout(5.0)
        c_itr.settimeout(5.0)
        try:
            c_ctl.bind((hid.address, 0))
            c_itr.bind((hid.address, 0))
            c_ctl.connect((switch_mac, 17))
            c_itr.connect((switch_mac, 19))
            c_ctl.setblocking(False)
            c_itr.setblocking(False)
            return c_ctl, c_itr
        except Exception:
            c_ctl.close()
            c_itr.close()
            raise

    transport = protocol = empty_task = None
    try:
        c_ctl, c_itr = await loop.run_in_executor(None, _do_reconnect)
        logger.info("L2CAP (PSM 17+19) offen, warte auf Switch-Handshake...")
        protocol = factory()
        transport = L2CAP_Transport(loop, protocol, c_itr, c_ctl, 50)
        protocol.connection_made(transport)
        empty_task = asyncio.create_task(_send_empty_input_reports(transport))
        await asyncio.wait_for(protocol.wait_for_output_report(), timeout=6.0)
        empty_task.cancel()
        logger.info("Direkter Reconnect zur Switch 2 ERFOLGREICH!")
        return transport, protocol
    except Exception as rec_err:
        logger.info("Direkter Reconnect nicht bereit (%s).", rec_err)
        if empty_task is not None:
            empty_task.cancel()
        if transport is not None:
            try:
                await transport.close()
            except Exception:
                pass
        return None, None


async def wait_pairing_or_trigger(switch_adapter_mac: str, factory, trigger_event: asyncio.Event):
    pairing_task = asyncio.create_task(create_hid_server(factory, device_id=switch_adapter_mac))
    trigger_task = asyncio.create_task(trigger_event.wait())
    done, pending = await asyncio.wait({pairing_task, trigger_task}, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass
    if pairing_task in done:
        return pairing_task.result()
    return None, None


async def switch_loop(switch_adapter_mac: str, switch_mac: str | None, shared: SharedState, enable_rumble: bool = False):
    loop = asyncio.get_running_loop()

    try:
        HidDevice.register_sdp_record(PROFILE_PATH)
        logger.info("HID-SDP-Record für Switch registriert.")
    except dbus.exceptions.DBusException:
        pass

    if switch_mac:
        shared.reconnect_trigger.set()

    while True:
        transport = protocol = None
        try:
            spi_flash = FlashMemory()
            factory = controller_protocol_factory(Controller.PRO_CONTROLLER, spi_flash=spi_flash)

            if switch_mac and shared.reconnect_trigger.is_set():
                shared.reconnect_trigger.clear()
                logger.info("Versuche schnellen Reconnect zur Switch %s über %s ...", switch_mac, switch_adapter_mac)
                transport, protocol = await try_switch_reconnect(loop, switch_adapter_mac, switch_mac, factory)

            if transport is None:
                logger.info("Warte im Pairing-Modus auf Switch über %s (oder PS5-Trigger für Reconnect)...", switch_adapter_mac)
                transport, protocol = await wait_pairing_or_trigger(switch_adapter_mac, factory, shared.reconnect_trigger)
                if transport is None:
                    continue

            if enable_rumble:
                protocol.set_rumble_callback(shared.on_switch_rumble)

            controller_state = protocol.get_controller_state()
            await asyncio.wait_for(controller_state.connect(), timeout=15.0)
            peer = transport.get_extra_info("peername")
            logger.info("Switch 2 VERBUNDEN! Peer=%s", peer)

            await asyncio.sleep(0.5)
            await button_push(controller_state, "l", "r", sec=0.25)

            shared.controller_state = controller_state
            shared.set_switch_connected(True)
            logger.info("Switch 2 BEREIT für Live-Eingaben + Vibration! (PS5 verbunden=%s)", shared.ps5_connected)

            while protocol.transport is not None:
                reader = transport.get_reader()
                if reader is not None and reader.done():
                    logger.warning(
                        "Switch-2-Reader beendet (%s) — gehe zurück in Bereitschaft.",
                        reader.exception() if not reader.cancelled() else "cancelled",
                    )
                    break
                await asyncio.sleep(0.5)
            logger.warning("Switch 2 getrennt — zurück in Bereitschaft.")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Switch-Emulation Fehler (%s) — Neustart in 2s...", e)
            await asyncio.sleep(2.0)
        finally:
            shared.set_switch_connected(False)
            shared.controller_state = None
            if transport is not None and protocol is not None and protocol.transport is not None:
                try:
                    await transport.close()
                except Exception:
                    pass


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--switch-adapter", default="AA:BB:CC:DD:EE:01", help="BT MAC für Switch-Emulation")
    parser.add_argument("--ps5-adapter", default="AA:BB:CC:DD:EE:02", help="BT MAC für PS5 DualSense")
    parser.add_argument("--ps5-mac", default="11:22:33:44:55:66", help="MAC des PS5 DualSense")
    parser.add_argument("--switch-mac", default="", help="Switch MAC für schnellen Reconnect")
    parser.add_argument("--swap-ab", action="store_true", help="Kreuz=A, Kreis=B statt Nintendo-Position")
    parser.add_argument("--enable-rumble", action="store_true", help="Vibration/Lightbar-Output zum PS5 aktivieren (Standard: aus für max. Stabilität)")
    args = parser.parse_args()

    start_agent_thread()
    shared = SharedState()

    tasks = [
        dualsense_server_loop(args.ps5_adapter, args.ps5_mac, shared, swap_ab=args.swap_ab, enable_output=args.enable_rumble),
        switch_loop(args.switch_adapter, args.switch_mac, shared, enable_rumble=args.enable_rumble),
    ]
    if args.enable_rumble:
        tasks.append(dualsense_output_sender(shared))

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
