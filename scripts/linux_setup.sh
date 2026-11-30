#!/usr/bin/env bash
set -euo pipefail

echo "============================================================"
echo " Wi-Fi Motion Radar — Linux Environment Check & Setup Helper"
echo "============================================================"

echo "[1/4] System info:"
uname -a
if [ -f /etc/os-release ]; then
  grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release || true
fi

echo ""
echo "[2/4] Wi-Fi hardware (Intel AX200 check):"
lspci -nn | grep -iE 'network|wireless|wi-fi|intel' || echo "  (lspci not found or no Wi-Fi PCIe listed)"
iw dev 2>/dev/null || echo "  ('iw' not installed — install with: sudo apt install iw)"

echo ""
echo "[3/4] Checking Python & CSI parser libraries:"
python3 --version
python3 - <<'PY'
for mod in ("picoscenes", "picoparser", "numpy"):
    try:
        __import__(mod)
        print(f"  [OK] {mod} installed")
    except ImportError:
        print(f"  [--] {mod} not installed")
PY

echo ""
echo "[4/4] Checking PicoScenes installation:"
if command -v PicoScenes >/dev/null 2>&1; then
  echo "  [OK] PicoScenes found: $(command -v PicoScenes)"
  command -v array_status >/dev/null 2>&1 && array_status || true
else
  echo "  [--] PicoScenes not installed yet."
  echo ""
  echo "  To install PicoScenes (real 2x2 raw CSI on Intel AX200, Ubuntu 20.04/22.04 LTS):"
  echo "    1) Download picoscenes-source-updater.deb from https://ps.zpj.io/installation.html"
  echo "    2) sudo apt update && sudo apt install -y virt-what gdb iw"
  echo "    3) sudo dpkg -i picoscenes-source-updater.deb"
  echo "    4) sudo apt update && sudo apt install -y picoscenes-all"
  echo "    5) Install Python CSI parser (pick one):"
  echo "         pip3 install picoparser"
  echo "       OR build official PicoscenesToolbox:"
  echo "         git clone https://github.com/Herrtian/PicoscenesToolbox.git --recursive"
  echo "         cd PicoscenesToolbox && pip3 install ."
  echo ""
  echo "  NOTE: Even WITHOUT PicoScenes, you can run Monitor Mode immediately right now:"
  echo "    sudo ./scripts/run_monitor.sh"
fi
