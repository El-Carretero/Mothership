"""Bounded unequal-flow MFC/CPT grid using the production MANUAL engine.

Records the observed two-input pressure surface. It does not register independent
AUTO calibrations or identify the physical cause of any cross-channel response.
"""
from __future__ import annotations

import argparse
from collections import deque
import csv
from dataclasses import replace
import json
from pathlib import Path
import time

from mfc_pair_scan import CHANNELS, PairScan, atomic_json, core, parse_grid, utc


def serpentine_grid(axis):
    values = parse_grid(",".join(str(x) for x in axis))
    if not 2 <= len(values) <= 10:
        raise ValueError("Require2..10 strictly increasing finite flow values")
    return [(q1,q2) for row,q1 in enumerate(values)
            for q2 in (values if row%2 == 0 else list(reversed(values)))]


class PairGrid(PairScan):
    def __init__(self, configs, output, axis=(300.,600.,900.), *, demo=False,
                 max_duration=1200., baseline_seconds=3., observer=None, axes=None):
        if any("provisional paired hold:" in c.setup_tag for c in configs):
            raise ValueError("Use the original paired-scan settings, not provisional AUTO-hold settings")
        if axes is None:
            self.pairs = serpentine_grid(axis)
        else:
            if len(axes) != 2:
                raise ValueError('Exactly two flow axes are required')
            axes = [parse_grid(','.join(map(str, values))) for values in axes]
            if any(not 3 <= len(values) <= 10 for values in axes):
                raise ValueError('Each axis requires 3..10 measured levels')
            self.pairs = [(q1,q2) for row,q1 in enumerate(axes[0])
                          for q2 in (axes[1] if row%2 == 0 else axes[1][::-1])]
        self.axis = sorted({q for pair in self.pairs for q in pair})
        capped = [replace(c, flow_max=min(c.flow_max,1500.), scan_max_flow=min(c.scan_max_flow,1500.),
                          high_pressure_limit=min(c.high_pressure_limit,900.),
                          scan_max_pressure=min(c.scan_max_pressure,900.)).validate() for c in configs]
        super().__init__(capped, output, [0.], demo=demo, max_duration=max_duration,
                         baseline_seconds=baseline_seconds, observer=observer)
        for cfg in self.configs[:2]:
            if max(pair[cfg.index-1] for pair in self.pairs) > min(cfg.flow_max,cfg.scan_max_flow):
                raise ValueError("Grid exceeds a channel's configured flow/scan limit")
        # Parent run() supplies startup, global lock, fresh test directory and
        # common verified shutdown. Its loop calls our paired plateau by index.
        self.grid = list(range(len(self.pairs)))
        self.report.pop("grid_sccm",None)
        self.report.update(mode="paired_unequal_flow_grid", grid_axis_sccm=self.axis,
            grid_pairs_sccm=[dict(flow1_sccm=a,flow2_sccm=b) for a,b in self.pairs],
            calibrated_map_claim=False,
            map_scope="Observed P1(Q1,Q2),P2(Q1,Q2); no independent AUTO map or causal-mechanism claim")

    def plateau(self, index):
        pair = self.pairs[index]
        desired = dict(zip(CHANNELS,pair))
        cfgs = self.configs[:2]
        window = max(3.25,*(c.scan_window for c in cfgs))
        dwell = max(c.scan_dwell for c in cfgs)
        hold = max(c.scan_hold for c in cfgs)
        started = time.monotonic()
        previous = self.views()
        # Both upward and downward steps include slew and actual-flow response.
        ramp_allowance = max(abs(desired[c.index]-(previous[str(c.index)].get("flow_acknowledged") or 0.)) /
                             c.slew_per_second+c.flow_response_timeout+5. for c in cfgs)
        settle_allowance = min(c.scan_timeout for c in cfgs)
        ramp_deadline = started+ramp_allowance
        step_deadline = ramp_deadline+settle_allowance
        settle_deadline = None
        futures, requests = [], []
        for ch in CHANNELS:
            payload = dict(mode="MANUAL",target=max(c.pressure_min for c in cfgs),manual=desired[ch])
            requests.append(dict(channel=ch,action="apply",payload=payload,
                                 submitted_mono=time.monotonic(),submitted_utc=utc()))
            futures.append(self.engine.request("apply",ch,**payload))
        self.report["requests"].extend(requests)
        self.engine.event("INFO",None,"Unequal-flow grid requests",dict(index=index,requests=requests))
        self.wait_requests(futures,"apply_grid_pair",active=True)
        for request in requests:
            request["completed_by_mono"] = time.monotonic()
        histories = {ch:deque(maxlen=20000) for ch in CHANNELS}
        last_seq = {ch:None for ch in CHANNELS}
        entered = stable_since = None
        while True:
            self.guard(active=True)
            views = self.views()
            samples = {ch:self.engine.channels[ch].latest.read() for ch in CHANNELS}
            now = time.monotonic()  # Read samples before the freshness clock.
            for c in cfgs:
                p = samples[c.index]
                if p is None or not 0 <= now-p.mono <= c.stale_seconds:
                    raise core.ControlError(f"CH{c.index}: stale pressure during grid")
            tracking = all(views[str(c.index)].get("state") == "RUNNING" and
                views[str(c.index)].get("flow_acknowledged") is not None and
                views[str(c.index)].get("flow_actual") is not None and
                abs(views[str(c.index)]["flow_acknowledged"]-desired[c.index]) < .25 and
                abs(views[str(c.index)]["flow_actual"]-desired[c.index]) <= c.flow_tolerance for c in cfgs)
            if tracking and entered is None:
                entered = now
                if settle_deadline is None:
                    settle_deadline = now+settle_allowance
            if not tracking:
                entered = stable_since = None
                for values in histories.values():
                    values.clear()
            if entered is not None:
                for ch,p in samples.items():
                    if p.seq != last_seq[ch] and p.mono >= entered:
                        histories[ch].append((p.mono,p.value))
                        last_seq[ch] = p.seq
                stats = {ch:core.window_stats(histories[ch],now,window) for ch in CHANNELS}
                good = now-entered >= max(dwell,window) and all(
                    stats[c.index] is not None and stats[c.index]["duration"] >= .95*window and
                    stats[c.index]["std"] <= c.scan_std and abs(stats[c.index]["slope"]) <= c.scan_slope and
                    abs(stats[c.index]["mean_delta"]) <= c.scan_mean_delta for c in cfgs)
                stable_since = (now if stable_since is None else stable_since) if good else None
                if stable_since is not None and now-stable_since >= hold:
                    point = dict(flow1_sccm=pair[0],flow2_sccm=pair[1],captured_utc=utc(),captured_mono=now,
                        elapsed_s=now-started,common_tracking_since_mono=entered,window_s=window,
                        common_window_start_mono=now-window,stable_hold_s=hold,
                        ramp_allowance_s=ramp_allowance,settle_allowance_s=settle_allowance,
                        channels={str(c.index):dict(pressure_mbar=stats[c.index]["median"],
                            flow_actual=views[str(c.index)]["flow_actual"],
                            flow_acknowledged=views[str(c.index)]["flow_acknowledged"],
                            pressure_age=now-samples[c.index].mono,flow_age=views[str(c.index)]["flow_age"],
                            **stats[c.index]) for c in cfgs})
                    self.report["points"].append(point)
                    atomic_json(self.output/"grid_points.json",self.report["points"])
                    self.write_csv()
                    self.engine.event("INFO",None,"Unequal-flow grid plateau accepted",point)
                    self.progress("point_complete",force=True,flow1_sccm=pair[0],flow2_sccm=pair[1])
                    return
            if settle_deadline is None and now >= ramp_deadline:
                raise core.ControlError("Both MFCs did not track the unequal-flow pair within ramp/response deadline")
            if now >= step_deadline or (settle_deadline is not None and now >= settle_deadline):
                raise core.ControlError("Both pressures did not stabilize within bounded grid settling deadline")
            self.progress("grid_settling",flow1_sccm=pair[0],flow2_sccm=pair[1],both_tracking=tracking)
            time.sleep(.05)

    def write_csv(self):
        with (self.output/"grid_points.csv").open("w",newline="",encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow(["flow1_set_sccm","flow2_set_sccm","p1_mbar","p2_mbar","flow1_sccm","flow2_sccm",
                             "p1_std_mbar","p2_std_mbar","p1_slope_mbar_s","p2_slope_mbar_s","utc"])
            for point in self.report["points"]:
                a,b = point["channels"]["1"],point["channels"]["2"]
                writer.writerow([point["flow1_sccm"],point["flow2_sccm"],a["pressure_mbar"],b["pressure_mbar"],
                    a["flow_actual"],b["flow_actual"],a["std"],b["std"],a["slope"],b["slope"],point["captured_utc"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--axis",default="300,600,900")
    parser.add_argument("--demo",action="store_true")
    args = parser.parse_args()
    result = PairGrid(core.load_configs(args.config),args.output,parse_grid(args.axis),demo=args.demo).run()
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
