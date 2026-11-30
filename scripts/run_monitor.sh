#!/usr/bin/env bash
# Zero-driver Linux Monitor Mode (+ optional Packet Injection) launcher for Wi-Fi Motion Radar.
# Automatically puts your Wi-Fi interface in monitor mode on your router's channel
# and restores normal Wi-Fi / NetworkManager cleanly on Ctrl+C.
#
# Usage:
#   sudo ./scripts/run_monitor.sh                     # Passive monitor on Ch 1 (2412 MHz)
#   sudo ./scripts/run_monitor.sh --inject            # Enable active Probe Request injection
#   sudo ./scripts/run_monitor.sh --channel 36        # Monitor a 5 GHz channel (e.g. Ch 36)
#   sudo ./scripts/run_monitor.sh --iface wlp3s0      # Specify Wi-Fi interface manually

set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "[!] Run with sudo: sudo $0 $*"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

CHANNEL="1"
IFACE=""
MON_IFACE="mon0"
EXTRA_ARGS=()
STOPPED_NM=0
CREATED_MON=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --channel) CHANNEL="$2"; shift 2 ;;
    --iface)   IFACE="$2"; shift 2 ;;
    --mon)     MON_IFACE="$2"; shift 2 ;;
    *)         EXTRA_ARGS+=("$1"); shift ;;
  esac
done

# Auto-detect first wireless interface if not supplied.
if [ -z "${IFACE}" ]; then
  IFACE="$(iw dev | awk '$1=="Interface"{print $2; exit}')"
fi
if [ -z "${IFACE}" ]; then
  echo "[!] No wireless interface found via 'iw dev'."
  exit 1
fi

PHY="$(iw dev "${IFACE}" info | awk '$1=="wiphy"{print "phy"$2; exit}')"
echo "[*] Detected Wi-Fi interface: ${IFACE} (${PHY})"
echo "[*] Target channel          : ${CHANNEL}"

cleanup() {
  echo ""
  echo "[*] Restoring normal Wi-Fi state..."
  if [ "${CREATED_MON}" -eq 1 ]; then
    ip link set "${MON_IFACE}" down 2>/dev/null || true
    iw dev "${MON_IFACE}" del 2>/dev/null || true
  fi
  ip link set "${IFACE}" up 2>/dev/null || true
  if [ "${STOPPED_NM}" -eq 1 ]; then
    systemctl start NetworkManager 2>/dev/null || true
  fi
  echo "[*] Cleanup complete."
}
trap cleanup EXIT INT TERM

# Pause NetworkManager so it doesn't hop channels while monitoring.
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet NetworkManager; then
  echo "[*] Temporarily pausing NetworkManager (auto-restored on exit)..."
  systemctl stop NetworkManager
  STOPPED_NM=1
fi

ip link set "${IFACE}" down 2>/dev/null || true

# Recreate clean monitor VIF if needed.
if iw dev | grep -q "Interface ${MON_IFACE}"; then
  ip link set "${MON_IFACE}" down 2>/dev/null || true
  iw dev "${MON_IFACE}" del 2>/dev/null || true
fi

if iw phy "${PHY}" interface add "${MON_IFACE}" type monitor 2>/dev/null; then
  CREATED_MON=1
  ip link set "${MON_IFACE}" up
  iw dev "${MON_IFACE}" set channel "${CHANNEL}" HT20 2>/dev/null || iw dev "${MON_IFACE}" set channel "${CHANNEL}"
  ACTIVE_MON="${MON_IFACE}"
else
  echo "[*] Driver prefers single-interface monitor mode; switching ${IFACE} directly..."
  iw dev "${IFACE}" set type monitor
  ip link set "${IFACE}" up
  iw dev "${IFACE}" set channel "${CHANNEL}" HT20 2>/dev/null || iw dev "${IFACE}" set channel "${CHANNEL}"
  ACTIVE_MON="${IFACE}"
fi

echo "[*] Monitor interface ready: ${ACTIVE_MON} on Channel ${CHANNEL}"
echo "[*] Open http://127.0.0.1:8765 in your browser (100% offline UI)."
echo ""

python3 "${ROOT_DIR}/app.py" --mode monitor --iface "${ACTIVE_MON}" "${EXTRA_ARGS[@]}"
