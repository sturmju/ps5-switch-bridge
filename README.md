# PS5 DualSense to Nintendo Switch / Switch 2 Bluetooth Bridge

A pure-software Bluetooth bridge that connects a **Sony PlayStation 5 DualSense** wireless controller to a **Nintendo Switch / Switch 2** as an emulated **Switch Pro Controller** — running either on a pocket-sized **$30 OpenWrt travel router** (**GL.iNet GL-MT300N-V2 "Mango"**) or on any Linux PC / Raspberry Pi.

No microcontroller flashing, no proprietary adapter needed — just Linux, BlueZ, Python 3, and two standard Bluetooth 4.0+ USB dongles.

> **Why this exists & Making-of:** Built in a single Christmas afternoon together with an AI coding agent after hitting the known DualSense (`CFI-ZCT2W`) reconnect bug on the 8BitDo USB Wireless Adapter 2. Read the [short story on LinkedIn](https://lnkd.in/p/epv3zP8R) or browse the [full timestamped development & debugging log (German)](https://sturmju.github.io/ps5-switch-bridge/entstehung.html) with latency measurements and troubleshooting details.

![Architecture Diagram](docs/architecture.svg)

## Highlights

- **Low latency (~16–18 ms median end-to-end):** ~1 frame at 60 fps, measured on a 580 MHz MIPS Mango router.
- **60 Hz synchronized polling & zero bufferbloat:**
  - The DualSense streams ~650–750 input reports/sec over Bluetooth. Instead of waking Python on every packet, the OpenWrt edition drains the L2CAP socket once right before each 60 Hz Switch frame, keeping only the latest state and skipping unchanged frames (~35% CPU on a single-core 580 MHz MIPS CPU).
  - Outgoing Switch 2 L2CAP writes inspect the kernel send queue via `ioctl(TIOCOUTQ)` and drop stale periodic `0x30` reports instead of building up Bluetooth bufferbloat during RF dips.
- **Seamless daily use:**
  - Press the **PS button** to wake the bridge and automatically reconnect to your Switch 2.
  - Hold **Create + Options** for 1 second to manually trigger a Switch 2 reconnect from the couch.
- **Self-healing OpenWrt watchdog:**
  - Auto-starts on power-on and runs 100% offline — power it from any USB charger, power bank, or Switch dock / TV USB port.
  - Monitors `dbus`, `bluetoothd`, the bridge process, and `PSCAN` state, and runs a non-intrusive `hciconfig version` health check every minute — automatically performing a targeted USB port reset (`authorized 0 -> 1`) if a Bluetooth dongle ever locks up (`tx timeout`).

## Measured Performance (GL.iNet GL-MT300N-V2 "Mango", 580 MHz MIPS)

| Metric | 11-Byte Read-Only Mode (Default) | 79-Byte Mode (LED/Rumble Enabled) |
| :--- | :--- | :--- |
| PS5 ↔ Bridge Bluetooth Ping | **6.1 ms** median (0% loss) | 6.1–8.6 ms (0% loss) |
| Bridge ↔ Switch 2 Bluetooth Ping | **9.8 ms** median (0% loss) | ~10–25 ms |
| PS5 Input Bandwidth | **~8 KB/s** (11 B/pkt) | ~50 KB/s (79 B/pkt) |
| Switch 2 Frame Rate / Drops | **~60 Hz, 0.0% drops** | ~45 Hz, ~15–25% drops on MIPS/shared hub |
| Router CPU Usage | **~35%** (52% idle) | ~42–65% |
| Router RAM / USB Storage | **15 MB RAM / 21 MB Extroot** | 15 MB RAM / 21 MB Extroot |

## Recommended Hardware & Where to Buy

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/setup-switch2-christmas.jpg" alt="GL.iNet Mango standalone setup next to the Nintendo Switch 2 dock" width="100%"><br>
      <em>In action next to the Nintendo Switch 2 dock (USB-powered) with a passive 4-port hub, two Bluetooth 4.0 dongles, and an Extroot USB drive.</em>
    </td>
    <td width="50%" align="center">
      <img src="docs/hardware-mango.jpg" alt="Close-up of the GL.iNet Mango with USB hub, two Bluetooth 4.0 dongles, and USB flash drive" width="100%"><br>
      <em>Close-up: GL.iNet GL-MT300N-V2 ("Mango"), passive 4-port USB hub, two Bluetooth 4.0 adapters, and a USB flash drive for OpenWrt Extroot.</em>
    </td>
  </tr>
</table>

### 1. Travel Router (for the portable standalone setup)
- **GL.iNet GL-MT300N-V2 ("Mango")** (~$25–35 · 580 MHz MediaTek MT7628NN, 128 MB RAM, 16 MB Flash, OpenWrt 22.03 pre-installed, 5 V Micro-USB power, ~40 g):
  - Official GL.iNet product page: https://www.gl-inet.com/products/gl-mt300n-v2/
  - Amazon (DE): https://www.amazon.de/dp/B073TSK26W
  - Amazon (US): https://www.amazon.com/dp/B073TSK26W
- **Plus:** Any simple passive **4-port USB 2.0 hub** and any spare **USB flash drive** (4 GB+ — Extroot uses only ~21 MB total, because the Mango's 16 MB internal flash only leaves ~1.9 MB writable).

*(Alternatively, skip the router and run `nuc/` on any existing Linux PC, Mini-PC, or Raspberry Pi.)*

### 2. USB Bluetooth Adapters (2× required)

| Adapter | Chipset | BT Version | Compatibility | Link |
| :--- | :--- | :--- | :--- | :--- |
| **ASUS USB-BT400** *(Best for Mango/OpenWrt)* | Broadcom `BCM20702A0` | BT 4.0 + BLE | **Plug-and-Play** on OpenWrt Kernel 5.10 **and** modern Linux; unique MACs, very reliable | https://www.amazon.de/dp/B00DJ83070 |
| **ASUS USB-BT500** *(Best for modern Linux PC)* | Realtek `RTL8761B` | BT 5.0 + BLE | **Plug-and-Play** on Kernel 5.15+; on OpenWrt 22.03 (Kernel 5.10) needs `rtl8761b` firmware blobs | https://www.amazon.de/dp/B08DFBNG7F |
| Generic CSR8510 A10 *(Budget / Caveats)* | CSR8510 A10 (`0a12:0001`) | BT 4.0 + BLE | Works out of the box on Kernel 5.10, **but** many cheap units are clones with duplicate factory MACs and occasional `tx timeout` lockups (handled by `watchdog.sh`) | Widely available |

**What to avoid:**
- **Old Bluetooth 2.1 dongles:** Rejected by the Switch 2 (requires BT 4.0+ Secure Connections).
- **Brand-new BT 5.3 / 5.4 dongles (e.g., TP-Link UB500 v2 / ATS2851 / Barrot)** on OpenWrt 22.03 (Kernel 5.10): Often require Linux Kernel 6.x drivers/firmware.

### Why Two Bluetooth Adapters?

While theoretically possible on a single high-end adapter, two separate USB dongles are strongly preferred for three reasons:
1. **No role/port collision:** Emulating a Switch Pro Controller requires advertising as a gamepad (`0x002508` + Switch HID SDP) and listening on L2CAP PSM 17/19 during pairing — the exact same PSM 17/19 ports the DualSense connects to. Separating adapters avoids multiplexing both roles on one radio.
2. **Lower latency & zero jitter:** The DualSense streams ~700 packets/sec while the Switch 2 expects steady 60 Hz frames. Giving each link its own radio and HCI ACL buffer eliminates radio time-slicing contention.
3. **Independent recovery:** If the PS5 dongle locks up, the watchdog can USB-reset it independently without disturbing the Switch 2 link.

### Can I Connect Multiple Controllers (Multiplayer)?

Yes! The Nintendo Switch identifies each Pro Controller by its own Bluetooth MAC address, so you need **one Switch-side Bluetooth dongle per emulated controller**. On the PS5 side, a single quality adapter (e.g., ASUS USB-BT400/BT500) can easily handle 2–4 controllers in 11-byte mode (~8 KB/s each) — or even simpler, give each controller its own dedicated adapter pair and run multiple instances of the bridge in parallel with zero code changes.
- **Mango router:** Up to ~2 controllers (single-core 580 MHz CPU uses ~35% per controller; use a powered USB hub for 3–4 dongles).
- **Linux PC / Raspberry Pi:** Easily handles 2–4 controllers simultaneously.

## Button Mapping (Default: Nintendo Layout)

| DualSense | Switch Pro Controller |
| :--- | :--- |
| Circle / Cross | A / B *(pass `--swap-ab` to swap)* |
| Triangle / Square | X / Y |
| L1 / R1 | L / R |
| L2 / R2 | ZL / ZR |
| Options / Create | + / − |
| PS Button | Home |
| Touchpad Click | Capture |
| **Hold Create + Options (1s)** | Trigger Switch 2 Reconnect |

## Quick Start: OpenWrt (Mango / Extroot)

1. **Set up Extroot** on a USB flash drive (`/overlay`), since a 16 MB router flash cannot hold Python 3 + BlueZ daemon.
2. **Install packages:**
   ```sh
   opkg update
   opkg install kmod-bluetooth dbus dbus-utils bluez-daemon bluez-utils bluez-utils-extra \
     python3-light python3-asyncio python3-logging python3-xml python3-ctypes python3-uuid
   ```
   Also place pure-Python [`dbus-next`](https://github.com/altdesktop/python-dbus-next) (MIT licensed, v0.2.3+) alongside `mango/ps5_switch_bridge.py` (requires Python 3.10+, no C extensions or GLib needed).
3. **Disable BlueZ input plugin:** Edit `/etc/init.d/bluetoothd` so `bluetoothd` starts with `-n --noplugin=input`.
4. **Copy files** from `mango/` to `/opt/ps5-switch-bridge/`, configure your adapter & controller MACs in `/etc/init.d/ps5-switch-bridge` (including `stop_service`) and `watchdog.sh`, and enable services:
   ```sh
   /etc/init.d/dbus enable
   /etc/init.d/bluetoothd enable
   /etc/init.d/ps5-switch-bridge enable
   ```
5. **Pair the DualSense once** (put DualSense in pairing mode by holding Create + PS for 5 seconds until it blinks blue rapidly):
   ```sh
   python3 /opt/ps5-switch-bridge/pair_ps5.py <PS5_ADAPTER_MAC> <DUALSENSE_MAC>
   ```
6. **Pair the Switch 2 once:** Start the bridge, open **Controllers → Change Grip/Order** on the Switch 2, and wait a few seconds for the emulated Pro Controller to appear. Add `--switch-mac <SWITCH_MAC>` to your init script afterwards for instant auto-reconnect.
7. **Enable self-healing watchdog (recommended):** Add to `/etc/crontabs/root`:
   ```cron
   * * * * * /opt/ps5-switch-bridge/watchdog.sh
   ```

## Quick Start: Linux / systemd (`nuc/`)

1. **Install system dependencies:**
   ```bash
   sudo apt install bluez python3-dbus python3-gi python3-venv
   ```
2. **Disable BlueZ input plugin:** Copy `nuc/no-input.conf` to `/etc/systemd/system/bluetooth.service.d/no-input.conf`, then `sudo systemctl daemon-reload && sudo systemctl restart bluetooth`.
3. **Set up Python venv** (`--system-site-packages`) with `aioconsole` and `setuptools` (Python 3.10+), copy `nuc/` to `/usr/local/lib/ps5-switch-bridge/`.
4. **Pair DualSense:**
   ```bash
   /usr/local/lib/ps5-switch-bridge/venv/bin/python /usr/local/lib/ps5-switch-bridge/pair_ps5.py <PS5_ADAPTER_MAC> <DUALSENSE_MAC>
   ```
5. **Configure & start service:** Edit adapter/device MACs in `nuc/ps5-switch-bridge.service`, copy to `/etc/systemd/system/`, and run `sudo systemctl enable --now ps5-switch-bridge.service`.

## Technical Notes & Pitfalls

- **DualSense 11-Byte vs. 79-Byte Bluetooth Mode:** By default, a DualSense over Bluetooth sends compact 11-byte `0x01` input reports (~8 KB/s). The moment *any* `0x31` output report (lightbar or rumble) is sent to the controller, it permanently switches to 79-byte `0x31` reports (~50 KB/s) for the remainder of the session. On low-power routers or shared USB hubs, this 6× bandwidth jump causes Switch frame drops; therefore output reports are disabled by default (opt-in via `--enable-rumble`).
- **BlueZ 5.72+ Device Class Reset:** Modern BlueZ resets the Bluetooth device class back to Computer after enabling `Discoverable`. Both versions explicitly re-apply `0x002508` (Gamepad) after making the adapter discoverable.
- **2.4 GHz Interference:** Avoid plugging a scanning Wi-Fi USB dongle directly next to the Bluetooth adapters in the same USB hub — background Wi-Fi scans can spike Bluetooth latency from ~10 ms to >1,000 ms.
- **DualSense `0x01` Byte 7 Counter:** Bits 2–7 of payload byte 7 are a 6-bit rolling packet counter (only bit 0 = PS, bit 1 = Touchpad Click). Never map bit 2 (`0x04`) to Capture!
- **Security Note (Pairing Mode):** Both bridge scripts register a `NoInputNoOutput` BlueZ auto-accept agent and keep the PS5 adapter pairable for convenience. Intended for trusted home/private environments; if using on a shared Linux PC, note that the default agent applies system-wide while the bridge is running.

## Making-of & Background

- **Background story (LinkedIn):** https://lnkd.in/p/epv3zP8R
- **Full timestamped development & debugging log (German, live):** https://sturmju.github.io/ps5-switch-bridge/entstehung.html — includes Bluetooth ping & bandwidth measurement charts (`docs/making-of/`), the 2.4 GHz interference discovery, the 191 KB bufferbloat fix, the 11-byte vs. 79-byte rumble experiment, and the MIPS CPU optimization on the GL.iNet Mango.
- **Triggering 8BitDo Adapter 2 / DualSense `CFI-ZCT2W` bug reports:** [r/8bitdo Aug 2026](https://www.reddit.com/r/8bitdo/comments/1vh82sy/usb_adapter_2_not_working_dualsense_to_switch_2/), [r/8bitdo Oct 2026](https://www.reddit.com/r/8bitdo/comments/1xee5bw/dualsense_not_pairing_on_switch_2_usb_adapter_2/), [r/Controller Dec 2026](https://www.reddit.com/r/Controller/comments/1yoonsm/new_dualsense_wont_pair_with_8bitdo_adapter_2/).

## License & Credits

- **Copyright (C) 2026 sturmju** — Licensed under the **GNU General Public License v3.0 (GPL-3.0)** (see `LICENSE`).
- Switch Pro Controller emulation is based on [joycontrol](https://github.com/mart1nro/joycontrol) (GPL-3.0, by mart1nro), **modified in December 2026** to add:
  - Pure-Python `dbus-next` port for OpenWrt/MIPS (`mango/joycontrol/joycontrol/{device.py,server.py}`)
  - BlueZ 5.72+ device class (`0x002508`) re-application after `Discoverable`
  - Steady 60 Hz pacing without double-packet bursts + `pre_write_callback` & optional rumble callback (`protocol.py`)
  - L2CAP `ioctl(TIOCOUTQ)` anti-bufferbloat frame dropping (`transport.py`)
- Uses [`dbus-next`](https://github.com/altdesktop/python-dbus-next) (MIT License) on OpenWrt.
- Protocol references: [Nintendo_Switch_Reverse_Engineering](https://github.com/dekuNukem/Nintendo_Switch_Reverse_Engineering) and Linux kernel `drivers/hid/hid-playstation.c`.
