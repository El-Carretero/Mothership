"""Read-only progress and completion check for the PC06 102-cycle run."""

import argparse
import json
from pathlib import Path

PRESSURE_PAIRS = ((200, 200), (200, 300), (200, 400), (200, 500), (300, 300), (300, 400))
DELAYS = tuple(range(17))
FRAMES = {"mach_zehnder": 4381, "nomarski": 4381}
PACKED_BYTES = 5_945_893_200


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else None


def verified_capture(folder, offset):
    report = read_json(folder / "run_report.json")
    if report is None:
        return False
    storage = report.get("raw_storage", {})
    trigger = report.get("valve_start", {})
    completion = report.get("valve_completion", {})
    plan = report.get("plan", {})
    camera = report.get("camera_health", {})
    if not (
        report.get("status") == "complete"
        and report.get("saved") == FRAMES
        and camera.get("received") == FRAMES
        and not report.get("errors")
        and not camera.get("errors")
        and plan.get("probe_delay_ms") == offset
        and plan.get("reference_frames") == 1800
        and trigger.get("status") == "sent"
        and trigger.get("trigger_count") == 1
        and trigger.get("configured_valve_pulses") == 20
        and abs(trigger.get("period_s", 0) - 2.1) < 1e-12
        and completion.get("idle")
        and completion.get("insr", 0) & 8
        and storage.get("finalized")
        and storage.get("format") == "Mono12Packed"
        and storage.get("file") == "continuous/frames.packed"
        and storage.get("size_bytes") == PACKED_BYTES
    ):
        return False
    packed = folder / "continuous" / "frames.packed"
    ledger = folder / "continuous" / "frames.jsonl"
    return packed.is_file() and packed.stat().st_size == PACKED_BYTES and ledger.is_file()


def inspect_run(output, verify=False):
    recipe = read_json(output / "recipe.json")
    if recipe and (
        tuple(map(tuple, recipe["pressure_targets_mbar"])) != PRESSURE_PAIRS
        or recipe["cycles"] != len(DELAYS)
        or recipe["trials"] != 20
        or recipe["reference_seconds"] != 30
        or recipe["start_ms"] != 0
        or recipe["step_ms"] != 1
    ):
        raise ValueError("The run recipe does not match the authorized PC06 scan")
    completed = 0
    conditions = []
    errors = []
    for index, pair in enumerate(PRESSURE_PAIRS, 1):
        directory = output / f"pressure_{index:02d}_{pair[0]}mbar_{pair[1]}mbar"
        scan = read_json(directory / "scan" / "scan_state.json") or {}
        pressure = read_json(directory / "pressure_summary.json") or {}
        done = set()
        for row in scan.get("cycles", ()):
            if row.get("capture_status") != "complete":
                continue
            offset = row["probe_delay_ms"]
            if offset not in DELAYS or offset != row["cycle"] - 1 or offset in done:
                errors.append(f"{pair}: invalid completed index for delay {offset}")
                continue
            if verify and not verified_capture(Path(row["path"]), offset):
                errors.append(f"{pair}, {offset:g} ms: incomplete saved capture")
                continue
            done.add(offset)
        completed += len(done)
        stopped = pressure.get("stop_confirmed_both") is True and pressure.get("engine_closed") is True
        if verify and (done != set(DELAYS) or not stopped):
            errors.append(f"{pair}: {len(done)}/{len(DELAYS)} complete, MFC stop {stopped}")
        conditions.append({
            "pressure_mbar": pair,
            "completed": len(done),
            "active_cycle": scan.get("active_cycle") if scan.get("status") == "capturing" else None,
            "scan_status": scan.get("status"),
            "pressure_phase": pressure.get("phase"),
            "mfc_stopped": stopped,
        })
    return {"completed": completed, "planned": 102, "conditions": conditions, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true", help="Check every completion receipt and packed file")
    args = parser.parse_args()
    progress = inspect_run(args.output, args.verify)
    print(json.dumps(progress, ensure_ascii=True))
    return int(args.verify and (progress["completed"] != 102 or bool(progress["errors"])))


if __name__ == "__main__":
    raise SystemExit(main())
