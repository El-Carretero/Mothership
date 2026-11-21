"""Measure a local, run-only equilibrium map while both pressure lines are active."""

from collections import deque
import math
import statistics
import time

import app_core as core

from .pressure_band import in_operating_band


NEIGHBORHOOD_MBAR = 12.0
LEVEL_STEP_MBAR = 6.0
PRESSURE_HEADROOM_MBAR = 15.0
MAX_FLOW_STEP = 24.0
MAX_ATTEMPTS_PER_LEVEL = 5
CALIBRATION_SECONDS = 180.0
PLATEAU_SECONDS = 4.0
TARGET_HOLD_SECONDS = 10.0


class CalibrationUnavailable(core.ControlError):
    """The paired lines stayed healthy but did not provide a qualified local map."""


def _read(sequence, configs):
    state = sequence.check(active=True)
    pressure = {ch: sequence.engine.channels[ch].latest.read() for ch in configs}
    now = time.monotonic()
    for ch, cfg in configs.items():
        view, sample = state[ch], pressure[ch]
        if sample is None or not 0 <= now - sample.mono <= cfg.stale_seconds:
            raise core.ControlError(f"CH{ch}: stale CPT data during pressure recalibration")
        age = view.get("flow_age")
        flow_limit = max(1.5, cfg.serial_timeout * 3, cfg.poll_interval * 3)
        if age is None or not 0 <= age <= flow_limit:
            raise core.ControlError(f"CH{ch}: stale flow readback during pressure recalibration")
        if any(x is None or not math.isfinite(x) for x in
               (sample.value, view.get("flow_acknowledged"), view.get("flow_actual"))):
            raise core.ControlError(f"CH{ch}: invalid pressure or flow readback during pressure recalibration")
        cap = min(cfg.high_pressure_limit, sequence.targets[ch] + PRESSURE_HEADROOM_MBAR)
        if sample.value >= cap:
            raise core.ControlError(f"CH{ch}: reached {cap:g} mbar recalibration pressure limit")
    return now, state, pressure


def _audit_level(sequence, levels):
    if isinstance(sequence.target, (list, tuple)):
        return [levels[ch] for ch in (1, 2)]
    return levels[1]


def _plateau(sequence, configs, levels, requested, deadline):
    sequence.apply("MANUAL", requested)
    history = {ch: deque() for ch in configs}
    until = min(deadline, time.monotonic() + 26.0)
    direct_since = None
    candidate = None
    target_level = levels == sequence.targets
    while time.monotonic() < until:
        now, state, samples = _read(sequence, configs)
        tracking = sequence.tracking(state, requested)
        if not tracking or any(state[ch]["mode"] != "MANUAL" for ch in configs):
            for rows in history.values():
                rows.clear()
            candidate = direct_since = None
            time.sleep(0.08)
            continue

        for ch, rows in history.items():
            sample = samples[ch]
            if rows and sample.mono - rows[-1][0] > configs[ch].stale_seconds:
                rows.clear()
                candidate = direct_since = None
            if not rows or sample.mono > rows[-1][0]:
                rows.append((sample.mono, sample.value, state[ch]["flow_acknowledged"], state[ch]["flow_actual"]))
            while rows and rows[0][0] < now - PLATEAU_SECONDS:
                rows.popleft()

        direct = target_level and all(
            in_operating_band(sample.value, sequence.targets[ch]) for ch, sample in samples.items()
        )
        if not direct:
            direct_since = None
        elif direct_since is None:
            direct_since = max(sample.mono for sample in samples.values())
        stats = {
            ch: core.window_stats([(stamp, pressure) for stamp, pressure, _, _ in rows],
                                  now, PLATEAU_SECONDS, min_count=15)
            for ch, rows in history.items()
        }
        if all(item and item["duration"] >= 3.6 and item["std"] <= 0.85
               and abs(item["slope"]) <= 0.45 for item in stats.values()):
            held = 0.0 if direct_since is None else max(0.0, min(s.mono for s in samples.values()) - direct_since)
            candidate = {
                "level_mbar": _audit_level(sequence, levels),
                "target_band_seconds": held,
                "channels": {
                    ch: {
                        "pressure_mbar": stats[ch]["median"],
                        "pressure_sd_mbar": stats[ch]["std"],
                        "ack_sccm": statistics.median(row[2] for row in rows),
                        "actual_sccm": statistics.median(row[3] for row in rows),
                    }
                    for ch, rows in history.items()
                },
            }
            near = all(in_operating_band(row["pressure_mbar"], sequence.targets[ch])
                       for ch, row in candidate["channels"].items())
            if not target_level or not near or held >= TARGET_HOLD_SECONDS:
                return candidate
        time.sleep(0.08)
    _, state, _ = _read(sequence, configs)
    if not sequence.tracking(state):
        raise core.ControlError("MFC actual flow did not track acknowledged commands during recalibration")
    if any(state[ch]["mode"] != "MANUAL" for ch in configs) or not sequence.tracking(state, requested):
        raise core.ControlError("MFC manual commands were not acknowledged during recalibration")
    if candidate is None:
        raise CalibrationUnavailable(f"No stable paired plateau near {_audit_level(sequence, levels)} mbar")
    return candidate


def _gain(readings, fallback):
    p, q = readings[-1]["pressure_mbar"], readings[-1]["ack_sccm"]
    for previous in reversed(readings[:-1]):
        dp, dq = p - previous["pressure_mbar"], q - previous["ack_sccm"]
        if abs(dp) >= 2.0 and dp * dq > 0:
            return core.clamp(dq / dp, 0.9, 3.5)
    return core.clamp(fallback, 0.9, 3.5)


def _command(pressure, flow, level, gain, cfg):
    correction = core.clamp(0.95 * gain * (level - pressure), -MAX_FLOW_STEP, MAX_FLOW_STEP)
    return round(core.clamp(flow + correction, 0.0, cfg.flow_max), 2)


def _map(cfg, old, observations, target, direct, demo):
    current = sorted({
        (r["pressure_mbar"], r["ack_sccm"])
        for r in observations if abs(r["pressure_mbar"] - target) <= NEIGHBORHOOD_MBAR
    })
    lower = [(p, q) for p, q in current if p < target]
    upper = [(p, q) for p, q in current if p > target]
    brackets = [(lo, hi) for lo in lower for hi in upper if lo[1] < hi[1] and hi[0] - lo[0] >= 2.0]
    if brackets:
        points = list(min(brackets, key=lambda pair: pair[1][0] - pair[0][0]))
        method = "local_interpolation"
    elif direct is not None:
        points = [(target, direct["ack_sccm"])]
        method = "verified_target_plateau"
    else:
        raise CalibrationUnavailable(f"CH{cfg.index}: no measured target bracket or verified target plateau")
    fitted = list(points)
    historical = [(p, q) for p, q in old.points if abs(p - target) > NEIGHBORHOOD_MBAR]
    for node in current + historical:
        if node in points:
            continue
        # Retain the measured interpolation segment, or the separately confirmed direct target.
        if len(fitted) == 2 and fitted[0][0] <= node[0] <= fitted[-1][0]:
            continue
        before = [x for x in points if x[0] <= node[0]]
        after = [x for x in points if x[0] > node[0]]
        if before and (node[0] - max(before)[0] < 0.25 or node[1] <= max(before)[1]):
            continue
        if after and (min(after)[0] - node[0] < 0.25 or node[1] >= min(after)[1]):
            continue
        points = sorted([*points, node])
    if len(points) < 3:
        raise CalibrationUnavailable(f"CH{cfg.index}: fewer than three monotonic map knots")
    mapping = core.EquilibriumMap.build(
        [{"pressure_mbar": p, "flow": q, "stable": True} for p, q in points],
        cfg, demo, source="run_local_pressure_recovery",
    )
    source = {"method": method, "fitted_knots": fitted, "feedforward_sccm": mapping.interpolate(target)[0]}
    if method == "verified_target_plateau":
        source["observed_pressure_mbar"] = direct["pressure_mbar"]
    return mapping, source


def recalibrate(sequence):
    """Return validated per-channel maps and their audit; the caller owns restart and shutdown."""
    targets = sequence.targets
    configs = {cfg.index: cfg for cfg in sequence.configs}
    if set(configs) != {1, 2}:
        raise core.ValidationError("Pressure recalibration requires channels 1 and 2")
    old = {ch: sequence.engine.channels[ch].mapping for ch in configs}
    if any(mapping is None for mapping in old.values()):
        raise core.ValidationError("Pressure recalibration needs the registered paired maps")
    old_gains = {ch: mapping.interpolate(targets[ch])[1] for ch, mapping in old.items()}
    upper = {
        ch: min(cfg.high_pressure_limit, targets[ch] + PRESSURE_HEADROOM_MBAR) - 3.0
        for ch, cfg in configs.items()
    }
    ordered_levels = []
    for offset in (-LEVEL_STEP_MBAR, 0.0, LEVEL_STEP_MBAR):
        levels = {ch: targets[ch] + offset for ch in configs}
        if all(cfg.pressure_min <= levels[ch] <= upper[ch] for ch, cfg in configs.items()):
            ordered_levels.append(levels)
    if targets not in ordered_levels or len(ordered_levels) < 2:
        raise CalibrationUnavailable("Insufficient pressure room for a conservative local scan")
    deadline = time.monotonic() + CALIBRATION_SECONDS
    audit = {
        "target_mbar": sequence.target,
        "planned_levels_mbar": [_audit_level(sequence, levels) for levels in ordered_levels],
        "plateaus": [],
        "channels": {},
    }
    sequence.checkpoint("pressure_recalibrating", pressure_recovery=audit)
    measured = {ch: [] for ch in configs}
    _, state, samples = _read(sequence, configs)
    if not sequence.tracking(state):
        raise core.ControlError("Untracked flow at entry to pressure recalibration")
    direct = None
    for levels in ordered_levels:
        requested = {
            ch: _command(
                samples[ch].value, state[ch]["flow_acknowledged"], levels[ch],
                _gain(measured[ch], old_gains[ch]) if measured[ch] else old_gains[ch], cfg,
            )
            for ch, cfg in configs.items()
        }
        for _ in range(MAX_ATTEMPTS_PER_LEVEL):
            if time.monotonic() >= deadline:
                break
            point = _plateau(sequence, configs, levels, requested, deadline)
            audit["plateaus"].append(point)
            for ch, row in point["channels"].items():
                measured[ch].append(row)
            sequence.checkpoint("pressure_recalibrating", pressure_recovery=audit)
            if point["target_band_seconds"] >= TARGET_HOLD_SECONDS:
                direct = point["channels"]
            if all(in_operating_band(row["pressure_mbar"], levels[ch])
                   for ch, row in point["channels"].items()):
                break
            updated = {
                ch: _command(row["pressure_mbar"], row["ack_sccm"], levels[ch],
                             _gain(measured[ch], old_gains[ch]), configs[ch])
                if not in_operating_band(row["pressure_mbar"], levels[ch]) else requested[ch]
                for ch, row in point["channels"].items()
            }
            if updated == requested:
                break
            requested = updated
        _, state, samples = _read(sequence, configs)
        if time.monotonic() >= deadline:
            break
    result = {}
    for ch, cfg in configs.items():
        result[ch], audit["channels"][ch] = _map(
            cfg, old[ch], measured[ch], targets[ch], direct[ch] if direct else None, sequence.engine.demo,
        )
    sequence.checkpoint("pressure_recalibrated", pressure_recovery=audit)
    return result, audit

