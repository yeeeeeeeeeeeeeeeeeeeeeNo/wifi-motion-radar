# Wi-Fi Motion Radar (Linux CSI + Monitor Mode Visualizer)

Real-time Wi-Fi motion radar pre-configured for your **D-Link DSL-G2452GE** (`0c:0e:76:5a:2e:ad`, Channel 1 / `2412 MHz` HT20) and **Intel Wi-Fi 6 AX200**.

The browser UI (`http://127.0.0.1:8765`) is **100% offline** (zero external CDNs) so it stays live even while your Wi-Fi card is detached in monitor mode.

## Quick Start on Your Linux Dual-Boot

### 1. Check Hardware & Tools
```bash
chmod +x scripts/*.sh app.py
./scripts/linux_setup.sh
```

### 2. Fastest Instant Test (Zero Extra Drivers — Works on Any Linux Kernel)
Uses Linux native monitor mode (`iw` + raw `AF_PACKET` Radiotap parser) and auto-restores NetworkManager when you press `Ctrl+C`:
```bash
sudo ./scripts/run_monitor.sh
```
Open **`http://127.0.0.1:8765`** in your browser, stand still for 5 seconds while it calibrates, then walk between your laptop and the router.

- To test **active packet injection** (sends 25 Hz Probe Requests to `0c:0e:76:5a:2e:ad` to boost router reply rate if your driver allows injection):
  ```bash
  sudo ./scripts/run_monitor.sh --inject
  ```
- To test **5 GHz** (e.g. Channel 36, if `Wifi_Perso_5Ghz` is enabled on your router):
  ```bash
  sudo ./scripts/run_monitor.sh --channel 36 --all-macs
  ```

### 3. True 2x2 Raw OFDM CSI Mode (Best Sensitivity + Breathing Band)
Requires PicoScenes (`picoscenes-all`) + Python parser (`picoparser` or `PicoscenesToolbox`) on a supported Ubuntu LTS kernel (see `./scripts/linux_setup.sh`):
```bash
sudo ./scripts/run_picoscenes.sh
```
For 5 GHz 80 MHz (if enabled on router):
```bash
sudo ./scripts/run_picoscenes.sh --chan "5180 VHT80" --all-macs
```

### 4. Local UI / Simulator Test (Windows or Linux, No Root)
```bash
python3 app.py --mode sim
```
Open **`http://127.0.0.1:8765`** to preview the radar pulse, CSI waterfall, oscilloscope, and controls.

## Tip for High Packet Rate in Passive Monitor Mode
In passive monitor mode without injection, your router sends beacons at ~10 Hz automatically. For even smoother 50+ Hz motion tracking, ping `192.168.1.5` from your phone or another Wi-Fi device while watching the radar!
