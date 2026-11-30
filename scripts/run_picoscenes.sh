#!/usr/bin/env bash
# True 2x2 Raw CSI launcher using PicoScenes on your Intel Wi-Fi 6 AX200.
# Starts PicoScenes --mode logger in a dedicated capture directory and streams
# live CSI into the Wi-Fi Motion Radar browser UI (http://127.0.0.1:8765).
#
# Usage:
#   sudo ./scripts/run_picoscenes.sh                         # Auto-detect AX200, 2412 HT20 (Ch 1)
#   sudo ./scripts/run_picoscenes.sh --phy 1 --chan "2412 HT20"
#   sudo ./scripts/run_picoscenes.sh --phy 1 --chan "5180 VHT80" --all-macs

set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "[!] Run with sudo: sudo $0 $*"
  exit 1
fi

if ! command -v PicoScenes >/dev/null 2>&1; then
  echo "[!] PicoScenes is not installed. Run ./scripts/linux_setup.sh for install steps,"
  echo "    or run sudo ./scripts/run_monitor.sh right now for zero-driver monitor mode."
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

PHY_ID=""
CHAN_SPEC="2412 HT20"
EXTRA_ARGS=()
PS_PID=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --phy)  PHY_ID="$2"; shift 2 ;;
    --chan) CHAN_SPEC="$2"; shift 2 ;;
    *)      EXTRA_ARGS+=("$1"); shift ;;
  esac
done

echo "[*] Current PicoScenes NIC status:"
array_status || true

if [ -z "${PHY_ID}" ]; then
  # Try to auto-pick the first AX200 PhyPath ID from array_status output.
  PHY_ID="$(array_status 2>/dev/null | awk '/AX200|iwlwifi/{print $1; exit}' | tr -dc '0-9' || true)"
fi
if [ -z "${PHY_ID}" ]; then
  PHY_ID="1"
  echo "[!] Could not auto-parse AX200 ID from array_status; defaulting to --phy ${PHY_ID}."
  echo "    Pass --phy <ID> if your AX200 has a different ID in array_status."
fi

CAP_DIR="${ROOT_DIR}/csi_live_$(date +%Y%m%d_%H%M%S)"
mkdir -p "${CAP_DIR}"

cleanup() {
  echo ""
  echo "[*] Stopping PicoScenes logger..."
  if [ -n "${PS_PID}" ] && kill -0 "${PS_PID}" 2>/dev/null; then
    kill -INT "${PS_PID}" 2>/dev/null || true
    wait "${PS_PID}" 2>/dev/null || true
  fi
  echo "[*] Capture saved in: ${CAP_DIR}"
}
trap cleanup EXIT INT TERM

echo "[*] Preparing AX200 (ID=${PHY_ID}) on '${CHAN_SPEC}'..."
array_prepare_for_picoscenes "${PHY_ID}" "${CHAN_SPEC}"

echo "[*] Starting PicoScenes CSI logger in ${CAP_DIR}..."
(
  cd "${CAP_DIR}"
  exec PicoScenes "-d info -i ${PHY_ID} --mode logger"
) > "${CAP_DIR}/picoscenes.log" 2>&1 &
PS_PID=$!

sleep 1.5
if ! kill -0 "${PS_PID}" 2>/dev/null; then
  echo "[!] PicoScenes exited early. Last log lines:"
  tail -n 30 "${CAP_DIR}/picoscenes.log" || true
  exit 1
fi

echo "[*] PicoScenes running (PID ${PS_PID}). Open http://127.0.0.1:8765 in your browser."
python3 "${ROOT_DIR}/app.py" --mode picoscenes --csi-dir "${CAP_DIR}" "${EXTRA_ARGS[@]}"
