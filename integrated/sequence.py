"""Run Mothership pressure preparation and the Temporal v1.6.2 delay scan."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from uuid import uuid4

import app_core as core
from dualcam.cameras import CameraError, enumerate_cameras
from dualcam.config import merge_defaults, settings_path
from dualcam.dg645 import validate_timing
from temporal_v162 import run_continuous
from temporal_v162.archive_storage import DEFAULT_ARCHIVE_ROOT, LOCAL_RESERVE
from temporal_v162.dg_separated import SeparatedDG
from temporal_v162.run_scan import (
    confirmed_unfired, execute_scan, make_plan, next_routed_cycle, packed_bytes_per_cycle,
)

from .capture_storage import CaptureDrivePool, DEFAULT_CAPTURE_DRIVES, DRIVE_RESERVE_BYTES, pressure_label
from .pressure_band import OPERATING_ERROR_MBAR, RecordedPressureBand, in_operating_band
from .pressure_recovery import CalibrationUnavailable, recalibrate
from .storage_recovery import StorageRecovery


PROJECT = Path(__file__).resolve().parents[1]
CHANNELS = (1, 2)


class PressureTimeout(core.ControlError):
    """Valid telemetry shows that pressure could not be qualified."""


class PressureUnrecovered(core.ControlError):
    """This pressure condition consumed its recovery attempt."""


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def pressure_targets(target):
    """Return MFC1 and MFC2 targets for a shared value or an ordered pair."""
    if isinstance(target, (list, tuple)):
        if len(target) != len(CHANNELS):
            raise ValueError("A pressure pair must contain MFC1 and MFC2 targets")
        values = target
    else:
        values = (target, target)
    return {
        ch: core.number(value, 0.0, name=f"CH{ch} pressure target (mbar)")
        for ch, value in zip(CHANNELS, values)
    }


def load_recipe(path):
    recipe = read_json(path)
    targets = recipe["pressure_targets_mbar"]
    if not isinstance(targets, list) or not targets:
        raise ValueError("A list of pressure targets is required")
    normalized = []
    for target in targets:
        by_channel = pressure_targets(target)
        normalized.append(list(by_channel.values()) if isinstance(target, list) else by_channel[1])
    recipe["pressure_targets_mbar"] = normalized
    for name in ("settle_seconds", "recover_seconds", "pressure_timeout_s"):
        recipe[name] = core.number(recipe[name], 0.1, name=name)
    recipe["reference_seconds"] = core.number(
        recipe.get("reference_seconds", run_continuous.DEFAULT_REFERENCE_SECONDS), 0.1,
        name="reference_seconds",
    )
    if recipe["pressure_timeout_s"] <= max(recipe["settle_seconds"], recipe["recover_seconds"]):
        raise ValueError("Pressure timeout must exceed the confirmation periods")
    scan = make_plan(
        cycles=recipe["cycles"], trials=recipe["trials"],
        start_ms=recipe["start_ms"], step_ms=recipe["step_ms"],
        reference_seconds=recipe["reference_seconds"],
    )
    return recipe, scan


def emit_json(event):
    print(json.dumps(event, ensure_ascii=True, allow_nan=False), flush=True)


class PressurePreparation:
    """Prepare and hold the measured Mothership pressure on both channels."""

    def __init__(self, recipe, target, engine, output, stop_file, cancel):
        self.recipe = recipe
        self.target = target
        self.targets = pressure_targets(target)
        self.engine = engine
        self.output = output
        self.stop_file = stop_file
        self.cancel = cancel
        self.configs = engine.configs[:2]
        self.report = {
            "status": "preparing",
            "target_mbar": {str(ch): self.targets[ch] for ch in CHANNELS},
            "pressure_database": str(engine.store.db_path.resolve()),
            "pressures_mbar_tolerance": OPERATING_ERROR_MBAR,
        }
        self.started_output = False
        self.band_confirmation = None

    def checkpoint(self, phase, **fields):
        self.report.update(phase=phase, **fields)
        core.atomic_json(self.output / "pressure_summary.json", self.report)
        emit_json(dict(type="pressure", phase=phase, **fields))

    def check(self, active=False):
        if self.cancel.is_set() or self.stop_file.exists():
            self.cancel.set()
            raise core.ControlError("Sequence stop requested")
        if self.engine.store.failed.is_set() or self.engine.closed.is_set():
            raise core.ControlError("Pressure recording or control stopped")
        state = self.engine.snapshot()
        for ch in CHANNELS:
            v = state.get(ch,{})
            if v.get("state") == "FAULT":
                raise core.ControlError(f"CH{ch}: {v.get('message')}")
            if active and (v.get("state") != "RUNNING" or v.get("pressure") is None
                           or v.get("flow_actual") is None):
                raise core.ControlError(f"CH{ch}: fresh pressure and flow in RUNNING state are required")
        return state

    def tracking(self, state, commands=None):
        for c in self.configs:
            v = state[c.index]
            ack, actual = v["flow_acknowledged"], v["flow_actual"]
            if ack is None or abs(actual-ack) > c.flow_tolerance:
                return False
            if commands is not None and abs(ack-commands[c.index]) > .25:
                return False
        return True

    def requests(self, action, fields=None):
        commands = fields or {}
        futures = [self.engine.request(action,ch,**commands.get(ch,{})) for ch in CHANNELS]
        for future in futures:
            future.result(timeout=10.)

    def apply(self, mode, flows):
        self.requests("apply", {
            ch: dict(mode=mode, target=self.targets[ch], manual=flows.get(ch, 0.))
            for ch in CHANNELS
        })

    def healthy_state(self, mode):
        state = self.check(active=True)
        if not self.tracking(state) or any(state[ch]["mode"] != mode for ch in CHANNELS):
            raise core.ControlError("Both MFCs must track their commands in the expected mode")
        return state

    def wait(self, name, seconds, condition, *, active=False, pressure_mode=None):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            state = self.check(active=active)
            if condition(state):
                return state
            time.sleep(.08)
        if pressure_mode is not None:
            self.healthy_state(pressure_mode)
            raise PressureTimeout(f"Timed out waiting for {name}")
        raise core.ControlError(f"Timed out waiting for {name}")

    def begin(self, *, reconnect=True):
        flows = {}
        for ch in CHANNELS:
            channel = self.engine.channels[ch]
            if channel.mapping is None:
                raise ValueError(f"CH{ch} has no registered pressure map")
            flows[ch] = channel.mapping.interpolate(self.targets[ch])[0]
        self.checkpoint("connecting", initial_sccm=flows)
        if reconnect:
            self.requests("connect")
        self.wait("both verified zero-flow standby states",30.,lambda s:all(
            s.get(ch,{}).get("state") == "IDLE" and s[ch]["stop_confirmed"] for ch in CHANNELS))
        self.apply("MANUAL",{})
        self.started_output = True
        self.requests("start")
        self.wait("both MFC outputs ready",15.,lambda s:all(s.get(ch,{}).get("state") == "RUNNING" for ch in CHANNELS))
        started = time.monotonic()
        self.apply("MANUAL",flows)
        tracking_since = None

        def at_initial_flow(state):
            nonlocal tracking_since
            now = time.monotonic()
            ready = self.tracking(state, flows) and all(
                state[ch]["pressure"] >= self.targets[ch] - 20. for ch in CHANNELS
            )
            tracking_since = (now if tracking_since is None else tracking_since) if ready else None
            return tracking_since is not None and now-tracking_since >= 1.

        self.wait("initial flow to reach the target region",43.,at_initial_flow,
                  active=True,pressure_mode="MANUAL")
        self.apply("AUTO",{})
        self.wait_band(self.recipe["settle_seconds"])
        self.checkpoint("pressure_stable", stabilized_seconds=time.monotonic()-started,
                        pressure_mbar={ch:self.engine.snapshot()[ch]["pressure"] for ch in CHANNELS})

    def wait_band(self, duration):
        uri = self.engine.store.db_path.resolve().as_uri()+"?mode=ro"
        stale = {c.index:c.stale_seconds for c in self.configs}
        band = RecordedPressureBand(self.targets, stale, time.monotonic())
        with closing(sqlite3.connect(uri,uri=True,timeout=.25)) as db:
            band.cursor = db.execute("SELECT COALESCE(MAX(id),0) FROM pressure").fetchone()[0]
            def confirmed(state):
                now = time.monotonic()
                if not self.tracking(state) or any(state[ch]["mode"] != "AUTO" for ch in CHANNELS):
                    band.reset(now)
                return band.read(db,now) >= duration
            self.wait(f"both CPT pressures in band for {duration:g} seconds",
                      self.recipe["pressure_timeout_s"],confirmed,active=True,pressure_mode="AUTO")
        self.band_confirmation = band,duration

    def stop(self):
        self.engine.request("stop_all").result(timeout=3.)
        deadline = time.monotonic()+12.
        while time.monotonic() < deadline:
            state = self.engine.snapshot()
            if all(state.get(ch,{}).get("stop_confirmed") for ch in CHANNELS):
                return True
            time.sleep(.05)
        return False

    def refresh_valve_pressure_band(self, db):
        band, _ = self.band_confirmation
        band.read(db, time.monotonic())

    def verify_before_valves(self, db=None):
        self.healthy_state("AUTO")
        samples = {ch: self.engine.channels[ch].latest.read() for ch in CHANNELS}
        now = time.monotonic()
        if any(
            samples[ch] is None
            or now - samples[ch].mono > self.configs[ch - 1].stale_seconds
            for ch in CHANNELS
        ):
            raise core.ControlError("Fresh CPT samples are required before the valve burst")
        if any(not in_operating_band(samples[ch].value, self.targets[ch]) for ch in CHANNELS):
            raise PressureTimeout("Pressure left the confirmed band before the valve burst")
        band, duration = self.band_confirmation
        if db is None:
            uri = self.engine.store.db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
                observed_duration = band.read(connection, now)
        else:
            observed_duration = band.read(db, now)
        if observed_duration < duration:
            raise PressureTimeout("Continuous pressure confirmation expired before the valve burst")
        return {ch: samples[ch].value for ch in CHANNELS}


class PressureRecovery:
    def __init__(self, pressure, output, *, retain_attempt_paths=False):
        self.pressure = pressure
        self.output = output
        self.retain_attempt_paths = retain_attempt_paths
        self.used = False

    def run(self, action, capture_folder=None, preparation=False):
        try:
            return action()
        except PressureTimeout as exc:
            self.preserve_attempt(capture_folder)
            if self.used:
                raise PressureUnrecovered(str(exc)) from exc
            self.used = True
            state = self.pressure.check(active=True)
            diagnostics = {str(ch): {key: state[ch][key] for key in (
                "pressure", "pressure_slope", "flow_acknowledged", "flow_actual", "trim", "auto_state"
            )} for ch in CHANNELS}
            self.pressure.checkpoint("recalibrating", recovery_reason=str(exc), recovery_snapshot=diagnostics)
        try:
            maps, audit = recalibrate(self.pressure)
            self.pressure.checkpoint("recalibrated", recovery_calibration=audit)
            if not self.pressure.stop():
                raise core.ControlError("MFC stop was not confirmed after recalibration")
            self.pressure.engine.request("sequence_pressure_maps", mappings=maps).result(timeout=10.)
            self.pressure.begin(reconnect=False)
        except (CalibrationUnavailable, PressureTimeout) as exc:
            raise PressureUnrecovered(str(exc)) from exc
        if preparation:
            return
        try:
            return action()
        except PressureTimeout as exc:
            self.preserve_attempt(capture_folder)
            raise PressureUnrecovered(str(exc)) from exc

    def preserve_attempt(self, folder):
        if callable(folder):
            folder = folder()
        if folder is None:
            return
        report = read_json(folder / "run_report.json")
        if self.retain_attempt_paths:
            if not confirmed_unfired(report):
                raise core.ControlError("Failed shot could not be verified as unfired and cleaned up")
            self.pressure.checkpoint("pressure_blocked_shot", blocked_attempt=str(folder))
            return
        last_trigger = report.get("dg_last_trigger") or {}
        if (report.get("status") != "failed" or report.get("errors") != []
                or report.get("valve_start") is not None
                or report.get("finite_burst_may_continue_after_failure") is not False
                or last_trigger.get("stage") != "camera_start"
                or report.get("dg_disarmed_before_any_valve_trigger") is not True):
            raise core.ControlError("Failed shot could not be verified as unfired and cleaned up")
        parent = self.output if folder.is_relative_to(self.output) else folder.parent
        attempts = parent / "blocked_attempts"
        attempts.mkdir(exist_ok=True)
        suffix = "after_recalibration" if self.used else "before_recalibration"
        destination = attempts / f"{folder.name}_{suffix}"
        if destination.exists():
            destination = destination.with_name(f"{destination.name}_{uuid4().hex[:12]}")
        folder.rename(destination)
        self.pressure.checkpoint("pressure_blocked_shot", blocked_attempt=str(destination))


def run_condition(output, archive, stop_file, recipe, target, plan, config, configs, data_dir,
                  *, capture_pool=None, resume=False, auto_recover=False, recovery_override=None, spool_dir=None, prefetch_pressure=False):
    output.mkdir(exist_ok=resume)
    engine = core.Engine(configs, data_dir, demo=False)
    pressure = PressurePreparation(recipe, target, engine, output, stop_file, threading.Event())
    recovery = PressureRecovery(pressure, output, retain_attempt_paths=auto_recover)
    ready_for_first_delay = True

    def capture_delay(folder, trials, offset, *, allocate_folder=None):
        nonlocal ready_for_first_delay
        pressure.check(active=True)
        if ready_for_first_delay:
            ready_for_first_delay = False
        else:
            recovery.run(lambda: pressure.wait_band(recipe["recover_seconds"]))
        camera_config = run_continuous.config_for_ids(config, offset)
        dg_settings = camera_config["dg"]
        reference_seconds = plan.get("reference_seconds_per_cycle", run_continuous.DEFAULT_REFERENCE_SECONDS)
        reference_option = ({"reference_seconds": reference_seconds}
                            if reference_seconds != run_continuous.DEFAULT_REFERENCE_SECONDS else {})

        def capture():
            nonlocal folder
            if allocate_folder is not None:
                folder = allocate_folder()
            else:
                needed = packed_bytes_per_cycle(plan) + LOCAL_RESERVE
                if shutil.disk_usage(folder.parent).free < needed:
                    raise RuntimeError(f"Capture needs {needed / 1e9:.1f} GB free before the next delay")
            dg = SeparatedDG(dg_settings["host"], dg_settings["port"], trial_count=trials)
            capture_options = dict(
                trial_count=trials, probe_delay_ms=offset,
                check_pressure=lambda: pressure.check(active=True), **reference_option,
            )
            if spool_dir is not None:
                capture_options["spool_dir"] = spool_dir
            if not prefetch_pressure:
                return run_continuous.execute(
                    folder, camera_config, dg, before_valves=pressure.verify_before_valves, **capture_options,
                )
            uri = pressure.engine.store.db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
                return run_continuous.execute(
                    folder, camera_config, dg,
                    prepare_valves=lambda: pressure.refresh_valve_pressure_band(db),
                    before_valves=lambda: pressure.verify_before_valves(db),
                    **capture_options,
                )

        return recovery.run(capture, capture_folder=lambda: folder)

    pressure_stopped = False
    stop_error = None
    scan_complete = False
    skipped = None
    try:
        pressure.check()
        recovery.run(pressure.begin, preparation=True)
        scan_options = {}
        if capture_pool is not None:
            targets = pressure_targets(target)
            scan_options["select_folder"] = lambda offset: capture_pool.folder(targets, offset)
        scan = output / "scan"
        if resume and scan.exists():
            scan_options["resume"] = True
        if auto_recover:
            scan_options["recover_unfired"] = True
        if recovery_override is not None:
            scan_options["recovery_override"] = recovery_override
        execute_scan(scan, plan, capture_fn=capture_delay, archive_root=archive, **scan_options)
        scan_complete = True
    except PressureUnrecovered as exc:
        skipped = str(exc)
        scan_state_file = output / "scan" / "scan_state.json"
        captured = set()
        if scan_state_file.is_file():
            captured = {row["cycle"] for row in read_json(scan_state_file)["cycles"]
                        if row.get("capture_status") == "complete"}
        remaining = [offset for i, offset in enumerate(plan["probe_delay_offsets_ms"], 1)
                     if i not in captured]
        pressure.report.update(skip_reason=skipped, skipped_offsets_ms=remaining)
    except BaseException as exc:
        pressure.report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            if pressure.started_output:
                pressure_stopped = pressure.stop()
        except Exception as exc:
            stop_error = f"{type(exc).__name__}: {exc}"
        finally:
            engine.shutdown(timeout=25.0)
        shutdown_verified = pressure_stopped and engine.closed.is_set() and not engine.close_error
        status = ("skipped_pressure" if skipped is not None else "complete") if shutdown_verified else "failed"
        if not scan_complete and skipped is None:
            status = "failed"
        pressure.checkpoint(
            "finished", status=status,
            stop_confirmed_both=pressure_stopped, stop_error=stop_error,
            engine_closed=engine.closed.is_set(), shutdown_error=engine.close_error,
        )

    if not shutdown_verified:
        raise core.ControlError("MFC stop or controller shutdown was not confirmed")
    return {"target_mbar": target, "status": status, "skip_reason": skipped}


def next_condition_cycle(output, archive, plan, *, auto_recover, recovery_override=None):
    receipt = read_json(output / "pressure_summary.json")
    if not (
        receipt.get("phase") == "finished"
        and receipt.get("stop_confirmed_both") is True
        and receipt.get("engine_closed") is True
        and not receipt.get("stop_error")
        and not receipt.get("shutdown_error")
    ):
        raise core.ControlError(f"MFC stop and controller shutdown were not verified: {output}")
    return next_routed_cycle(
        output / "scan", plan, archive, allow_unfired=auto_recover,
        recovery_override=recovery_override,
    )


def run_supervised_condition(output, archive, stop_file, recipe, target, plan, config,
                             configs, data_dir, *, capture_pool, auto_recover, recovery_override=None, spool_dir=None, prefetch_pressure=False):
    """Restart only after receipt checks, preserving the failed capture in place."""
    journal = output / "automatic_restarts.json"
    while True:
        if stop_file.exists():
            raise InterruptedError("Sequence stop requested")
        resume = output.exists()
        if resume and next_condition_cycle(output, archive, plan, auto_recover=auto_recover, recovery_override=recovery_override) is None:
            return {"target_mbar": target, "status": "complete", "skip_reason": None}
        reason = None
        failure = None
        try:
            result = run_condition(
                output, archive, stop_file, recipe, target, plan, config, configs, data_dir,
                resume=resume, auto_recover=auto_recover, capture_pool=capture_pool,
                **({"recovery_override": recovery_override} if recovery_override is not None else {}),
                **({"spool_dir": spool_dir} if spool_dir is not None else {}),
                **({"prefetch_pressure": True} if prefetch_pressure else {}),
            )
        except (CameraError, core.ControlError, OSError, RuntimeError) as exc:
            if not auto_recover or isinstance(exc, InterruptedError) or stop_file.exists():
                raise
            failure = exc
            reason = f"{type(exc).__name__}: {exc}"
        else:
            if result["status"] == "complete":
                if next_condition_cycle(output, archive, plan, auto_recover=auto_recover, recovery_override=recovery_override) is not None:
                    raise core.ControlError("The completed condition is missing capture receipts")
                return result
            if not auto_recover:
                return result
            reason = result["skip_reason"]

        # The condition runner shuts down both MFCs before the scan can be opened again.
        pending = next_condition_cycle(output, archive, plan, auto_recover=auto_recover, recovery_override=recovery_override)
        if pending is None:
            return {"target_mbar": target, "status": "complete", "skip_reason": None}
        prior = read_json(journal) if journal.exists() else []
        if any(event["cycle"] == pending for event in prior):
            raise core.ControlError(f"Automatic recovery already used for cycle {pending}: {reason}") from failure
        event = {"cycle": pending, "reason": reason}
        core.atomic_json(journal, [*prior, event])
        emit_json({"type": "automatic_restart", "target_mbar": target, **event})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path, default=PROJECT / "sequences" / "pc06_500mbar.json")
    local_camera_settings = PROJECT / "runtime" / "camera_settings.json"
    local_pressure_data = PROJECT / "runtime" / "laboratory"
    parser.add_argument(
        "--settings-path", type=Path,
        default=local_camera_settings if local_camera_settings.is_file() else settings_path(),
    )
    parser.add_argument(
        "--data-dir", type=Path,
        default=local_pressure_data if local_pressure_data.is_dir() else core.user_data_dir() / "laboratory",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--archive-root", type=Path, default=Path(DEFAULT_ARCHIVE_ROOT),
                        help="Record a destination for a later, explicitly requested analysis")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--resume", action="store_true",
                        help="Resume the same output after verifying cycle and controller shutdown receipts")
    parser.add_argument("--auto-recover", action="store_true",
                        help="Allow one automatic restart per conclusively unfired or unstarted cycle")
    parser.add_argument("--spool-dir", type=Path,
                        help="Fast second volume for one camera's temporary packed stream")
    parser.add_argument("--prefetch-pressure", action="store_true",
                        help="Read committed pressure samples during the reference window")
    parser.add_argument("--storage-recovery", "--handoff-recovery", type=Path,
                        help="One-use verified unfired recovery receipt after changing storage")
    args = parser.parse_args(argv)
    if args.storage_recovery and not (args.output and args.resume and args.auto_recover and args.spool_dir):
        parser.error("--storage-recovery requires --output, --resume, --auto-recover and --spool-dir")

    recipe, plan = load_recipe(args.recipe)
    plan["automatic_capture_retry"] = args.auto_recover
    targets = recipe["pressure_targets_mbar"]
    capture_pool = CaptureDrivePool(DEFAULT_CAPTURE_DRIVES, plan)
    spool_dir = args.spool_dir.resolve(strict=True) if args.spool_dir else None
    if spool_dir is not None and (
            not spool_dir.is_dir() or spool_dir.anchor == capture_pool.drives[0].anchor
            or shutil.disk_usage(spool_dir).free < capture_pool.required_free_bytes):
        raise ValueError("Fast spool needs a separate volume with sufficient free space")
    storage_recovery = StorageRecovery.load(args.storage_recovery, args.output, spool_dir) if args.storage_recovery else None
    emit_json(dict(
        type="plan", execute=args.execute, pressure_targets_mbar=targets, scan=plan,
        valve_outputs=["AB", "CD"],
        capacity=dict(
            capture_drives=[str(drive) for drive in capture_pool.drives],
            estimated_packed_bytes_per_cycle=packed_bytes_per_cycle(plan),
            estimated_total_packed_bytes=len(targets) * plan["cycles"] * packed_bytes_per_cycle(plan),
            reserve_bytes_per_drive=DRIVE_RESERVE_BYTES,
            required_free_bytes_before_cycle=capture_pool.required_free_bytes,
        ),
        nominal_capture_s=plan["reference_seconds_per_cycle"] + plan["trials_per_cycle"] * plan["period_s"] + 1,
        pressure_recalibrations_per_condition=1,
    ))
    if not args.execute:
        return 0
    if args.output is None:
        parser.error("--output is required for hardware capture")

    output = args.output.resolve()
    if output.exists() and not args.resume:
        raise FileExistsError(output)
    if args.resume and not output.is_dir():
        raise FileNotFoundError(output)
    archive_root = args.archive_root.resolve() / output.name
    config = merge_defaults(read_json(args.settings_path))
    if config["backend"] != "hardware":
        raise ValueError("The camera settings must select the installed hardware")
    if config["dg"]["wiring_profile"] != "dual_valve":
        raise ValueError("The Temporal sequence requires dual_valve wiring: AB and CD valves, EF and GH cameras")
    first_capture = run_continuous.config_for_ids(config, plan["probe_delay_offsets_ms"][0])
    validate_timing(first_capture["dg"])
    SeparatedDG(config["dg"]["host"], config["dg"]["port"], trial_count=plan["trials_per_cycle"])
    configs = core.load_configs(args.data_dir / "settings.json")
    if [cfg.index for cfg in configs if cfg.enabled] != list(CHANNELS):
        raise ValueError("The recipe requires enabled MFC/CPT channels 1 and 2")

    try:
        camera_ids = {camera["id"] for camera in enumerate_cameras(probe_features=False)}
    except Exception as exc:
        raise CameraError(f"Cannot discover Temporal cameras through Vimba X GigE: {exc}") from exc
    missing_ids = set(run_continuous.IDS.values()) - camera_ids
    if missing_ids:
        raise CameraError("Required Temporal cameras are unavailable: " + ", ".join(sorted(missing_ids)))

    supervised = args.resume or args.auto_recover
    lock = core.InstanceLock(core.user_data_dir() / "laboratory.lock")
    try:
        launch = {
            "archive_root": str(archive_root),
            "camera_settings_sha256": sha256(args.settings_path.read_bytes()).hexdigest(),
            "laboratory_settings_sha256": sha256((args.data_dir / "settings.json").read_bytes()).hexdigest(),
            "auto_recover": args.auto_recover,
        } if supervised else None
        if args.resume:
            if read_json(output / "recipe.json") != recipe or read_json(output / "sequence_launch.json") != launch:
                raise ValueError("Resume recipe, settings, or archive destination differs from the original run")
        else:
            capture_pool.available()
            output.mkdir()
            core.atomic_json(output / "recipe.json", recipe)
            if supervised:
                core.atomic_json(output / "sequence_launch.json", launch)
        stop_file = output / "STOP_REQUESTED"
        results = []
        for index, target in enumerate(targets, 1):
            values = target if isinstance(target, list) else [target]
            label = "_".join(pressure_label(value) for value in values)
            folder = f"pressure_{index:02d}_{label}"
            runner = run_supervised_condition if supervised else run_condition
            options = {"auto_recover": args.auto_recover} if supervised else {}
            if spool_dir is not None:
                options["spool_dir"] = spool_dir
            if args.prefetch_pressure:
                options["prefetch_pressure"] = True
            if storage_recovery is not None and storage_recovery.applies_to(output / folder):
                options["recovery_override"] = storage_recovery.match
            result = runner(
                output / folder, archive_root / folder, stop_file,
                recipe, target, plan, config, configs, args.data_dir, capture_pool=capture_pool, **options,
            )
            results.append(result)
            core.atomic_json(output / "pressure_conditions.json", results)
    finally:
        lock.close()
    completed = sum(result["status"] == "complete" for result in results)
    status = "complete" if completed == len(targets) else (
        "complete_with_skips" if completed else "no_pressure_conditions_completed"
    )
    emit_json(dict(type="result", status=status, output=str(output), analysis="deferred",
                   completed_pressure_conditions=completed, skipped_pressure_conditions=len(targets)-completed))
    return 0 if completed and (not supervised or completed == len(targets)) else 2


if __name__ == "__main__":
    raise SystemExit(main())
