"""Zero-dependency HTTP + Server-Sent Events (SSE) server for the Wi-Fi Motion Radar UI."""

from __future__ import annotations

import dataclasses
import json
import os
import queue
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set

from radar.capture import BaseCapture
from radar.dsp import FrameSample, MotionDetector, MotionUpdate


class RadarRuntime:
    """Thread-safe hub connecting Capture -> MotionDetector -> SSE clients + optional JSONL recorder."""

    def __init__(self, detector: MotionDetector, capture: BaseCapture, config: Dict[str, Any]) -> None:
        self.detector = detector
        self.capture = capture
        self.config = config
        self._lock = threading.Lock()
        self._subscribers: Set[queue.Queue[str]] = set()
        self._latest: Optional[Dict[str, Any]] = None
        self._record_fp = None
        self._record_path: Optional[str] = None
        self._last_publish_ts: float = 0.0
        self._min_publish_interval: float = 1.0 / 30.0  # Cap browser push at 30 FPS

    def handle_sample(self, sample: FrameSample) -> None:
        with self._lock:
            update: MotionUpdate = self.detector.process(sample)
            payload = dataclasses.asdict(update)
            payload["backend"] = self.capture.name
            payload["status_note"] = self.capture.status_note
            payload["packets_total"] = self.capture.packets_total
            payload["packets_matched"] = self.capture.packets_matched
            payload["filter_target"] = self.capture.filter_target
            payload["target_bssid"] = self.capture.target_bssid or ""
            payload["injection_active"] = self.capture.injection_active
            payload["injection_count"] = self.capture.injection_count
            payload["injection_error"] = self.capture.injection_error
            payload["recording"] = self._record_fp is not None
            payload["record_path"] = self._record_path or ""
            self._latest = payload

            if self._record_fp is not None:
                try:
                    self._record_fp.write(json.dumps(payload) + "\n")
                except OSError:
                    pass

            now = time.monotonic()
            if now - self._last_publish_ts < self._min_publish_interval:
                return
            self._last_publish_ts = now
            encoded = f"data: {json.dumps(payload)}\n\n"
            dead: List[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    if q.qsize() > 8:
                        q.get_nowait()
                    q.put_nowait(encoded)
                except queue.Full:
                    pass
                except Exception:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=16)
        with self._lock:
            self._subscribers.add(q)
            if self._latest is not None:
                q.put_nowait(f"data: {json.dumps(self._latest)}\n\n")
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def trigger_calibration(self) -> Dict[str, Any]:
        with self._lock:
            self.detector.start_calibration()
        return {"ok": True, "calibrating": True}

    def update_settings(self, data: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "sensitivity_sigma" in data:
                self.detector.set_sensitivity(float(data["sensitivity_sigma"]))
            if "filter_target" in data:
                self.capture.set_filter_target(bool(data["filter_target"]))
        return {
            "ok": True,
            "sensitivity_sigma": self.detector.sensitivity_sigma,
            "filter_target": self.capture.filter_target,
        }

    def toggle_recording(self, enable: bool, out_dir: str = "recordings") -> Dict[str, Any]:
        with self._lock:
            if enable and self._record_fp is None:
                os.makedirs(out_dir, exist_ok=True)
                stamp = time.strftime("%Y%m%d_%H%M%S")
                path = os.path.join(out_dir, f"session_{self.capture.name}_{stamp}.jsonl")
                self._record_fp = open(path, "w", encoding="utf-8")
                self._record_path = path
            elif not enable and self._record_fp is not None:
                try:
                    self._record_fp.flush()
                    self._record_fp.close()
                finally:
                    self._record_fp = None
            return {"ok": True, "recording": self._record_fp is not None, "record_path": self._record_path or ""}

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "backend": self.capture.name,
                "status_note": self.capture.status_note,
                "packets_total": self.capture.packets_total,
                "packets_matched": self.capture.packets_matched,
                "filter_target": self.capture.filter_target,
                "target_bssid": self.capture.target_bssid or "",
                "sensitivity_sigma": self.detector.sensitivity_sigma,
                "injection_active": self.capture.injection_active,
                "injection_count": self.capture.injection_count,
                "injection_error": self.capture.injection_error,
                "recording": self._record_fp is not None,
                "record_path": self._record_path or "",
                "router": self.config.get("router", {}),
                "latest": self._latest,
            }

    def close(self) -> None:
        self.toggle_recording(False)


def create_server(runtime: RadarRuntime, host: str, port: int, web_dir: str) -> ThreadingHTTPServer:
    index_path = os.path.join(web_dir, "index.html")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep terminal output clean during live sensing.
            return

        def _send_json(self, obj: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > 65536:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                try:
                    with open(index_path, "rb") as fp:
                        body = fp.read()
                except OSError:
                    self.send_error(HTTPStatus.NOT_FOUND, "index.html missing")
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/api/status":
                self._send_json(runtime.get_status())
                return

            if self.path == "/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = runtime.subscribe()
                try:
                    while True:
                        try:
                            msg = q.get(timeout=1.0)
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            # Send SSE heartbeat with status even before first packet arrives.
                            hb = f"event: heartbeat\ndata: {json.dumps(runtime.get_status())}\n\n"
                            self.wfile.write(hb.encode("utf-8"))
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    runtime.unsubscribe(q)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if self.path == "/api/calibrate":
                self._send_json(runtime.trigger_calibration())
                return
            if self.path == "/api/settings":
                data = self._read_json_body()
                self._send_json(runtime.update_settings(data))
                return
            if self.path == "/api/record":
                data = self._read_json_body()
                self._send_json(runtime.toggle_recording(bool(data.get("enable", False))))
                return
            self.send_error(HTTPStatus.NOT_FOUND)

    return ThreadingHTTPServer((host, port), Handler)
