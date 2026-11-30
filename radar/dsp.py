"""Pure signal-processing and motion-detection engine for CSI and Radiotap RSSI streams.

Zero OS/driver imports so all math is deterministic and testable offline.
Works with pure Python stdlib (uses NumPy automatically if available for extra speed).
"""

from __future__ import annotations

import math
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Sequence


@dataclass
class FrameSample:
    """Normalized frame produced by any capture backend (PicoScenes, Monitor, Sim)."""
    timestamp: float
    mode: str  # "csi" or "rssi"
    rssi_dbm: float
    src_mac: str = ""
    freq_mhz: int = 2412
    num_rx: int = 1
    num_tx: int = 1
    # Subcarrier amplitudes for primary chain (length N_tones in CSI mode, or chain vector in RSSI mode)
    amplitudes: List[float] = field(default_factory=list)
    # Optional secondary RX chain complex components for CSI-ratio phase cancellation (2x2 AX200)
    rx0_complex: Optional[List[complex]] = None
    rx1_complex: Optional[List[complex]] = None
    # Per-antenna RSSI values in monitor mode (when reported)
    antenna_rssi: List[float] = field(default_factory=list)
    is_vht_bfi: bool = False


@dataclass
class MotionUpdate:
    """Processed frame snapshot streamed to the web dashboard."""
    timestamp: float
    mode: str
    state: str  # "CALIBRATING", "STILL", "MICRO-MOTION", "MOTION"
    motion_score: float
    threshold_motion: float
    threshold_micro: float
    baseline_mean: float
    baseline_mad: float
    rssi_dbm: float
    pkt_rate_hz: float
    respiration_energy: float
    respiration_bpm: Optional[float]
    waterfall_row: List[float]  # Normalized [0..1] perturbation per subcarrier/bin
    num_bins: int
    num_rx: int
    freq_mhz: int
    src_mac: str
    vht_bfi_count: int
    calibrating: bool
    calibration_progress: float


def _finite_list(values: Sequence[float]) -> List[float]:
    out: List[float] = []
    for v in values:
        fv = float(v)
        if math.isfinite(fv):
            out.append(fv)
    return out


def _median(vals: Sequence[float]) -> float:
    if not vals:
        return 0.0
    return float(statistics.median(vals))


def _mad(vals: Sequence[float], med: Optional[float] = None) -> float:
    if len(vals) < 2:
        return 0.0
    m = _median(vals) if med is None else med
    devs = [abs(v - m) for v in vals]
    return float(statistics.median(devs)) * 1.4826


def _normalize_agc(amps: Sequence[float]) -> List[float]:
    """L2-normalize a CSI subcarrier amplitude vector to remove per-packet AGC gain jumps."""
    if not amps:
        return []
    sq_sum = sum(a * a for a in amps)
    if sq_sum <= 1e-12 or not math.isfinite(sq_sum):
        return [0.0] * len(amps)
    scale = math.sqrt(len(amps) / sq_sum)
    return [a * scale for a in amps]


def _pearson_corr(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    if n < 3:
        return 1.0
    mean_a = sum(a[:n]) / n
    mean_b = sum(b[:n]) / n
    num = 0.0
    den_a = 0.0
    den_b = 0.0
    for i in range(n):
        da = a[i] - mean_a
        db = b[i] - mean_b
        num += da * db
        den_a += da * da
        den_b += db * db
    denom = math.sqrt(den_a * den_b)
    if denom <= 1e-12:
        return 1.0
    return max(-1.0, min(1.0, num / denom))


def estimate_respiration_band(
    samples: Sequence[float],
    timestamps: Sequence[float],
    f_min_hz: float = 0.15,
    f_max_hz: float = 0.50,
) -> tuple[float, Optional[float]]:
    """Estimate breathing-band spectral SNR and dominant BPM via Lomb/DFT over uneven timestamps.

    Returns (band_snr, dominant_bpm or None). Requires >= 4 seconds of samples and >= 8 Hz rate.
    """
    n = min(len(samples), len(timestamps))
    if n < 40:
        return 0.0, None
    duration = timestamps[n - 1] - timestamps[0]
    if duration < 4.0:
        return 0.0, None
    fs = (n - 1) / duration
    if fs < 6.0:
        return 0.0, None

    t0 = timestamps[0]
    mean_x = sum(samples[:n]) / n
    centered = [samples[i] - mean_x for i in range(n)]
    var_x = sum(v * v for v in centered) / n
    if var_x <= 1e-10:
        return 0.0, None

    # Apply Hann window to suppress spectral leakage.
    windowed = [
        centered[i] * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1)))
        for i in range(n)
    ]

    # Evaluate DFT power on breathing band (0.15..0.50 Hz, 9..30 BPM) vs reference band (0.70..2.0 Hz).
    best_p = 0.0
    best_f = 0.0
    breath_powers: List[float] = []
    steps = 36
    for k in range(steps):
        f = f_min_hz + (f_max_hz - f_min_hz) * k / (steps - 1)
        re = 0.0
        im = 0.0
        w = 2.0 * math.pi * f
        for i in range(n):
            ang = w * (timestamps[i] - t0)
            re += windowed[i] * math.cos(ang)
            im -= windowed[i] * math.sin(ang)
        p = (re * re + im * im) / (n * n)
        breath_powers.append(p)
        if p > best_p:
            best_p = p
            best_f = f

    ref_powers: List[float] = []
    for k in range(20):
        f = 0.70 + (1.80 - 0.70) * k / 19
        re = 0.0
        im = 0.0
        w = 2.0 * math.pi * f
        for i in range(n):
            ang = w * (timestamps[i] - t0)
            re += windowed[i] * math.cos(ang)
            im -= windowed[i] * math.sin(ang)
        ref_powers.append((re * re + im * im) / (n * n))

    noise_floor = max(1e-12, _median(ref_powers))
    snr = best_p / noise_floor
    bpm = best_f * 60.0 if snr >= 3.0 else None
    return float(min(snr, 50.0)), bpm


class MotionDetector:
    """Stateful real-time Wi-Fi motion and micro-motion detector."""

    def __init__(
        self,
        window_size: int = 40,
        sensitivity_sigma: float = 3.5,
        micro_motion_sigma: float = 2.0,
        calibration_seconds: float = 5.0,
        hold_seconds: float = 1.2,
    ) -> None:
        self.window_size = max(10, int(window_size))
        self.sensitivity_sigma = float(sensitivity_sigma)
        self.micro_motion_sigma = float(micro_motion_sigma)
        self.calibration_seconds = max(1.0, float(calibration_seconds))
        self.hold_seconds = max(0.2, float(hold_seconds))

        self._timestamps: Deque[float] = deque(maxlen=max(200, self.window_size * 4))
        self._csi_window: Deque[List[float]] = deque(maxlen=self.window_size)
        self._rssi_window: Deque[float] = deque(maxlen=self.window_size)
        self._ant_diff_window: Deque[float] = deque(maxlen=self.window_size)
        self._ratio_series: Deque[float] = deque(maxlen=240)
        self._ratio_ts: Deque[float] = deque(maxlen=240)

        self._baseline_scores: List[float] = []
        self._baseline_mean: float = 0.08
        self._baseline_mad: float = 0.03
        self._calibrated: bool = False
        self._cal_start_ts: Optional[float] = None

        self._ema_score: float = 0.0
        self._last_motion_ts: float = 0.0
        self._last_micro_ts: float = 0.0
        self._vht_bfi_count: int = 0
        self._prev_vec: Optional[List[float]] = None
        self._ema_ref_vec: Optional[List[float]] = None
        self._resp_counter: int = 0
        self._last_resp_energy: float = 0.0
        self._last_resp_bpm: Optional[float] = None

    def start_calibration(self, now: Optional[float] = None) -> None:
        """Reset empty-room baseline and begin collecting quiet calibration frames."""
        self._baseline_scores.clear()
        self._calibrated = False
        self._cal_start_ts = time.time() if now is None else now
        self._ema_ref_vec = None

    def set_sensitivity(self, sigma: float) -> None:
        self.sensitivity_sigma = max(1.5, min(12.0, float(sigma)))
        self.micro_motion_sigma = max(1.0, self.sensitivity_sigma * 0.58)

    def _compute_pkt_rate(self, now: float) -> float:
        if len(self._timestamps) < 2:
            return 0.0
        recent = [t for t in self._timestamps if now - t <= 2.0]
        if len(recent) < 2:
            return 0.0
        span = recent[-1] - recent[0]
        if span <= 1e-4:
            return 0.0
        return (len(recent) - 1) / span

    def _compute_csi_features(self, sample: FrameSample) -> tuple[float, List[float]]:
        clean = _finite_list(sample.amplitudes)
        if not clean:
            return 0.0, [0.0] * 32

        norm = _normalize_agc(clean)
        n = len(norm)

        # Reset vector buffers if subcarrier count changes (e.g., 20 MHz <-> 40/80 MHz frame).
        if self._prev_vec is not None and len(self._prev_vec) != n:
            self._csi_window.clear()
            self._prev_vec = None
            self._ema_ref_vec = None

        self._csi_window.append(norm)

        if self._ema_ref_vec is None:
            self._ema_ref_vec = list(norm)
        else:
            alpha = 0.05
            self._ema_ref_vec = [
                (1.0 - alpha) * r + alpha * x for r, x in zip(self._ema_ref_vec, norm)
            ]

        # Per-subcarrier perturbation for the live waterfall visualization.
        deltas = [abs(x - r) for x, r in zip(norm, self._ema_ref_vec)]
        waterfall_row = [min(1.0, d * 4.5) for d in deltas]

        # Feature 1: inter-frame temporal L1 delta.
        frame_delta = 0.0
        corr_drop = 0.0
        if self._prev_vec is not None:
            frame_delta = sum(abs(a - b) for a, b in zip(norm, self._prev_vec)) / n
            corr_drop = max(0.0, 1.0 - _pearson_corr(norm, self._prev_vec))
        self._prev_vec = norm

        # Feature 2: rolling per-subcarrier standard deviation across recent frames.
        win_len = len(self._csi_window)
        if win_len >= 4:
            recent_frames = list(self._csi_window)[-min(win_len, 20):]
            m = len(recent_frames)
            std_sum = 0.0
            for sc in range(n):
                col_mean = sum(f[sc] for f in recent_frames) / m
                col_var = sum((f[sc] - col_mean) ** 2 for f in recent_frames) / m
                std_sum += math.sqrt(col_var)
            mean_std = std_sum / n
        else:
            mean_std = 0.0

        # Feature 3: 2x2 CSI ratio (H_rx0 / H_rx1) cancels random per-packet CFO/STO phase offsets.
        ratio_boost = 0.0
        if (
            sample.rx0_complex
            and sample.rx1_complex
            and len(sample.rx0_complex) == len(sample.rx1_complex)
            and len(sample.rx0_complex) >= 8
        ):
            ratios: List[float] = []
            for h0, h1 in zip(sample.rx0_complex, sample.rx1_complex):
                denom = abs(h1)
                if denom > 1e-6:
                    q = h0 / h1
                    if math.isfinite(q.real) and math.isfinite(q.imag):
                        ratios.append(math.atan2(q.imag, q.real))
            if ratios:
                # Track median CSI-ratio phase over time for stationary breathing estimation.
                mid_phase = _median(ratios)
                self._ratio_series.append(mid_phase)
                self._ratio_ts.append(sample.timestamp)
                if len(self._ratio_series) >= 6:
                    r_recent = list(self._ratio_series)[-12:]
                    ratio_boost = _mad(r_recent) * 0.25

        raw_score = (mean_std * 4.2) + (frame_delta * 2.5) + (corr_drop * 6.0) + ratio_boost
        return raw_score, waterfall_row

    def _compute_rssi_features(self, sample: FrameSample) -> tuple[float, List[float]]:
        rssi = float(sample.rssi_dbm)
        if not math.isfinite(rssi):
            rssi = -70.0
        self._rssi_window.append(rssi)

        # Multi-antenna RSSI differential (available on iwlwifi when 2 chains are reported).
        ant_diff = 0.0
        if len(sample.antenna_rssi) >= 2:
            ant_diff = float(sample.antenna_rssi[0] - sample.antenna_rssi[1])
            self._ant_diff_window.append(ant_diff)

        vals = list(self._rssi_window)
        if len(vals) >= 4:
            recent = vals[-min(len(vals), 16):]
            med = _median(vals)
            dev = abs(rssi - med)
            mad_val = _mad(recent)
            mean_r = sum(recent) / len(recent)
            std_val = math.sqrt(sum((v - mean_r) ** 2 for v in recent) / len(recent))
        else:
            dev = 0.0
            mad_val = 0.0
            std_val = 0.0

        diff_std = 0.0
        if len(self._ant_diff_window) >= 4:
            dvals = list(self._ant_diff_window)[-16:]
            dm = sum(dvals) / len(dvals)
            diff_std = math.sqrt(sum((v - dm) ** 2 for v in dvals) / len(dvals))

        raw_score = (std_val * 0.45) + (mad_val * 0.35) + (dev * 0.18) + (diff_std * 0.30)

        # Build a 32-bin visual band strip representing short-term RF energy & antenna spread
        # so the waterfall UI remains immediately informative even in Monitor RSSI fallback mode.
        bins: List[float] = []
        recent_tail = vals[-32:]
        base_med = _median(vals) if vals else rssi
        for i in range(32):
            idx = int(i * len(recent_tail) / 32)
            v = recent_tail[min(idx, len(recent_tail) - 1)]
            pert = abs(v - base_med) / 6.0
            bins.append(min(1.0, pert + min(0.5, diff_std * 0.12)))

        return raw_score, bins

    def process(self, sample: FrameSample) -> MotionUpdate:
        now = sample.timestamp
        self._timestamps.append(now)
        if sample.is_vht_bfi:
            self._vht_bfi_count += 1

        if sample.mode == "csi":
            raw_score, waterfall_row = self._compute_csi_features(sample)
        else:
            raw_score, waterfall_row = self._compute_rssi_features(sample)

        # Smooth motion score slightly to reject single-packet spikes.
        self._ema_score = 0.35 * raw_score + 0.65 * self._ema_score if self._ema_score > 0 else raw_score

        # Auto-calibrate during initial window if not calibrated yet.
        if self._cal_start_ts is None and not self._calibrated:
            self._cal_start_ts = now

        calibrating = False
        cal_progress = 1.0
        if not self._calibrated and self._cal_start_ts is not None:
            elapsed = now - self._cal_start_ts
            cal_progress = max(0.0, min(1.0, elapsed / self.calibration_seconds))
            if elapsed < self.calibration_seconds:
                calibrating = True
                if len(self._timestamps) > 4:
                    self._baseline_scores.append(self._ema_score)
            else:
                if len(self._baseline_scores) >= 5:
                    med = _median(self._baseline_scores)
                    mad = _mad(self._baseline_scores, med)
                    self._baseline_mean = med
                    self._baseline_mad = max(mad, 0.015 if sample.mode == "csi" else 0.06)
                self._calibrated = True
                cal_progress = 1.0

        thresh_motion = self._baseline_mean + self.sensitivity_sigma * self._baseline_mad
        thresh_micro = self._baseline_mean + self.micro_motion_sigma * self._baseline_mad

        # Periodically update respiration estimator in CSI mode (every 10 frames).
        if sample.mode == "csi" and len(self._ratio_series) >= 40:
            self._resp_counter += 1
            if self._resp_counter % 10 == 0:
                self._last_resp_energy, self._last_resp_bpm = estimate_respiration_band(
                    list(self._ratio_series), list(self._ratio_ts)
                )

        if calibrating:
            state = "CALIBRATING"
        else:
            if self._ema_score >= thresh_motion:
                self._last_motion_ts = now
                state = "MOTION"
            elif now - self._last_motion_ts <= self.hold_seconds:
                state = "MOTION"
            elif self._ema_score >= thresh_micro or self._last_resp_energy >= 4.5:
                self._last_micro_ts = now
                state = "MICRO-MOTION"
            elif now - self._last_micro_ts <= self.hold_seconds * 0.7:
                state = "MICRO-MOTION"
            else:
                state = "STILL"
                # Slow baseline adaptation only while genuinely still.
                self._baseline_mean = 0.995 * self._baseline_mean + 0.005 * self._ema_score

        return MotionUpdate(
            timestamp=now,
            mode=sample.mode,
            state=state,
            motion_score=round(self._ema_score, 4),
            threshold_motion=round(thresh_motion, 4),
            threshold_micro=round(thresh_micro, 4),
            baseline_mean=round(self._baseline_mean, 4),
            baseline_mad=round(self._baseline_mad, 4),
            rssi_dbm=round(float(sample.rssi_dbm), 1),
            pkt_rate_hz=round(self._compute_pkt_rate(now), 1),
            respiration_energy=round(self._last_resp_energy, 2),
            respiration_bpm=round(self._last_resp_bpm, 1) if self._last_resp_bpm is not None else None,
            waterfall_row=[round(v, 3) for v in waterfall_row],
            num_bins=len(waterfall_row),
            num_rx=sample.num_rx,
            freq_mhz=sample.freq_mhz,
            src_mac=sample.src_mac,
            vht_bfi_count=self._vht_bfi_count,
            calibrating=calibrating,
            calibration_progress=round(cal_progress, 2),
        )
