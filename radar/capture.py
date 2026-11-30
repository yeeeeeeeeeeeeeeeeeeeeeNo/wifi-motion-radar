"""Capture backends: PicoScenes live CSI, Linux Radiotap monitor (+ optional injection), and Simulator."""

from __future__ import annotations

import glob
import math
import os
import random
import socket
import struct
import threading
import time
from typing import Callable, List, Optional, Tuple

from radar.dsp import FrameSample
from radar.radiotap import build_probe_request_frame, parse_radiotap_frame


class BaseCapture:
    """Base interface for all live capture backends."""

    name: str = "base"

    def __init__(
        self,
        on_sample: Callable[[FrameSample], None],
        target_bssid: Optional[str] = None,
        filter_target: bool = True,
    ) -> None:
        self._on_sample = on_sample
        self.target_bssid = target_bssid.lower() if target_bssid else None
        self.filter_target = filter_target
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.status_note: str = "idle"
        self.packets_total: int = 0
        self.packets_matched: int = 0
        self.injection_active: bool = False
        self.injection_count: int = 0
        self.injection_error: Optional[str] = None

    def set_filter_target(self, enabled: bool) -> None:
        self.filter_target = bool(enabled)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name=f"cap-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _matches_target(self, *macs: str) -> bool:
        if not self.filter_target or not self.target_bssid:
            return True
        for m in macs:
            if m and m.lower() == self.target_bssid:
                return True
        return False

    def _run_loop(self) -> None:
        raise NotImplementedError


def _format_mac_field(val: object) -> str:
    """Normalize MAC address values from PicoscenesToolbox / picoparser."""
    if isinstance(val, str):
        return val.lower()
    if isinstance(val, (bytes, bytearray)) and len(val) == 6:
        return ":".join(f"{b:02x}" for b in val)
    if isinstance(val, (list, tuple)) and len(val) == 6:
        try:
            return ":".join(f"{int(b) & 0xFF:02x}" for b in val)
        except (TypeError, ValueError):
            return ""
    return ""


class PicoScenesCapture(BaseCapture):
    """Live PicoScenes CSI reader via PicoscenesToolbox (`picoscenes`) or `picoparser`.

    Watches a specified `.csi` file or the newest `.csi` file inside `watch_dir`,
    processing newly appended frames as `PicoScenes --mode logger` writes them.
    """

    name = "picoscenes"

    def __init__(
        self,
        on_sample: Callable[[FrameSample], None],
        csi_path: Optional[str] = None,
        watch_dir: Optional[str] = None,
        target_bssid: Optional[str] = None,
        filter_target: bool = False,
        poll_interval: float = 0.08,
    ) -> None:
        super().__init__(on_sample, target_bssid=target_bssid, filter_target=filter_target)
        self.csi_path = csi_path
        self.watch_dir = watch_dir or "."
        self.poll_interval = max(0.03, poll_interval)
        self._parser_kind: Optional[str] = None
        self._picoscenes_cls = None
        self._picoparser_cls = None
        self._active_file: Optional[str] = None
        self._last_frame_idx: int = 0
        self._last_file_size: int = 0
        self._detect_parser()

    def _detect_parser(self) -> None:
        try:
            from picoscenes import Picoscenes  # type: ignore
            self._picoscenes_cls = Picoscenes
            self._parser_kind = "PicoscenesToolbox"
            return
        except ImportError:
            pass

        try:
            from picoparser import PicoParser  # type: ignore
            self._picoparser_cls = PicoParser
            self._parser_kind = "picoparser"
            return
        except ImportError:
            pass

        self._parser_kind = None

    def _resolve_csi_file(self) -> Optional[str]:
        if self.csi_path and os.path.isfile(self.csi_path):
            return self.csi_path
        candidates = glob.glob(os.path.join(self.watch_dir, "*.csi"))
        if not candidates:
            return None
        return max(candidates, key=os.path.getmtime)

    def _extract_from_toolbox_frame(self, raw_frame: dict, now: float) -> Optional[FrameSample]:
        csi = raw_frame.get("CSI")
        if not isinstance(csi, dict):
            return None
        num_tones = int(csi.get("numTones") or 0)
        if num_tones < 8:
            return None
        num_rx = max(1, int(csi.get("numRx") or 1))
        num_tx = max(1, int(csi.get("numTx") or csi.get("numSTS") or 1))

        mag_raw = csi.get("Mag")
        phase_raw = csi.get("Phase")
        if mag_raw is None:
            return None

        try:
            mag_list = [float(x) for x in mag_raw]
        except TypeError:
            return None

        if len(mag_list) < num_tones:
            return None

        rx0_mag = mag_list[:num_tones]
        rx0_complex: Optional[List[complex]] = None
        rx1_complex: Optional[List[complex]] = None

        if phase_raw is not None:
            try:
                phase_list = [float(x) for x in phase_raw]
                if len(phase_list) >= num_tones:
                    rx0_complex = [
                        complex(m * math.cos(p), m * math.sin(p))
                        for m, p in zip(rx0_mag, phase_list[:num_tones])
                    ]
                    if num_rx >= 2 and len(mag_list) >= 2 * num_tones and len(phase_list) >= 2 * num_tones:
                        rx1_mag = mag_list[num_tones : 2 * num_tones]
                        rx1_phase = phase_list[num_tones : 2 * num_tones]
                        rx1_complex = [
                            complex(m * math.cos(p), m * math.sin(p))
                            for m, p in zip(rx1_mag, rx1_phase)
                        ]
            except (TypeError, ValueError):
                rx0_complex = None
                rx1_complex = None

        basic = raw_frame.get("RxSBasic") or {}
        rssi = float(basic.get("rssi", -60.0))
        freq = int(basic.get("centerFreq", 2412) or 2412)

        hdr = raw_frame.get("StandardHeader") or {}
        addr1 = _format_mac_field(hdr.get("Addr1"))
        addr2 = _format_mac_field(hdr.get("Addr2"))
        addr3 = _format_mac_field(hdr.get("Addr3"))
        if not self._matches_target(addr1, addr2, addr3):
            return None

        return FrameSample(
            timestamp=now,
            mode="csi",
            rssi_dbm=rssi,
            src_mac=addr2 or addr3 or "",
            freq_mhz=freq,
            num_rx=num_rx,
            num_tx=num_tx,
            amplitudes=rx0_mag,
            rx0_complex=rx0_complex,
            rx1_complex=rx1_complex,
        )

    def _run_loop(self) -> None:
        if self._parser_kind is None:
            self.status_note = (
                "ERROR: Neither PicoscenesToolbox ('picoscenes') nor 'picoparser' is installed. "
                "Run scripts/linux_setup.sh or use --mode monitor."
            )
            return

        self.status_note = f"Waiting for .csi file ({self._parser_kind})..."

        while not self._stop.is_set():
            path = self._resolve_csi_file()
            if not path:
                time.sleep(0.25)
                continue

            if path != self._active_file:
                self._active_file = path
                self._last_frame_idx = 0
                self._last_file_size = 0
                self.status_note = f"Streaming CSI from {os.path.basename(path)} ({self._parser_kind})"

            try:
                size = os.path.getsize(path)
            except OSError:
                time.sleep(self.poll_interval)
                continue

            if size <= self._last_file_size or size < 64:
                time.sleep(self.poll_interval)
                continue

            try:
                if self._parser_kind == "PicoscenesToolbox":
                    parsed = self._picoscenes_cls(path)
                    frames = getattr(parsed, "raw", [])
                    total = len(frames)
                    if total > self._last_frame_idx:
                        # If a huge batch accumulated, pace timestamps cleanly over the poll interval.
                        batch = frames[self._last_frame_idx : total]
                        now = time.time()
                        step = self.poll_interval / max(1, len(batch))
                        t_base = now - step * len(batch)
                        for idx, rf in enumerate(batch):
                            self.packets_total += 1
                            sample = self._extract_from_toolbox_frame(rf, t_base + idx * step)
                            if sample is not None:
                                self.packets_matched += 1
                                self._on_sample(sample)
                        self._last_frame_idx = total
                        self._last_file_size = size
                elif self._parser_kind == "picoparser":
                    with self._picoparser_cls(path) as parser:
                        frames = list(parser.iterFrames())
                    total = len(frames)
                    if total > self._last_frame_idx:
                        now = time.time()
                        batch = frames[self._last_frame_idx : total]
                        step = self.poll_interval / max(1, len(batch))
                        t_base = now - step * len(batch)
                        for idx, f in enumerate(batch):
                            self.packets_total += 1
                            csi_obj = getattr(f, "csi", None) or getattr(f, "CSI", None)
                            if csi_obj is None:
                                continue
                            mag = getattr(csi_obj, "mag", None) or getattr(csi_obj, "Mag", None)
                            if mag is None:
                                continue
                            num_tones = int(getattr(csi_obj, "numTones", len(mag)))
                            basic = getattr(f, "rxSBasic", None)
                            rssi = float(getattr(basic, "rssi", -60.0)) if basic else -60.0
                            num_rx = int(getattr(basic, "numRx", 1)) if basic else 1
                            hdr = getattr(f, "standardHeader", None)
                            addr2 = _format_mac_field(getattr(hdr, "addr2", "")) if hdr else ""
                            addr3 = _format_mac_field(getattr(hdr, "addr3", "")) if hdr else ""
                            if not self._matches_target(addr2, addr3):
                                continue
                            sample = FrameSample(
                                timestamp=t_base + idx * step,
                                mode="csi",
                                rssi_dbm=rssi,
                                src_mac=addr2 or addr3,
                                num_rx=num_rx,
                                amplitudes=[float(x) for x in list(mag)[:num_tones]],
                            )
                            self.packets_matched += 1
                            self._on_sample(sample)
                        self._last_frame_idx = total
                        self._last_file_size = size
            except Exception as exc:
                # Trailing partial frame during live flush is normal; retry on next poll.
                self.status_note = f"Waiting for complete frame ({type(exc).__name__})"

            time.sleep(self.poll_interval)


class LinuxMonitorCapture(BaseCapture):
    """Zero-dependency Linux AF_PACKET Radiotap monitor capture with optional Probe Request injection."""

    name = "monitor"

    def __init__(
        self,
        on_sample: Callable[[FrameSample], None],
        interface: str = "mon0",
        target_bssid: Optional[str] = None,
        target_ssid: str = "",
        filter_target: bool = True,
        enable_injection: bool = False,
        inject_rate_hz: float = 25.0,
    ) -> None:
        super().__init__(on_sample, target_bssid=target_bssid, filter_target=filter_target)
        self.interface = interface
        self.target_ssid = target_ssid
        self.enable_injection = enable_injection
        self.inject_rate_hz = max(1.0, min(60.0, float(inject_rate_hz)))
        self._inj_thread: Optional[threading.Thread] = None

    def _inject_loop(self, sock: socket.socket) -> None:
        if not self.target_bssid:
            self.injection_error = "No target BSSID configured for injection"
            return

        # Locally-administered random source MAC for Probe Requests.
        src_mac = "02:aa:bb:cc:dd:01"
        seq = 0
        period = 1.0 / self.inject_rate_hz
        self.injection_active = True

        while not self._stop.is_set():
            frame = build_probe_request_frame(
                target_bssid=self.target_bssid,
                src_mac=src_mac,
                ssid=self.target_ssid,
                seq_num=seq,
            )
            seq = (seq + 1) & 0x0FFF
            try:
                sock.send(frame)
                self.injection_count += 1
            except OSError as exc:
                self.injection_active = False
                self.injection_error = (
                    f"Packet injection unsupported or blocked on {self.interface} ({exc}); "
                    "continuing in passive monitor mode."
                )
                return
            time.sleep(period)

        self.injection_active = False

    def _run_loop(self) -> None:
        if not hasattr(socket, "AF_PACKET"):
            self.status_note = "ERROR: AF_PACKET monitor capture requires Linux (use --mode sim on Windows)."
            return

        try:
            sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
            sock.bind((self.interface, 0))
            sock.settimeout(0.5)
        except OSError as exc:
            self.status_note = (
                f"ERROR: Could not open raw monitor socket on {self.interface}: {exc}. "
                "Run as root (sudo) and ensure monitor mode is enabled."
            )
            return

        self.status_note = f"Live monitor capture on {self.interface}"
        if self.enable_injection:
            self._inj_thread = threading.Thread(
                target=self._inject_loop, args=(sock,), name="cap-inject", daemon=True
            )
            self._inj_thread.start()

        try:
            while not self._stop.is_set():
                try:
                    raw = sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError as exc:
                    self.status_note = f"Socket read error on {self.interface}: {exc}"
                    break

                now = time.time()
                pkt = parse_radiotap_frame(raw, now)
                if pkt is None or pkt.rssi_dbm is None:
                    continue

                self.packets_total += 1
                if not self._matches_target(pkt.addr1, pkt.addr2, pkt.addr3):
                    continue

                self.packets_matched += 1
                sample = FrameSample(
                    timestamp=now,
                    mode="rssi",
                    rssi_dbm=float(pkt.rssi_dbm),
                    src_mac=pkt.addr2 or pkt.addr3,
                    freq_mhz=pkt.freq_mhz or 2412,
                    num_rx=max(1, len(pkt.antenna_rssi)),
                    antenna_rssi=[float(x) for x in pkt.antenna_rssi],
                    is_vht_bfi=pkt.is_vht_bfi,
                )
                self._on_sample(sample)
        finally:
            self.injection_active = False
            try:
                sock.close()
            except OSError:
                pass


class SimulatedCapture(BaseCapture):
    """Realistic 2x2 56-subcarrier OFDM CSI physics simulator for offline testing & UI preview.

    Cycles automatically through:
      0..6s   : Quiet room (for clean baseline calibration)
      6..14s  : Stationary person breathing (~16 BPM = 0.267 Hz)
      14..22s : Active walking motion across Fresnel zone (strong subcarrier ripple)
      22..26s : Still again
    """

    name = "sim"

    def __init__(
        self,
        on_sample: Callable[[FrameSample], None],
        rate_hz: float = 30.0,
        target_bssid: str = "0c:0e:76:5a:2e:ad",
    ) -> None:
        super().__init__(on_sample, target_bssid=target_bssid, filter_target=False)
        self.rate_hz = max(5.0, min(100.0, rate_hz))

    def _run_loop(self) -> None:
        self.status_note = "SIMULATION MODE (synthetic 2x2 56-subcarrier CSI)"
        num_tones = 56
        rng = random.Random(42)
        t0 = time.time()
        period = 1.0 / self.rate_hz

        # Static multipath channel profile across 56 subcarriers for RX0 and RX1.
        base_amp0 = [1.0 + 0.28 * math.sin(2.0 * math.pi * k / 19.0) for k in range(num_tones)]
        base_ph0 = [0.4 * math.cos(2.0 * math.pi * k / 23.0) for k in range(num_tones)]
        base_amp1 = [0.92 + 0.24 * math.cos(2.0 * math.pi * k / 17.0) for k in range(num_tones)]
        base_ph1 = [0.35 * math.sin(2.0 * math.pi * k / 29.0) + 0.6 for k in range(num_tones)]

        while not self._stop.is_set():
            now = time.time()
            elapsed = now - t0
            cycle = elapsed % 26.0

            # Random per-packet CFO/STO common phase offset & AGC scale (canceled by DSP!).
            cfo_phase = rng.uniform(-math.pi, math.pi)
            agc_gain = rng.uniform(0.75, 1.30)

            motion_amp = 0.0
            breath_phase = 0.0
            if 6.0 <= cycle < 14.0:
                # Stationary human breathing at ~16 BPM (0.267 Hz)
                breath_phase = 0.32 * math.sin(2.0 * math.pi * 0.267 * elapsed)
                motion_amp = 0.025 * abs(math.sin(2.0 * math.pi * 0.267 * elapsed))
            elif 14.0 <= cycle < 22.0:
                # Walking across room: strong frequency-selective multipath perturbation
                motion_amp = 0.22 + 0.14 * math.sin(2.0 * math.pi * 1.3 * elapsed)

            amps0: List[float] = []
            rx0_c: List[complex] = []
            rx1_c: List[complex] = []

            for k in range(num_tones):
                ripple = motion_amp * math.sin(2.0 * math.pi * (k / 11.0) + 5.5 * elapsed)
                a0 = max(0.05, agc_gain * (base_amp0[k] + ripple + rng.gauss(0.0, 0.012)))
                p0 = base_ph0[k] + cfo_phase + breath_phase + ripple * 1.4 + rng.gauss(0.0, 0.02)

                a1 = max(0.05, agc_gain * (base_amp1[k] + ripple * 0.8 + rng.gauss(0.0, 0.012)))
                p1 = base_ph1[k] + cfo_phase - breath_phase * 0.4 + ripple * 0.9 + rng.gauss(0.0, 0.02)

                amps0.append(a0)
                rx0_c.append(complex(a0 * math.cos(p0), a0 * math.sin(p0)))
                rx1_c.append(complex(a1 * math.cos(p1), a1 * math.sin(p1)))

            rssi = -52.0 + (motion_amp * 14.0 * math.sin(3.0 * elapsed)) + rng.gauss(0.0, 0.35)
            sample = FrameSample(
                timestamp=now,
                mode="csi",
                rssi_dbm=rssi,
                src_mac=self.target_bssid or "0c:0e:76:5a:2e:ad",
                freq_mhz=2412,
                num_rx=2,
                num_tx=2,
                amplitudes=amps0,
                rx0_complex=rx0_c,
                rx1_complex=rx1_c,
            )
            self.packets_total += 1
            self.packets_matched += 1
            self._on_sample(sample)
            time.sleep(period)
