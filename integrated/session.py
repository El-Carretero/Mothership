"""Associate PC pressure telemetry with an acquisition without changing its timing."""
from __future__ import annotations

import csv
from dataclasses import asdict
import json
from pathlib import Path
import threading
import time

from app_core import atomic_json
from version import APP_VERSION, MFCPT_VERSION, ACQUISITION_VERSION


FIELDS = ["sample_wall", "sample_monotonic", "channel", "wall", "name", "state",
          "pressure", "pressure_age", "pressure_label", "flow_actual", "flow_age",
          "flow_unit", "flow_requested", "flow_commanded", "flow_acknowledged",
          "mode", "configured_target", "manual", "stop_confirmed", "demo"]


class CaptureJournal:
    def __init__(self, path, engine, interval=0.1, on_error=None):
        self.path = Path(path)
        self.engine = engine
        self.stop_event = threading.Event()
        self.interval = interval
        self.error = None
        self.on_error = on_error
        self.rows = 0
        self.start = time.time()
        self.file = (self.path / "pressure_flow.csv").open("w", newline="", encoding="utf-8-sig")
        self.writer = csv.DictWriter(self.file, fieldnames=FIELDS, extrasaction="ignore")
        self.writer.writeheader()
        self.metadata = {
            "schema": 1, "application": f"Gas Interferometry Control {APP_VERSION}",
            "mfcpt_version": MFCPT_VERSION, "acquisition_version": ACQUISITION_VERSION,
            "demo": engine.demo, "session_database": str(engine.store.db_path.resolve()),
            "started_wall": self.start, "sampling_interval_s": interval,
            "time_basis": "PC wall/monotonic observation time; not camera exposure or DG T0",
            "scope": "capture workflow, including optional analysis",
            "channels": [asdict(c) for c in engine.configs],
            "initial_snapshot": engine.snapshot(), "status": "recording",
        }
        try:
            atomic_json(self.path / "pressure_flow_link.json", self.metadata)
            self.sample()
        except BaseException:
            self.file.close()
            raise
        self.thread = threading.Thread(target=self._run, name="Capture pressure journal", daemon=False)
        self.thread.start()

    def sample(self):
        wall, mono = time.time(), time.monotonic()
        for idx, view in self.engine.snapshot().items():
            self.writer.writerow({**view, "sample_wall": wall, "sample_monotonic": mono, "channel": idx})
            self.rows += 1
        self.file.flush()

    def _run(self):
        try:
            while not self.stop_event.wait(self.interval):
                self.sample()
        except Exception as exc:
            self.error = str(exc)
            if self.on_error:
                self.on_error(self.error)

    def close(self, status, error=None):
        self.stop_event.set()
        self.thread.join()
        try:
            if self.error is None:
                self.sample()
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.file.close()
        self.metadata.update(
            ended_wall=time.time(), status=status, workflow_error=error,
            telemetry_error=self.error, rows=self.rows, final_snapshot=self.engine.snapshot(),
        )
        if self.error:
            self.metadata["status"] = "telemetry_failed"
        atomic_json(self.path / "pressure_flow_link.json", self.metadata)
        if self.error:
            raise OSError("Pressure/flow sidecar could not be saved completely: " + self.error)


def capture_with_telemetry(config, emit, cancel, engine, capture=None):
    if capture is None:
        from dualcam.engine import run_capture
        capture = run_capture
    expected = "demo" if engine.demo else "hardware"
    if config.get("backend") != expected:
        raise ValueError("Pressure/flow and camera modes must match; restart in the required mode.")
    journal = None
    status, failure = "complete", None

    def telemetry_failed(error):
        # Cancel the acquisition immediately; MFC control has its own stop policy.
        cancel.set()
        engine.event("ERROR", None, "Pressure/flow recording failed; cancelling camera workflow", {"error": error})
        emit({"type": "log", "message": f"압력·유량 기록 오류로 촬영 중단 요청: {error}"})

    def forward(event):
        nonlocal journal, status
        if event.get("type") == "experiment":
            journal = CaptureJournal(event["path"], engine, on_error=telemetry_failed)
            engine.event("INFO", None, "Camera experiment started", {"path": event["path"]})
        if event.get("type") == "done" and event.get("stage") == "capture":
            status = event["status"]
        emit(event)

    try:
        return capture(config, forward, cancel)
    except BaseException as exc:
        status, failure = "failed", str(exc)
        raise
    finally:
        if journal:
            try:
                journal.close(status, failure)
            except Exception as exc:
                status = "telemetry_failed"
                emit({"type": "log", "message": f"압력·유량 기록 저장 오류: {exc}"})
                if failure is None:
                    raise
            finally:
                engine.event("ERROR" if status in ("failed", "telemetry_failed") else "INFO", None, "Camera experiment ended",
                             {"path": str(journal.path), "status": status, "error": failure})
