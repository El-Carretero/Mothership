"""Bounded two-channel pressure trim/hold test using the production AUTO loop.

Paired equal-flow data supplies an explicitly provisional seed, not an independent
calibration. Every setting/map is confined to a new, uniquely signed test directory.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import asdict, replace
import json
import math
from pathlib import Path
import statistics
import time
import traceback
import uuid

from mfc_pair_scan import CHANNELS, PairScan, atomic_json, core, utc


class PairHold(PairScan):
    def __init__(self, configs, output, paired_points, *, target=570., demo=False,
                 max_duration=600., baseline_seconds=3., seed_timeout=60.,
                 settle_timeout=180., window_seconds=5., stable_seconds=10.,
                 hold_seconds=120., error_tolerance=1., std_limit=.3,
                 slope_limit=.15, observer=None):
        numeric = (target, max_duration, seed_timeout, settle_timeout, window_seconds,
                   stable_seconds, hold_seconds, error_tolerance, std_limit, slope_limit)
        if any(not math.isfinite(x) or x <= 0 for x in numeric):
            raise ValueError("All test parameters must be positive and finite")
        if max_duration > 600 or seed_timeout > 60 or settle_timeout > 180:
            raise ValueError("Maximum durations: overall600, seed60, AUTO settle180 seconds")
        if window_seconds < 1 or hold_seconds > 120:
            raise ValueError("Window must be at least1 second and hold at most120 seconds")
        tag = f"provisional paired hold:{Path(output).name}:{uuid.uuid4().hex}"
        capped = [replace(c, flow_max=min(c.flow_max, 1000.),
                          scan_max_flow=min(c.scan_max_flow, 1000.),
                          high_pressure_limit=min(c.high_pressure_limit, 900.),
                          scan_max_pressure=min(c.scan_max_pressure, 900.),
                          trim_limit=min(c.trim_limit, 50.),
                          setup_tag=tag).validate() for c in configs]
        super().__init__(capped, output, [0.], demo=demo, max_duration=max_duration,
                         baseline_seconds=baseline_seconds, observer=observer)
        self.target = target
        self.seed_timeout, self.settle_timeout = seed_timeout, settle_timeout
        self.window, self.stable_seconds, self.hold_seconds = window_seconds, stable_seconds, hold_seconds
        self.error_tolerance, self.std_limit, self.slope_limit = error_tolerance, std_limit, slope_limit
        self.maps, self.feedforward = {}, {}
        for cfg in self.configs[:2]:
            points = [dict(flow=p["flow_sccm"], pressure_mbar=p["channels"][str(cfg.index)]["pressure_mbar"],
                           stable=True) for p in paired_points if p["flow_sccm"] <= cfg.flow_max]
            mapping = core.EquilibriumMap.build(points, cfg, demo, "provisional_paired_equal_flow_seed")
            self.maps[cfg.index] = mapping
            self.feedforward[cfg.index] = mapping.interpolate(target)[0]
        self.histories = {ch: deque(maxlen=20000) for ch in CHANNELS}
        self.last_seq = {ch: None for ch in CHANNELS}
        self.hold_values = {ch: [] for ch in CHANNELS}
        self.last_observed = None
        self.observations_file = None
        self.next_flush = 0.
        self.report.update(mode="paired_pressure_AUTO_hold", target_mbar=target,
            calibrated_map_claim=False, map_scope="Provisional diagonal seed P1(Q,Q),P2(Q,Q); no independent calibration",
            map_source="provisional_paired_equal_flow_seed", feedforward_sccm=self.feedforward,
            seed_timeout_seconds=seed_timeout, settle_timeout_seconds=settle_timeout,
            stability_window_seconds=window_seconds, stable_required_seconds=stable_seconds,
            hold_requested_seconds=hold_seconds, hold_start_mono=None, hold_end_mono=None,
            hold_completed=False, hold_metrics={}, trim_saturation_seconds={str(ch): 0. for ch in CHANNELS},
            acceptance=dict(error_mbar=error_tolerance, std_mbar=std_limit, slope_mbar_s=slope_limit,
                scope="All unique latest CPT observations during fixed hold; raw full-rate frames remain in session SQLite"),
            seed_points=paired_points)

    def clear_history(self):
        for ch in CHANNELS:
            self.histories[ch].clear()
            self.last_seq[ch] = None

    def observe(self, phase):
        self.guard(active=True)
        now = time.monotonic()
        views = self.views()
        row = dict(mono=now, utc=utc(), phase=phase, channels={})
        elapsed = 0. if self.last_observed is None else now-self.last_observed
        self.last_observed = now
        for cfg in self.configs[:2]:
            ch = cfg.index
            p = self.engine.channels[ch].latest.read()
            sample_now = time.monotonic()
            v = views[str(ch)]
            if p is None or not 0 <= sample_now-p.mono <= cfg.stale_seconds or v.get("flow_actual") is None:
                raise core.ControlError(f"CH{ch}: fresh pressure and actual flow required")
            unique = p.seq != self.last_seq[ch]
            if unique:
                self.last_seq[ch] = p.seq
                self.histories[ch].append((p.mono, p.value))
            stats = core.window_stats(self.histories[ch], sample_now, self.window)
            trim = v.get("trim", 0.) or 0.
            if v.get("mode") == "AUTO" and abs(trim) >= cfg.trim_limit-.05:
                self.report["trim_saturation_seconds"][str(ch)] += elapsed
            value = dict(pressure_mono=p.mono, pressure_seq=p.seq, pressure_mbar=p.value,
                         error_mbar=p.value-self.target, pressure_age=sample_now-p.mono,
                         flow_age=v.get("flow_age"), flow_actual=v["flow_actual"],
                         flow_acknowledged=v.get("flow_acknowledged"), mode=v.get("mode"),
                         trim=trim, auto_state=v.get("auto_state"), rolling_stats=stats)
            row["channels"][str(ch)] = value
            if phase == "hold" and unique and p.mono >= self.report["hold_start_mono"]:
                self.hold_values[ch].append(dict(value))
        self.observations_file.write(json.dumps(row, ensure_ascii=True)+"\n")
        if now >= self.next_flush:
            self.observations_file.flush()
            self.next_flush = now+1
        self.progress(phase, target_mbar=self.target)
        return row

    def tracking(self, row, fixed=None):
        for cfg in self.configs[:2]:
            v = row["channels"][str(cfg.index)]
            ack = v["flow_acknowledged"]
            if ack is None or abs(v["flow_actual"]-ack) > cfg.flow_tolerance:
                return False
            if fixed is not None and abs(ack-fixed[cfg.index]) >= .25:
                return False
        return True

    def seed_settle(self):
        futures, rows = [], []
        for ch in CHANNELS:
            payload = dict(mode="MANUAL", target=self.target, manual=self.feedforward[ch])
            rows.append(dict(channel=ch, action="apply", payload=payload, submitted_mono=time.monotonic(), submitted_utc=utc()))
            futures.append(self.engine.request("apply", ch, **payload))
        self.report["requests"].extend(rows)
        self.engine.event("INFO", None, "Provisional feedforward requests", rows)
        self.wait_requests(futures, "seed_apply", active=True)
        deadline = time.monotonic()+self.seed_timeout
        entered = stable = None
        self.clear_history()
        while time.monotonic() < deadline:
            row = self.observe("seed_settling")
            now = row["mono"]
            tracking = self.tracking(row, self.feedforward)
            if not tracking:
                entered = stable = None
                self.clear_history()
            elif entered is None:
                entered = now
                self.clear_history()
            good = entered is not None and now-entered >= self.window
            for cfg in self.configs[:2]:
                stats = row["channels"][str(cfg.index)]["rolling_stats"]
                good = good and stats is not None and stats["duration"] >= .9*self.window and \
                       stats["std"] <= cfg.scan_std and abs(stats["slope"]) <= cfg.scan_slope and \
                       abs(stats["mean_delta"]) <= cfg.scan_mean_delta
            stable = (now if stable is None else stable) if good else None
            if stable is not None and now-stable >= min(3., self.stable_seconds):
                self.report["seed_settled"] = row
                self.progress("seed_settled", force=True)
                return
            time.sleep(.05)
        raise core.ControlError("Manual provisional seed did not settle within the bounded deadline")

    def auto_settle(self):
        started = time.monotonic()
        self.paired_request("apply", "switch_AUTO", active=True,
                            mode="AUTO", target=self.target, manual=0.)
        # Applying settings can finish before their next published snapshot.
        while not all(v.get("mode") == "AUTO" for v in self.views().values()):
            self.guard(active=True)
            if time.monotonic()-started > 10:
                raise core.ControlError("AUTO mode publication timeout")
            time.sleep(.05)
        self.report["auto_started_mono"] = time.monotonic()
        self.clear_history()
        stable = None
        while time.monotonic()-started < self.settle_timeout:
            row = self.observe("auto_settling")
            now = row["mono"]
            good = self.tracking(row)
            for ch in CHANNELS:
                v = row["channels"][str(ch)]
                stats = v["rolling_stats"]
                recent = [p for t,p in self.histories[ch] if t >= now-self.window]
                good = good and stats is not None and stats["duration"] >= .9*self.window and \
                       stats["std"] <= self.std_limit and abs(stats["slope"]) <= self.slope_limit and \
                       all(abs(p-self.target) <= self.error_tolerance for p in recent)
            stable = (now if stable is None else stable) if good else None
            if stable is not None and now-stable >= self.stable_seconds:
                self.report["auto_settled"] = row
                self.report["auto_stable_since_mono"] = stable
                self.progress("auto_settled", force=True)
                return
            time.sleep(.05)
        raise core.ControlError("AUTO did not stabilize within the bounded deadline; trim limits unchanged")

    def hold(self):
        self.report["hold_start_mono"] = time.monotonic()
        self.report["hold_start_utc"] = utc()
        end = self.report["hold_start_mono"]+self.hold_seconds
        self.progress("hold_started", force=True)
        try:
            while time.monotonic() < end:
                self.observe("hold")
                time.sleep(.05)
            self.guard(active=True)
            self.report["hold_completed"] = True
        finally:
            self.report["hold_end_mono"] = time.monotonic()
            self.report["hold_end_utc"] = utc()
            self.report["hold_actual_seconds"] = self.report["hold_end_mono"]-self.report["hold_start_mono"]
            self.hold_metrics()

    def hold_metrics(self):
        passed = self.report["hold_completed"]
        for cfg in self.configs[:2]:
            ch = cfg.index
            rows = self.hold_values[ch]
            values = [r["pressure_mbar"] for r in rows]
            coverage = rows[-1]["pressure_mono"]-rows[0]["pressure_mono"] if len(rows)>1 else 0.
            if len(values) < 2:
                self.report["hold_metrics"][str(ch)] = dict(n=len(values), passed=False)
                passed = False
                continue
            rolling = [r["rolling_stats"] for r in rows if r["rolling_stats"]]
            worst_rolling_std = max((s["std"] for s in rolling), default=None)
            worst_rolling_slope = max((abs(s["slope"]) for s in rolling), default=None)
            first_gap = rows[0]["pressure_mono"]-self.report["hold_start_mono"]
            last_gap = self.report["hold_end_mono"]-rows[-1]["pressure_mono"]
            largest_gap = max((b["pressure_mono"]-a["pressure_mono"] for a,b in zip(rows, rows[1:])), default=0.)
            metrics = dict(n=len(values), mean_mbar=statistics.mean(values), std_mbar=statistics.stdev(values),
                min_mbar=min(values), max_mbar=max(values), max_abs_error_mbar=max(abs(p-self.target) for p in values),
                outside_tolerance_count=sum(abs(p-self.target)>self.error_tolerance for p in values),
                worst_rolling_std_mbar=worst_rolling_std, worst_rolling_abs_slope_mbar_s=worst_rolling_slope,
                missing_rolling_window_count=len(rows)-len(rolling), coverage_seconds=coverage,
                first_sample_gap_seconds=first_gap, last_sample_gap_seconds=last_gap,
                largest_sample_gap_seconds=largest_gap,
                max_abs_trim_sccm=max(abs(r["trim"]) for r in rows), pressure_latest_only=True,
                flow_tracking_violation_count=sum(r["flow_acknowledged"] is None or
                    abs(r["flow_actual"]-r["flow_acknowledged"])>cfg.flow_tolerance for r in rows))
            metrics["passed"] = (0 <= first_gap <= cfg.stale_seconds and 0 <= last_gap <= cfg.stale_seconds and
                largest_gap <= cfg.stale_seconds and len(values)>=5 and len(rolling)==len(rows) and
                metrics["outside_tolerance_count"] == 0 and metrics["std_mbar"]<=self.std_limit and
                worst_rolling_std is not None and worst_rolling_std<=self.std_limit and
                worst_rolling_slope is not None and worst_rolling_slope<=self.slope_limit and
                metrics["flow_tracking_violation_count"] == 0)
            self.report["hold_metrics"][str(ch)] = metrics
            passed = passed and metrics["passed"]
        self.report["hold_passed"] = bool(passed)

    def run(self):
        self.output.mkdir(parents=True, exist_ok=False)
        self.started = time.monotonic()
        try:
            if not self.demo:
                self.lock = core.InstanceLock(core.user_data_dir()/"laboratory.lock")
            core.save_configs(self.output/"settings.json", self.configs)
            repository = core.MapRepository(self.output)
            self.report["provisional_map_files"] = {str(ch): str(repository.save(self.maps[ch], self.configs[ch-1],
                dict(status="provisional_seed_only", independently_validated=False, paired_equal_flow=True))) for ch in CHANNELS}
            self.observations_file = (self.output/"observations.jsonl").open("w", encoding="utf-8")
            self.engine = core.Engine(self.configs, self.output, demo=self.demo)
            self.report["session_directory"] = str(self.engine.store.directory)
            self.paired_request("connect", "connecting")
            self.wait_state("IDLE", "connecting", timeout=30)
            self.baseline()
            self.paired_request("apply", "prepare_zero", mode="MANUAL", target=self.target, manual=0.)
            self.paired_request("start", "starting")
            self.wait_state("RUNNING", "starting", timeout=15)
            self.seed_settle()
            self.auto_settle()
            self.hold()
            self.report["status"] = "completed" if self.report["hold_passed"] else "failed_hold"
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
                if self.observations_file:
                    self.observations_file.close()
                atomic_json(self.output/"summary.json", self.report)
                atomic_json(self.output/"progress.json", dict(status=self.report["status"],
                    target_mbar=self.target, hold_completed=self.report["hold_completed"],
                    hold_passed=self.report.get("hold_passed", False), errors=self.report["errors"],
                    stop_errors=self.report["stop_errors"], final_channels=self.report.get("final_channels", {})))
            finally:
                if self.lock and (self.engine is None or self.engine.closed.is_set()):
                    self.lock.close()
        print(json.dumps(dict(status=self.report["status"], output=str(self.output),
            hold_passed=self.report.get("hold_passed", False), errors=self.report["errors"],
            stop_errors=self.report["stop_errors"])), flush=True)
        return self.report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--paired-points", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--target", type=float, default=570.)
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    result = PairHold(core.load_configs(args.config), args.output,
                      json.loads(args.paired_points.read_text(encoding="utf-8")),
                      target=args.target, demo=args.demo).run()
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
