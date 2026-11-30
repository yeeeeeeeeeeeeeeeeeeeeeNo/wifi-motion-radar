#!/usr/bin/env python3
"""Wi-Fi Motion Radar — Linux Real-Time CSI & Monitor Mode Visualizer.

Supports:
  --mode picoscenes : Live 2x2 raw CSI from PicoScenes (.csi capture stream)
  --mode monitor    : Zero-driver Linux AF_PACKET Radiotap monitor mode (+ optional --inject)
  --mode sim        : Realistic 2x2 56-subcarrier OFDM CSI simulator (works on Windows & Linux)
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from typing import Any, Dict

from radar.capture import BaseCapture, LinuxMonitorCapture, PicoScenesCapture, SimulatedCapture
from radar.dsp import MotionDetector
from radar.server import RadarRuntime, create_server


def load_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


def build_capture(args: argparse.Namespace, cfg: Dict[str, Any], on_sample) -> BaseCapture:
    router = cfg.get("router", {})
    bssid = args.bssid if args.bssid is not None else router.get("bssid_24ghz")
    ssid = router.get("ssid_24ghz", "")

    mode = args.mode
    if mode == "auto":
        if sys.platform != "linux":
            mode = "sim"
        elif args.csi_file or args.csi_dir:
            mode = "picoscenes"
        else:
            mode = "monitor"

    if mode == "picoscenes":
        return PicoScenesCapture(
            on_sample=on_sample,
            csi_path=args.csi_file,
            watch_dir=args.csi_dir or ".",
            target_bssid=bssid,
            filter_target=not args.all_macs,
        )

    if mode == "monitor":
        inj_cfg = cfg.get("injection", {})
        return LinuxMonitorCapture(
            on_sample=on_sample,
            interface=args.iface or cfg.get("receiver", {}).get("default_monitor_iface", "mon0"),
            target_bssid=bssid,
            target_ssid=ssid,
            filter_target=not args.all_macs,
            enable_injection=args.inject,
            inject_rate_hz=args.inject_rate or float(inj_cfg.get("rate_hz", 25.0)),
        )

    if mode == "sim":
        return SimulatedCapture(
            on_sample=on_sample,
            rate_hz=30.0,
            target_bssid=bssid or "0c:0e:76:5a:2e:ad",
        )

    raise SystemExit(f"Unknown mode: {mode}")


def main() -> int:
    root_dir = os.path.dirname(os.path.abspath(__file__))
    default_cfg = os.path.join(root_dir, "config.json")

    parser = argparse.ArgumentParser(description="Wi-Fi Motion Radar (CSI + Monitor Mode Visualizer)")
    parser.add_argument("--config", default=default_cfg, help="Path to config.json")
    parser.add_argument(
        "--mode",
        choices=["auto", "picoscenes", "monitor", "sim"],
        default="auto",
        help="Capture backend (default: auto)",
    )
    parser.add_argument("--iface", default=None, help="Linux monitor interface (e.g. mon0)")
    parser.add_argument("--csi-file", default=None, help="Specific PicoScenes .csi file to tail")
    parser.add_argument("--csi-dir", default=None, help="Directory to watch for newest .csi file")
    parser.add_argument("--bssid", default=None, help="Target router BSSID (default from config.json)")
    parser.add_argument("--all-macs", action="store_true", help="Include packets from all BSSIDs (disable router filter)")
    parser.add_argument("--inject", action="store_true", help="Enable active Probe Request injection in monitor mode")
    parser.add_argument("--inject-rate", type=float, default=None, help="Injection rate in Hz (default 25)")
    parser.add_argument("--host", default=None, help="HTTP bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="HTTP port (default 8765)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    dsp_cfg = cfg.get("dsp", {})
    srv_cfg = cfg.get("server", {})

    detector = MotionDetector(
        window_size=int(dsp_cfg.get("window_size", 40)),
        sensitivity_sigma=float(dsp_cfg.get("sensitivity_sigma", 3.5)),
        micro_motion_sigma=float(dsp_cfg.get("micro_motion_sigma", 2.0)),
        calibration_seconds=float(dsp_cfg.get("calibration_seconds", 5.0)),
        hold_seconds=float(dsp_cfg.get("hold_seconds", 1.2)),
    )

    runtime_holder: Dict[str, RadarRuntime] = {}

    def on_sample(sample) -> None:
        rt = runtime_holder.get("rt")
        if rt is not None:
            rt.handle_sample(sample)

    capture = build_capture(args, cfg, on_sample)
    runtime = RadarRuntime(detector=detector, capture=capture, config=cfg)
    runtime_holder["rt"] = runtime

    host = args.host or srv_cfg.get("host", "127.0.0.1")
    port = args.port or int(srv_cfg.get("port", 8765))
    web_dir = os.path.join(root_dir, "radar", "web")
    httpd = create_server(runtime, host, port, web_dir)

    stopping = False

    def shutdown(_signum=None, _frame=None) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        print("\n[wifi-motion-radar] Shutting down cleanly...", flush=True)
        capture.stop()
        runtime.close()
        threading_stop = httpd.shutdown
        import threading
        threading.Thread(target=threading_stop, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, shutdown)

    capture.start()
    print(f"[wifi-motion-radar] Backend : {capture.name}", flush=True)
    print(f"[wifi-motion-radar] Target  : {capture.target_bssid} (filter={'ON' if capture.filter_target else 'OFF'})", flush=True)
    print(f"[wifi-motion-radar] Open UI : http://{host}:{port}", flush=True)
    print("[wifi-motion-radar] Press Ctrl+C to stop.", flush=True)

    try:
        httpd.serve_forever()
    finally:
        capture.stop()
        runtime.close()
        httpd.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
