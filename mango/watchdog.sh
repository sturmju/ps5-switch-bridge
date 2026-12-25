#!/bin/sh
# Selbstheilungs-Watchdog für PS5->Switch2 Bluetooth-Bridge auf dem OpenWrt-Mango
# Läuft jede Minute per crond. Keine Schreibzugriffe ins Flash (Logs nur via syslog/logread).

BRIDGE_BIN="/opt/ps5-switch-bridge/ps5_switch_bridge.py"
PS5_ADAPTER_MAC="AA:BB:CC:DD:EE:02"
SW_ADAPTER_MAC="AA:BB:CC:DD:EE:01"
LOCK_DIR="/tmp/ps5-watchdog.lock"
COOLDOWN_FILE="/tmp/ps5-watchdog.last_reset"
COOLDOWN_SEK=120

# Nur laufen, wenn USB-Extroot mit der Bridge gemountet ist
[ -f "$BRIDGE_BIN" ] || exit 0

# Einfach-Lock gegen Doppelausführung (Busybox-sicher)
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    now_ts=$(date +%s)
    lock_ts=$(cat "$LOCK_DIR/ts" 2>/dev/null || echo 0)
    if [ $((now_ts - lock_ts)) -gt 180 ]; then
        rm -rf "$LOCK_DIR"
        mkdir "$LOCK_DIR" 2>/dev/null || exit 0
    else
        exit 0
    fi
fi
date +%s > "$LOCK_DIR/ts"
trap 'rm -rf "$LOCK_DIR" 2>/dev/null || true' EXIT

log() {
    logger -t ps5-watchdog "$1"
}

can_usb_reset() {
    now=$(date +%s)
    if [ -f "$COOLDOWN_FILE" ]; then
        last=$(cat "$COOLDOWN_FILE" 2>/dev/null || echo 0)
        diff=$((now - last))
        [ "$diff" -lt "$COOLDOWN_SEK" ] && return 1
    fi
    return 0
}

usb_reset_hci() {
    hci="$1"
    reason="$2"
    if ! can_usb_reset; then
        log "USB-Reset für $hci ($reason) wegen Cooldown übersprungen"
        return 0
    fi
    devlink=$(readlink -f "/sys/class/bluetooth/$hci/device/.." 2>/dev/null || true)
    usbdev=$(basename "$devlink" 2>/dev/null || true)
    if [ -z "$usbdev" ] || [ ! -f "/sys/bus/usb/devices/$usbdev/authorized" ]; then
        log "Kein USB-Pfad für $hci gefunden ($reason)"
        return 1
    fi
    vid=$(cat "/sys/bus/usb/devices/$usbdev/idVendor" 2>/dev/null || true)
    pid=$(cat "/sys/bus/usb/devices/$usbdev/idProduct" 2>/dev/null || true)
    # Sicherheits-Guard: NUR bekannte USB-BT-Dongles resetten (CSR8510, ASUS BT400, ASUS BT500), niemals USB-Hub oder Extroot-Stick!
    case "$vid:$pid" in
        0a12:0001|0b05:17cb|0b05:190e) ;;
        *)
            log "ABBRUCH USB-Reset: $usbdev ist kein bekannter BT-Dongle ($vid:$pid)"
            return 1
            ;;
    esac

    date +%s > "$COOLDOWN_FILE"
    log "Starte gezielten USB-Reset für $hci ($usbdev, $vid:$pid) — Grund: $reason"
    /etc/init.d/ps5-switch-bridge stop >/dev/null 2>&1 || true
    echo 0 > "/sys/bus/usb/devices/$usbdev/authorized"
    sleep 1
    echo 1 > "/sys/bus/usb/devices/$usbdev/authorized"
    sleep 2
    /etc/init.d/bluetoothd restart >/dev/null 2>&1 || true
    sleep 2
    /etc/init.d/ps5-switch-bridge start >/dev/null 2>&1 || true
    log "USB-Reset für $hci abgeschlossen, Bluetooth & Bridge neu gestartet"
}

# 1. Basis-Dienste prüfen (dbus -> bluetoothd -> bridge)
if ! pidof dbus-daemon >/dev/null 2>&1; then
    log "dbus-daemon lief nicht — starte neu"
    /etc/init.d/dbus start >/dev/null 2>&1 || true
    sleep 2
fi

if ! pidof bluetoothd >/dev/null 2>&1; then
    log "bluetoothd lief nicht — starte neu"
    /etc/init.d/bluetoothd start >/dev/null 2>&1 || true
    sleep 2
fi

if ! grep -ql "ps5_switch_bridge.py" /proc/[0-9]*/cmdline 2>/dev/null; then
    log "ps5-switch-bridge lief nicht — starte neu"
    /etc/init.d/ps5-switch-bridge start >/dev/null 2>&1 || true
    sleep 4
fi

# 2. Beide BT-Dongles auf HCI-Lebenszeichen testen (erkennt CSR8510 tx-timeout-Freeze!)
ps5_hci=""
for hpath in /sys/class/bluetooth/hci*; do
    [ -e "$hpath" ] || continue
    hci=$(basename "$hpath")
    info=$(hciconfig "$hci" 2>/dev/null || true)

    # Adapter-Zuordnung über MAC merken
    echo "$info" | grep -qi "$PS5_ADAPTER_MAC" && ps5_hci="$hci"

    # Wenn Adapter DOWN ist (z.B. nach Boot/Hotplug): hochbringen
    if ! echo "$info" | grep -q "UP RUNNING"; then
        log "$hci war DOWN — bringe hoch"
        if ! timeout 4 hciconfig "$hci" up >/dev/null 2>&1; then
            usb_reset_hci "$hci" "hciconfig up Timeout"
            exit 0
        fi
    fi

    # Harmloser lokaler HCI-Health-Check (stört laufende Verbindungen nicht)
    if ! timeout 4 hciconfig "$hci" version >/dev/null 2>&1; then
        usb_reset_hci "$hci" "hciconfig version Timeout (CSR8510 Freeze)"
        exit 0
    fi
done

# 3. PS5-Adapter muss im Leerlauf (ohne aktive ACL) PSCAN aktiv haben
if [ -n "$ps5_hci" ]; then
    con=$(hcitool -i "$ps5_hci" con 2>/dev/null || true)
    if ! echo "$con" | grep -q "ACL "; then
        info=$(hciconfig "$ps5_hci" 2>/dev/null || true)
        if ! echo "$info" | grep -q "PSCAN"; then
            log "PS5-Adapter $ps5_hci ohne PSCAN im Leerlauf — aktiviere PSCAN"
            if ! timeout 4 hciconfig "$ps5_hci" pscan >/dev/null 2>&1; then
                usb_reset_hci "$ps5_hci" "hciconfig pscan Timeout"
                exit 0
            fi
        fi
    fi
fi

exit 0
