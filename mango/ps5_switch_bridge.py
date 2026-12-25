#!/usr/bin/env python3
"""
PS5 DualSense -> Nintendo Switch 2 Bluetooth-Bridge (OpenWrt / Mango Edition).
Optimiert für Single-Core MIPS (GL-MT300N-V2):
- Reines Python (dbus-next + asyncio)
- 60-Hz-synchronisiertes PS5-Draining direkt vor jedem Switch-Frame (minimale Latenz & CPU-Last)
- Change-Detection (überspringt identische Controller-Frames)
- Kaltstart-Warteschleife auf beide USB-Bluetooth-Adapter
- 6-s-PS5-Watchdog + automatische PSCAN-/Disconnect-Erholung + Auto-Reconnect
- Optionales DualSense-Output (Lightbar + Switch-Rumble per --enable-rumble)
"""
import argparse
import asyncio
import logging
import os
import socket
import struct
import subprocess
import sys
import time
import zlib

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "joycontrol"))

from dbus_next import Message, MessageType
from dbus_next.service import ServiceInterface, method

from joycontrol.controller import Controller
from joycontrol.controller_state import button_push
from joycontrol.device import HidDevice, get_system_bus
from joycontrol.memory import FlashMemory
from joycontrol.protocol import controller_protocol_factory
from joycontrol.server import PROFILE_PATH, _send_empty_input_reports, create_hid_server
from joycontrol.transport import L2CAP_Transport

AGENT_PATH = "/bridge/bt_agent"

COLOR_SWITCH_CONNECTED = (0, 190, 45)
COLOR_WAITING_SWITCH = (0, 65, 220)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("ps5_bridge")


class AutoAcceptAgent(ServiceInterface):
    def __init__(self):
        super().__init__("org.bluez.Agent1")

    @method()
    def Release(self):
        pass

    @method()
    def AuthorizeService(self, device: "o", uuid: "s"):
        logger.info("Agent: AuthorizeService %s %s -> ACCEPT", device, uuid)

    @method()
    def RequestPinCode(self, device: "o") -> "s":
        return "0000"

    @method()
    def RequestPasskey(self, device: "o") -> "u":
        return 0

    @method()
    def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
        pass

    @method()
    def DisplayPinCode(self, device: "o", pincode: "s"):
        pass

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u"):
        logger.info("Agent: RequestConfirmation %s %06u -> ACCEPT", device, passkey)

    @method()
    def RequestAuthorization(self, device: "o"):
        logger.info("Agent: RequestAuthorization %s -> ACCEPT", device)

    @method()
    def Cancel(self):
        pass


async def register_agent():
    bus = await get_system_bus()
    agent = AutoAcceptAgent()
    bus.export(AGENT_PATH, agent)
    for member, sig, body in [
        ("RegisterAgent", "os", [AGENT_PATH, "NoInputNoOutput"]),
        ("RequestDefaultAgent", "o", [AGENT_PATH]),
    ]:
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path="/org/bluez",
                interface="org.bluez.AgentManager1",
                member=member,
                signature=sig,
                body=body,
            )
        )
        if reply.message_type == MessageType.ERROR:
            logger.warning("Agent %s warning: %s %s", member, reply.error_name, reply.body)
    logger.info("BlueZ AutoAcceptAgent (NoInputNoOutput) registriert")
    return agent


async def wait_for_adapters(adapter_macs, timeout_s: float = 45.0):
    """Wartet beim Kaltstart, bis beide USB-Bluetooth-Adapter in BlueZ sichtbar sind."""
    wanted = {m.upper() for m in adapter_macs}
    deadline = time.monotonic() + timeout_s
    bus = await get_system_bus()
    while True:
        found = set()
        try:
            reply = await bus.call(
                Message(
                    destination="org.bluez",
                    path="/",
                    interface="org.freedesktop.DBus.ObjectManager",
                    member="GetManagedObjects",
                )
            )
            if reply.message_type == MessageType.METHOD_RETURN and reply.body:
                for _, ifaces in reply.body[0].items():
                    a = ifaces.get("org.bluez.Adapter1")
                    if a and "Address" in a:
                        found.add(str(a["Address"].value).upper())
        except Exception as e:
            logger.debug("Warte auf BlueZ-Adapter: %s", e)

        missing = wanted - found
        if not missing:
            logger.info("Alle BT-Adapter bereit: %s", sorted(wanted))
            return
        if time.monotonic() >= deadline:
            logger.warning("Adapter-Timeout — fehlend: %s (vorhanden: %s)", sorted(missing), sorted(found))
            return
        logger.info("Warte auf BT-Adapter %s ...", sorted(missing))
        await asyncio.sleep(2.0)


def ensure_pscan(hci_name: str):
    """Stellt sicher, dass der PS5-Adapter auf eingehende Verbindungen lauscht (PSCAN)."""
    try:
        subprocess.run(["hciconfig", hci_name, "pscan"], timeout=4, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def cleanup_ps5_acl(hci_name: str, peer_mac: str):
    """Trennt eine ggf. hängen gebliebene ACL-Verbindung sauber, damit PSCAN wieder greift."""
    if not peer_mac:
        return
    try:
        subprocess.run(["hcitool", "-i", hci_name, "dc", peer_mac], timeout=4, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def decode_switch_rumble_4b(b0: int, b1: int, b2: int, b3: int):
    if (b1 & 0xFE) == 0 and (b3 & 0x7F) <= 0x40 and (b2 & 0x80) == 0:
        return 0.0, 0.0
    hf_raw = b1 & 0xFE
    hf = min(1.0, hf_raw / 200.0) if hf_raw > 0 else 0.0
    lf_raw = (b3 & 0x7F) - 0x40
    if lf_raw < 0:
        lf = 0.0
    else:
        lf_val = lf_raw + (0.5 if (b2 & 0x80) else 0.0)
        lf = min(1.0, lf_val / 50.0)
    return hf, lf


def decode_switch_rumble_8b(rumble_bytes):
    if not rumble_bytes or len(rumble_bytes) < 8:
        return 0, 0
    hf_l, lf_l = decode_switch_rumble_4b(rumble_bytes[0], rumble_bytes[1], rumble_bytes[2], rumble_bytes[3])
    hf_r, lf_r = decode_switch_rumble_4b(rumble_bytes[4], rumble_bytes[5], rumble_bytes[6], rumble_bytes[7])
    left_f = max(lf_l, lf_r * 0.75, hf_l * 0.55)
    right_f = max(hf_r, hf_l * 0.75, lf_r * 0.65)

    def to_u8(val: float) -> int:
        if val <= 0.02:
            return 0
        boosted = min(1.0, val ** 0.75)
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
    buf = bytearray(78)
    buf[0] = 0x31
    buf[1] = (seq & 0x0F) << 4
    buf[2] = 0x10
    if update_rumble:
        buf[3] |= 0x03
        buf[5] = max(0, min(255, int(motor_right)))
        buf[6] = max(0, min(255, int(motor_left)))
    if lightbar_setup:
        buf[41] |= 0x02
        buf[44] = 0x02
    if lightbar_rgb is not None:
        r, g, b = lightbar_rgb
        buf[4] |= 0x04
        buf[47] = max(0, min(255, int(r)))
        buf[48] = max(0, min(255, int(g)))
        buf[49] = max(0, min(255, int(b)))
    crc = zlib.crc32(b"\xA2" + bytes(buf[:74])) & 0xFFFFFFFF
    struct.pack_into("<I", buf, 74, crc)
    return b"\xA2" + bytes(buf)


def scale_stick(raw_x: int, raw_y: int, stick_state, cal, deadzone: int = 5):
    dx_raw = raw_x - 128
    dy_raw = 128 - raw_y

    if -deadzone <= dx_raw <= deadzone:
        h = cal.h_center
    elif dx_raw > 0:
        h = int(cal.h_center + (dx_raw / 127.0) * cal.h_max_above_center)
    else:
        h = int(cal.h_center + (dx_raw / 128.0) * cal.h_max_below_center)

    if -deadzone <= dy_raw <= deadzone:
        v = cal.v_center
    elif dy_raw > 0:
        v = int(cal.v_center + (dy_raw / 127.0) * cal.v_max_above_center)
    else:
        v = int(cal.v_center + (dy_raw / 128.0) * cal.v_max_below_center)

    if h < 0:
        h = 0
    elif h > 4095:
        h = 4095
    if v < 0:
        v = 0
    elif v > 4095:
        v = 4095
    stick_state.set_h(h)
    stick_state.set_v(v)


def parse_dualsense_report(data: bytes):
    n = len(data)
    if n < 10:
        return None
    off = 1 if data[0] == 0xA1 else 0
    report_id = data[off]
    if report_id == 0x01 and n >= off + 10:
        return (
            data[off + 1], data[off + 2], data[off + 3], data[off + 4],
            data[off + 5], data[off + 6], data[off + 7] & 0x03, data[off + 8], data[off + 9],
        )
    if report_id == 0x31 and n >= off + 12:
        return (
            data[off + 2], data[off + 3], data[off + 4], data[off + 5],
            data[off + 9], data[off + 10], data[off + 11] & 0x03, data[off + 6], data[off + 7],
        )
    return None


class SharedState:
    def __init__(self, swap_ab: bool = False, enable_rumble: bool = False):
        self.controller_state = None
        self.switch_protocol = None
        self._l_cal = None
        self._r_cal = None
        self.ps5_connected = False
        self.switch_connected = False
        self.reconnect_trigger = asyncio.Event()
        self.swap_ab = swap_ab
        self.enable_rumble = enable_rumble
        self._combo_since = 0.0
        self._combo_fired = False

        self.ps5_itr_sock = None
        self.ps5_eof = False
        self.ps5_last_pkt = 0.0
        self.ps5_first_logged = False
        self.ps5_last_len = 0
        self._last_parsed = None
        self._last_l = None
        self._last_r = None
        self._last_btns = None
        self.stat_applied = 0
        self.stat_skipped = 0
        self.stat_drained = 0
        self.stat_rx_bytes = 0
        self.stat_rx_pkts = 0

        self.ps5_output_seq = 0
        self.rumble_left = 0
        self.rumble_right = 0
        self.rumble_dirty = False
        self.rumble_last_nonzero = 0.0
        self.rumble_sent = 0
        self.lightbar_setup_done = False

    def set_controller_state(self, cs):
        self.controller_state = cs
        if cs is not None:
            self._l_cal = cs.l_stick_state.get_calibration()
            self._r_cal = cs.r_stick_state.get_calibration()
            self._last_parsed = None
            self._last_l = None
            self._last_r = None
            self._last_btns = None
        else:
            self._l_cal = None
            self._r_cal = None

    def send_ps5_output(self, motor_left=0, motor_right=0, update_rumble=False, lightbar_rgb=None):
        sock = self.ps5_itr_sock
        if sock is None or not self.ps5_connected:
            return False
        setup = lightbar_rgb is not None and not self.lightbar_setup_done
        pkt = build_dualsense_bt_output_0x31(
            seq=self.ps5_output_seq,
            motor_left=motor_left,
            motor_right=motor_right,
            update_rumble=update_rumble,
            lightbar_rgb=lightbar_rgb,
            lightbar_setup=setup,
        )
        self.ps5_output_seq = (self.ps5_output_seq + 1) & 0x0F
        try:
            sock.send(pkt, socket.MSG_DONTWAIT)
            if setup:
                self.lightbar_setup_done = True
            if update_rumble:
                self.rumble_sent += 1
            return True
        except OSError as e:
            logger.warning("PS5-Output-Send Fehler: %s", e)
            return False

    def on_switch_rumble(self, rumble_bytes):
        if not self.enable_rumble:
            return
        ml, mr = decode_switch_rumble_8b(rumble_bytes)
        if ml > 0 or mr > 0:
            self.rumble_last_nonzero = time.monotonic()
        if abs(ml - self.rumble_left) >= 16 or abs(mr - self.rumble_right) >= 16 or (ml == 0 and mr == 0 and (self.rumble_left > 0 or self.rumble_right > 0)):
            self.rumble_left = ml
            self.rumble_right = mr
            self.rumble_dirty = True

    def drain_ps5(self):
        sock = self.ps5_itr_sock
        if sock is None or self.ps5_eof:
            return
        latest = None
        drained = 0
        for _ in range(64):
            try:
                chunk = sock.recv(128, socket.MSG_DONTWAIT)
            except BlockingIOError:
                break
            except OSError:
                self.ps5_eof = True
                return
            if not chunk:
                self.ps5_eof = True
                return
            self.stat_rx_bytes += len(chunk)
            self.stat_rx_pkts += 1
            if latest is not None:
                drained += 1
            latest = chunk

        if latest is None:
            return

        self.ps5_last_pkt = time.monotonic()
        self.stat_drained += drained
        if not self.ps5_first_logged or len(latest) != self.ps5_last_len:
            logger.info("DualSense-Paketformat (%d Bytes): %s", len(latest), latest[:16].hex(" "))
            self.ps5_first_logged = True
            self.ps5_last_len = len(latest)

        parsed = parse_dualsense_report(latest)
        if parsed is None:
            return

        lx, ly, rx, ry, b1, b2, b3, l2_a, r2_a = parsed

        if (b2 & 0x30) == 0x30:
            now = self.ps5_last_pkt
            if self._combo_since == 0.0:
                self._combo_since = now
            elif not self._combo_fired and (now - self._combo_since) >= 1.0:
                self._combo_fired = True
                if not self.switch_connected:
                    logger.info("PS5-Shortcut (Create+Options) -> Switch-2-Reconnect!")
                    self.reconnect_trigger.set()
        else:
            self._combo_since = 0.0
            self._combo_fired = False

        cs = self.controller_state
        if cs is None:
            return

        if parsed == self._last_parsed:
            self.stat_skipped += 1
            return
        self._last_parsed = parsed
        self.stat_applied += 1

        l_xy = (lx, ly)
        if l_xy != self._last_l:
            self._last_l = l_xy
            scale_stick(lx, ly, cs.l_stick_state, self._l_cal)

        r_xy = (rx, ry)
        if r_xy != self._last_r:
            self._last_r = r_xy
            scale_stick(rx, ry, cs.r_stick_state, self._r_cal)

        btns = (b1, b2, b3, l2_a > 30, r2_a > 30)
        if btns != self._last_btns:
            self._last_btns = btns
            bs = cs.button_state
            hat = b1 & 0x0F
            bs.up(hat == 0 or hat == 1 or hat == 7)
            bs.right(hat == 1 or hat == 2 or hat == 3)
            bs.down(hat == 3 or hat == 4 or hat == 5)
            bs.left(hat == 5 or hat == 6 or hat == 7)

            square = bool(b1 & 0x10)
            cross = bool(b1 & 0x20)
            circle = bool(b1 & 0x40)
            triangle = bool(b1 & 0x80)
            if self.swap_ab:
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
            bs.zl(bool(b2 & 0x04) or btns[3])
            bs.zr(bool(b2 & 0x08) or btns[4])
            bs.minus(bool(b2 & 0x10))
            bs.plus(bool(b2 & 0x20))
            bs.l_stick(bool(b2 & 0x40))
            bs.r_stick(bool(b2 & 0x80))
            bs.home(bool(b3 & 0x01))
            bs.capture(bool(b3 & 0x02))


async def dualsense_server_loop(ps5_adapter_mac: str, shared: SharedState):
    loop = asyncio.get_running_loop()

    ps5_dev = await HidDevice.create(device_id=ps5_adapter_mac)
    await ps5_dev.powered(True)
    await ps5_dev.pairable(True)
    ensure_pscan(ps5_dev._adapter_name)

    srv_ctl = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    srv_itr = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    srv_ctl.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_itr.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_ctl.bind((ps5_dev.address, 17))
    srv_itr.bind((ps5_dev.address, 19))
    srv_ctl.listen(2)
    srv_itr.listen(2)
    srv_ctl.setblocking(False)
    srv_itr.setblocking(False)

    logger.info("PS5-Listener BEREIT auf %s (%s, PSM 17/19) — drücke einfach die PS-Taste!", ps5_dev.address, ps5_dev._adapter_name)

    try:
        while True:
            c_ctl = c_itr = None
            peer_mac = None
            watchdog_triggered = False
            try:
                c_ctl, addr1 = await loop.sock_accept(srv_ctl)
                peer_mac = addr1[0] if addr1 else None
                logger.info("PS5 verbunden (PSM 17) von %s", addr1)
                c_itr, addr2 = await asyncio.wait_for(loop.sock_accept(srv_itr), timeout=6.0)
                logger.info("PS5 verbunden (PSM 19) von %s -> DualSense AKTIV!", addr2)
                c_ctl.setblocking(False)
                c_itr.setblocking(False)
                try:
                    c_itr.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                except OSError:
                    pass

                now = time.monotonic()
                shared.ps5_itr_sock = c_itr
                shared.ps5_eof = False
                shared.ps5_last_pkt = now
                shared.ps5_first_logged = False
                shared.ps5_last_len = 0
                shared._last_parsed = None
                shared.stat_applied = 0
                shared.stat_skipped = 0
                shared.stat_drained = 0
                shared.stat_rx_bytes = 0
                shared.stat_rx_pkts = 0
                shared.ps5_output_seq = 0
                shared.lightbar_setup_done = False
                shared.rumble_left = 0
                shared.rumble_right = 0
                shared.rumble_dirty = False
                shared.rumble_sent = 0
                shared.ps5_connected = True

                if not shared.switch_connected:
                    logger.info("PS5 eingeschaltet -> stoße Switch-2-Reconnect an!")
                    shared.reconnect_trigger.set()

                async def _drain_ctl(sock):
                    try:
                        while True:
                            d = await loop.sock_recv(sock, 256)
                            if not d:
                                break
                    except Exception:
                        pass

                ctl_task = asyncio.create_task(_drain_ctl(c_ctl))
                last_log = now
                last_rumble_send = 0.0

                try:
                    while True:
                        if not shared.switch_connected:
                            shared.drain_ps5()
                            await asyncio.sleep(0.03)
                        else:
                            await asyncio.sleep(0.1)

                        if shared.ps5_eof:
                            logger.warning("PS5 DualSense getrennt (EOF).")
                            break

                        now = time.monotonic()

                        if shared.enable_rumble:
                            if (shared.rumble_left > 0 or shared.rumble_right > 0) and (now - shared.rumble_last_nonzero) > 2.5:
                                shared.rumble_left = 0
                                shared.rumble_right = 0
                                shared.rumble_dirty = True
                            if shared.rumble_dirty and (now - last_rumble_send >= 0.1 or (shared.rumble_left == 0 and shared.rumble_right == 0)):
                                shared.rumble_dirty = False
                                shared.send_ps5_output(motor_left=shared.rumble_left, motor_right=shared.rumble_right, update_rumble=True)
                                last_rumble_send = now

                        if (now - shared.ps5_last_pkt) > 6.0:
                            logger.warning("PS5-Watchdog: 6s kein Eingabe-Paket -> Verbindung wird sauber zurückgesetzt.")
                            watchdog_triggered = True
                            break

                        if (now - last_log) >= 60.0:
                            dt = now - last_log
                            kbps = (shared.stat_rx_bytes / 1024.0) / dt
                            hz = shared.stat_rx_pkts / dt
                            logger.info(
                                "PS5->Switch (%.0fs): %.1f pkt/s (%.2f KB/s, %d B/pkt) | %d geändert, %d unverändert (Switch=%s)",
                                dt, hz, kbps, shared.ps5_last_len,
                                shared.stat_applied, shared.stat_skipped, shared.switch_connected,
                            )
                            shared.stat_applied = 0
                            shared.stat_skipped = 0
                            shared.stat_drained = 0
                            shared.stat_rx_bytes = 0
                            shared.stat_rx_pkts = 0
                            shared.rumble_sent = 0
                            last_log = now
                finally:
                    ctl_task.cancel()
                    shared.ps5_connected = False
                    shared.ps5_itr_sock = None
                    if shared.controller_state is not None:
                        shared.controller_state.button_state.clear()
                        shared.controller_state.l_stick_state.set_center()
                        shared.controller_state.r_stick_state.set_center()
                        shared._last_parsed = None
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("PS5-Verbindung unterbrochen (%s) — warte weiter...", e)
                await asyncio.sleep(0.5)
            finally:
                for s in (c_itr, c_ctl):
                    if s is not None:
                        try:
                            s.close()
                        except Exception:
                            pass
                if watchdog_triggered and peer_mac:
                    cleanup_ps5_acl(ps5_dev._adapter_name, peer_mac)
                ensure_pscan(ps5_dev._adapter_name)
    finally:
        srv_ctl.close()
        srv_itr.close()


async def try_switch_reconnect(loop, switch_adapter_mac: str, switch_mac: str, factory):
    hid = await HidDevice.create(device_id=switch_adapter_mac)
    await hid.powered(True)
    await hid.discoverable(False)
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


async def switch_loop(switch_adapter_mac: str, switch_mac: str, shared: SharedState):
    loop = asyncio.get_running_loop()

    try:
        await HidDevice.register_sdp_record(PROFILE_PATH)
        logger.info("HID-SDP-Record für Switch registriert.")
    except Exception as e:
        logger.debug("SDP-Record note: %s", e)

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
                logger.info("Warte im Pairing-Modus auf Switch über %s (oder PS5-Trigger)...", switch_adapter_mac)
                transport, protocol = await wait_pairing_or_trigger(switch_adapter_mac, factory, shared.reconnect_trigger)
                if transport is None:
                    continue

            protocol.set_pre_write_callback(shared.drain_ps5)
            shared.switch_protocol = protocol
            if shared.enable_rumble:
                protocol.set_rumble_callback(shared.on_switch_rumble)

            controller_state = protocol.get_controller_state()
            await asyncio.wait_for(controller_state.connect(), timeout=15.0)
            peer = transport.get_extra_info("peername")
            logger.info("Switch 2 VERBUNDEN! Peer=%s", peer)

            await asyncio.sleep(0.5)
            await button_push(controller_state, "l", "r", sec=0.25)

            shared.set_controller_state(controller_state)
            shared.switch_connected = True
            logger.info("Switch 2 BEREIT für Live-Eingaben! (PS5 verbunden=%s)", shared.ps5_connected)

            while protocol.transport is not None:
                reader = transport.get_reader()
                if reader is not None and reader.done():
                    logger.warning(
                        "Switch-2-Reader beendet (%s) — zurück in Bereitschaft.",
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
            shared.switch_connected = False
            shared.switch_protocol = None
            shared.set_controller_state(None)
            if transport is not None and protocol is not None and protocol.transport is not None:
                try:
                    await transport.close()
                except Exception:
                    pass


async def dry_run_check(switch_adapter_mac: str, ps5_adapter_mac: str):
    await register_agent()
    await wait_for_adapters([switch_adapter_mac, ps5_adapter_mac], timeout_s=15.0)
    sw = await HidDevice.create(device_id=switch_adapter_mac)
    ps = await HidDevice.create(device_id=ps5_adapter_mac)
    logger.info("DRY-RUN OK: Switch-Adapter=%s (%s), PS5-Adapter=%s (%s)", sw.address, sw._adapter_name, ps.address, ps._adapter_name)
    for label, addr in [("Switch", sw.address), ("PS5", ps.address)]:
        s17 = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        s19 = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        try:
            s17.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s19.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s17.bind((addr, 17))
            s19.bind((addr, 19))
            logger.info("DRY-RUN OK: %s-Adapter %s kann L2CAP PSM 17 & 19 frei binden!", label, addr)
        finally:
            s17.close()
            s19.close()
    logger.info("DRY-RUN ERFOLGREICH! Alles bereit (kein Pairing / kein Advertising gestartet).")


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--switch-adapter", default="AA:BB:CC:DD:EE:01", help="BT MAC für Switch-Emulation")
    parser.add_argument("--ps5-adapter", default="AA:BB:CC:DD:EE:02", help="BT MAC für PS5 DualSense")
    parser.add_argument("--switch-mac", default="", help="Bekannte Switch MAC für Auto-Reconnect (leer = erst Pairing)")
    parser.add_argument("--swap-ab", action="store_true", help="Kreuz=A, Kreis=B statt Nintendo-Position")
    parser.add_argument("--enable-rumble", action="store_true", help="Vibration/Output aktivieren (Standard: aus)")
    parser.add_argument("--dry-run", action="store_true", help="Nur Selbsttest ohne Pairing/Advertising")
    args = parser.parse_args()

    if args.dry_run:
        await dry_run_check(args.switch_adapter, args.ps5_adapter)
        return

    await register_agent()
    await wait_for_adapters([args.switch_adapter, args.ps5_adapter], timeout_s=45.0)
    shared = SharedState(swap_ab=args.swap_ab, enable_rumble=args.enable_rumble)
    await asyncio.gather(
        dualsense_server_loop(args.ps5_adapter, shared),
        switch_loop(args.switch_adapter, args.switch_mac, shared),
    )


if __name__ == "__main__":
    asyncio.run(main())
