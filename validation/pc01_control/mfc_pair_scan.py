"""Bounded, paired MFC/CPT scan using the production control engine.

Both channels hold the same requested flow until BOTH pass stability checks.
No DG, camera, valve, raw NEX command, or production-profile mutation is used.
The result is a paired-flow calibration slice, not an independent AUTO map.
"""
from __future__ import annotations

import argparse
from collections import deque
import csv
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import app_core as core
from shared_io import atomic_json

CHANNELS = (1, 2)


def utc():
    return datetime.now(timezone.utc).isoformat()


def parse_grid(text):
    if ":" in text:
        fields = text.split(":")
        if len(fields) != 3:
            raise ValueError("Grid format: start:end:step or comma-separated values")
        start, end, step = map(float, fields)
        if not all(math.isfinite(x) for x in (start, end, step)) or not 0 <= start < end or step <= 0:
            raise ValueError("Require finite 0 <= start < end and positive step")
        count = math.ceil((end - start) / step)
        if count > 100:
            raise ValueError("At most 101 paired scan points")
        values = [min(start + i * step, end) for i in range(count + 1)]
    else:
        values = [float(x) for x in text.split(",")]
    if not values or len(values) > 101 or any(not math.isfinite(x) or x < 0 for x in values):
        raise ValueError("Require 1..101 finite, nonnegative setpoints")
    if any(b <= a for a, b in zip(values, values[1:])):
        raise ValueError("Grid must be strictly increasing")
    return values


class PairScan:
    def __init__(self, configs, output, grid, *, demo=False, preflight_only=False,
                 max_duration=1200., baseline_seconds=3., observer=None):
        if not 1 <= max_duration <= 1200 or not .1 <= baseline_seconds <= 30:
            raise ValueError("Duration must be 1..1200 s; baseline .1..30 s")
        if [c.index for c in configs] != [1, 2, 3]:
            raise ValueError("Three configurations in CH1/CH2/CH3 order required")
        # Engine's demo plant shares one simulated bus. Assign unique simulated
        # channels even when hardware uses CH1 on two different NEX controllers.
        self.configs = [replace(c, mfc_channel=c.index if demo else c.mfc_channel).validate()
                        for c in configs]
        if self.configs[2].enabled:
            raise ValueError("CH3 must be disabled for this two-channel test")
        grid = parse_grid(",".join(str(x) for x in grid))
        for cfg in self.configs[:2]:
            if not cfg.enabled:
                raise ValueError("Both selected channels must be enabled")
            if any(x > cfg.flow_max or x > cfg.scan_max_flow for x in grid):
                raise ValueError("Grid exceeds configured flow/scan limit")
        self.output = Path(output)
        self.grid = list(grid)
        self.demo = demo
        self.preflight_only = preflight_only
        self.max_duration = max_duration
        self.baseline_seconds = baseline_seconds
        self.observer = observer
        self.engine = None
        self.lock = None
        self.started = None
        self.next_progress = 0.
        self.report = dict(schema=1, started_utc=utc(), demo=demo,
                           mode="paired_equal_flow", preflight_only=preflight_only,
                           grid_sccm=self.grid, status="preparing", points=[],
                           requests=[], errors=[], stop_errors=[], settings=[asdict(c) for c in self.configs],
                           timing_basis="host monotonic/reception timestamps; not hardware-synchronous",
                           map_scope="P1(Q,Q), P2(Q,Q); not registered as independent AUTO maps",
                           demo_channel_remap="physical MFC channel = logical index" if demo else None,
                           dg_commands=0, camera_commands=0, valve_commands=0)

    def views(self):
        values = self.engine.snapshot()
        return {str(ch): values.get(ch, {}) for ch in CHANNELS}

    def progress(self, phase, *, force=False, **extra):
        now = time.monotonic()
        if self.observer:
            self.observer(self, phase, extra)
        if force or now >= self.next_progress:
            self.next_progress = now + 1.
            value = dict(utc=utc(), phase=phase, elapsed_s=now-self.started,
                         complete_points=len(self.report["points"]), requested_points=len(self.grid),
                         channels=self.views(), **extra)
            atomic_json(self.output / "progress.json", value)
            if force:
                print(json.dumps(value, ensure_ascii=True), flush=True)

    def guard(self, *, active=False):
        if time.monotonic() - self.started > self.max_duration:
            raise core.ControlError("Overall paired test deadline reached")
        if (self.output / "STOP").exists():
            raise core.ControlError("User STOP file received")
        if self.engine.closed.is_set() or self.engine.closing:
            raise core.ControlError("Production engine stopped unexpectedly")
        if self.engine.store.failed.is_set():
            raise core.ControlError("Recording failure: " + self.engine.store.error)
        for cfg in self.configs[:2]:
            view = self.engine.snapshot().get(cfg.index, {})
            if view.get("state") in ("FAULT", "STOPPING", "DISCONNECTING"):
                raise core.ControlError(f"CH{cfg.index}: {view.get('message')}")
            p = self.engine.channels[cfg.index].latest.read()
            now = time.monotonic()
            if p is not None and p.value >= cfg.scan_max_pressure:
                raise core.ControlError(f"CH{cfg.index}: scan pressure limit {cfg.scan_max_pressure:g} mbar reached")
            if active:
                if view.get("state") not in ("RUNNING", "STARTING"):
                    raise core.ControlError(f"CH{cfg.index}: unexpected active state {view.get('state')}")
                if p is None or not 0 <= now-p.mono <= cfg.stale_seconds:
                    raise core.ControlError(f"CH{cfg.index}: pressure stale or missing")
                if view.get("flow_actual") is None:
                    raise core.ControlError(f"CH{cfg.index}: flow stale or missing")

    def wait_requests(self, futures, phase, *, active=False, timeout=10.):
        deadline = time.monotonic() + timeout
        while not all(f.done() for f in futures):
            self.guard(active=active)
            if time.monotonic() >= deadline:
                raise core.ControlError("Request completion timeout: " + phase)
            self.progress(phase)
            time.sleep(.05)
        for future in futures:
            future.result()

    def paired_request(self, action, phase, *, active=False, **payload):
        futures = []
        rows = []
        for ch in CHANNELS:
            row = dict(channel=ch, action=action, payload=payload,
                       submitted_mono=time.monotonic(), submitted_utc=utc())
            futures.append(self.engine.request(action, ch, **payload))
            rows.append(row)
        self.report["requests"].extend(rows)
        self.engine.event("INFO", None, "Paired scan request", {"phase": phase, "requests": rows})
        self.wait_requests(futures, phase, active=active)
        for row in rows:
            row["completed_by_mono"] = time.monotonic()
        return rows

    def wait_state(self, state, phase, *, active=False, timeout=30.):
        deadline = time.monotonic()+timeout
        while True:
            self.guard(active=active)
            if all(v.get("state") == state for v in self.views().values()):
                return
            if time.monotonic() >= deadline:
                raise core.ControlError(f"Timed out waiting for both channels {state}")
            self.progress(phase)
            time.sleep(.05)

    def baseline(self):
        rows = []
        end = time.monotonic()+self.baseline_seconds
        while time.monotonic() < end:
            self.guard()
            value = self.views()
            if not all(v.get("state") == "IDLE" and v.get("stop_confirmed") and
                       v.get("pressure") is not None and v.get("flow_actual") is not None
                       for v in value.values()):
                raise core.ControlError("Baseline lost fresh pressure/flow or verified OFF")
            rows.append(dict(mono=time.monotonic(), channels=value))
            self.progress("baseline")
            time.sleep(.1)
        self.report["baseline"] = rows

    def plateau(self, flow):
        cfgs = self.configs[:2]
        # At 95% temporal coverage even the shortest accepted window spans >3 s.
        window = max(3.25, *(c.scan_window for c in cfgs))
        dwell = max(c.scan_dwell for c in cfgs)
        hold = max(c.scan_hold for c in cfgs)
        history = {c.index: deque(maxlen=20000) for c in cfgs}
        last_seq = {c.index: None for c in cfgs}
        started = time.monotonic()
        entered = stable_since = None
        # Include response allowance, but do not extend a configured settling timeout.
        ramp_deadline = started + max(c.scan_timeout + flow/c.slew_per_second +
                                      2*c.flow_response_timeout for c in cfgs)
        self.paired_request("apply", "apply_pair", active=True,
                            mode="MANUAL", target=max(c.pressure_min for c in cfgs), manual=flow)
        while True:
            self.guard(active=True)
            now = time.monotonic()
            views = self.engine.snapshot()
            tracking = all(views[c.index].get("state") == "RUNNING" and
                           views[c.index].get("flow_acknowledged") is not None and
                           abs(views[c.index]["flow_acknowledged"]-flow) < .25 and
                           abs(views[c.index]["flow_actual"]-flow) <= c.flow_tolerance for c in cfgs)
            if tracking and entered is None:
                entered = now
            if entered is not None and not tracking:
                # An accepted window must lie entirely inside common tracking.
                entered = stable_since = None
                for values in history.values():
                    values.clear()
            if entered is not None:
                for c in cfgs:
                    p = self.engine.channels[c.index].latest.read()
                    if p.seq != last_seq[c.index] and p.mono >= entered:
                        history[c.index].append((p.mono, p.value))
                        last_seq[c.index] = p.seq
                stats = {c.index: core.window_stats(history[c.index], now, window) for c in cfgs}
                good = now-entered >= max(dwell, window) and all(
                    stats[c.index] is not None and
                    stats[c.index]["duration"] >= window*.95 and
                    abs(stats[c.index]["slope"]) <= c.scan_slope and
                    stats[c.index]["std"] <= c.scan_std and
                    abs(stats[c.index]["mean_delta"]) <= c.scan_mean_delta for c in cfgs)
                stable_since = (stable_since if stable_since is not None else now) if good else None
                if stable_since is not None and now-stable_since >= hold:
                    point = dict(flow_sccm=flow, captured_utc=utc(), captured_mono=now,
                                 elapsed_s=now-started, common_tracking_since_mono=entered,
                                 stable_hold_s=hold, window_s=window,
                                 common_window_start_mono=now-window,
                                 channels={str(c.index): dict(pressure_mbar=stats[c.index]["median"],
                                             flow_actual=views[c.index]["flow_actual"],
                                             flow_acknowledged=views[c.index]["flow_acknowledged"],
                                             pressure_age=views[c.index]["pressure_age"],
                                             flow_age=views[c.index]["flow_age"], **stats[c.index]) for c in cfgs})
                    self.report["points"].append(point)
                    atomic_json(self.output / "paired_points.json", self.report["points"])
                    self.write_csv()
                    self.engine.event("INFO", None, "Paired plateau accepted", point)
                    self.progress("point_complete", force=True, flow_sccm=flow)
                    return
                if now-entered > min(c.scan_timeout for c in cfgs):
                    raise core.ControlError("Both pressures did not stabilize within configured timeout")
            if now > ramp_deadline:
                raise core.ControlError("Paired step exceeded ramp/stabilization deadline")
            self.progress("settling", flow_sccm=flow, both_tracking=tracking)
            time.sleep(.05)

    def write_csv(self):
        path = self.output / "paired_points.csv"
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow(["flow_set_sccm", "p1_mbar", "p2_mbar", "flow1_sccm", "flow2_sccm",
                             "p1_std_mbar", "p2_std_mbar", "p1_slope_mbar_s", "p2_slope_mbar_s", "utc"])
            for p in self.report["points"]:
                a,b = p["channels"]["1"],p["channels"]["2"]
                writer.writerow([p["flow_sccm"],a["pressure_mbar"],b["pressure_mbar"],
                                 a["flow_actual"],b["flow_actual"],a["std"],b["std"],
                                 a["slope"],b["slope"],p["captured_utc"]])

    def finish(self):
        if self.engine is None:
            return
        try:
            if not self.engine.closed.is_set():
                stop = self.engine.request("stop_all")
                stop.result(timeout=3)
                deadline = time.monotonic()+8
                while time.monotonic() < deadline:
                    values = self.views()
                    if all(v.get("stop_confirmed") for v in values.values()):
                        break
                    time.sleep(.05)
            self.report["final_channels"] = self.views()
            self.report["stop_confirmed_both"] = all(v.get("stop_confirmed", False) for v in self.views().values())
            if not self.report["stop_confirmed_both"]:
                self.report["stop_errors"].append("Zero/OFF plus configured flow tolerance not confirmed for both channels")
        except Exception as exc:
            self.report["stop_errors"].append(str(exc))
        try:
            self.engine.shutdown(timeout=20)
            if self.engine.close_error:
                self.report["stop_errors"].append(self.engine.close_error)
        except Exception as exc:
            self.report["stop_errors"].append(str(exc))
        self.report["engine_closed"] = self.engine.closed.is_set()
        self.report["physical_zero_flow_independently_verified"] = False

    def run(self):
        self.output.mkdir(parents=True, exist_ok=False)
        self.started = time.monotonic()
        try:
            if not self.demo:
                self.lock = core.InstanceLock(core.user_data_dir()/"laboratory.lock")
            core.save_configs(self.output/"settings.json", self.configs)
            self.engine = core.Engine(self.configs, self.output, demo=self.demo)
            self.report["session_directory"] = str(self.engine.store.directory)
            self.paired_request("connect", "connecting")
            self.wait_state("IDLE", "connecting", timeout=30)
            self.baseline()
            if not self.preflight_only:
                self.paired_request("apply", "prepare_zero", mode="MANUAL",
                                    target=max(c.pressure_min for c in self.configs[:2]), manual=0.)
                self.paired_request("start", "starting")
                # Request futures can complete before the engine publishes its
                # next snapshot. Engine startup checks freshness; common pressure
                # and fault guards remain active while the view leaves IDLE.
                self.wait_state("RUNNING", "starting", timeout=15)
                for flow in self.grid:
                    self.plateau(flow)
            self.report["status"] = "preflight_complete" if self.preflight_only else "completed"
        except BaseException as exc:
            self.report["status"] = "aborted"
            self.report["errors"].append(f"{type(exc).__name__}: {exc}")
            self.report["traceback"] = traceback.format_exc()
        finally:
            self.finish()
            if self.report["stop_errors"]:
                self.report["status"] = "stop_unconfirmed"
            self.report["finished_utc"] = utc()
            self.report["elapsed_s"] = time.monotonic()-self.started
            try:
                atomic_json(self.output/"summary.json", self.report)
                atomic_json(self.output/"progress.json", dict(status=self.report["status"],
                            completed_points=len(self.report["points"]), requested_points=len(self.grid),
                            errors=self.report["errors"], stop_errors=self.report["stop_errors"],
                            final_channels=self.report.get("final_channels", {})))
            finally:
                if self.lock and (self.engine is None or self.engine.closed.is_set()):
                    self.lock.close()
        print(json.dumps(dict(status=self.report["status"], output=str(self.output),
                              points=len(self.report["points"]), errors=self.report["errors"],
                              stop_errors=self.report["stop_errors"])), flush=True)
        return self.report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--grid", default="150:1000:50")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--max-duration", type=float, default=1200.)
    parser.add_argument("--baseline-seconds", type=float, default=3.)
    args = parser.parse_args()
    configs = core.load_configs(args.config)
    result = PairScan(configs, args.output, parse_grid(args.grid), demo=args.demo,
                      preflight_only=args.preflight_only, max_duration=args.max_duration,
                      baseline_seconds=args.baseline_seconds).run()
    return 0 if result["status"] in ("completed", "preflight_complete") else 1


if __name__ == "__main__":
    raise SystemExit(main())
