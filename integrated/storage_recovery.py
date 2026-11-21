"""Authorize a single storage recovery tied to two terminal unfired receipts."""

from hashlib import sha256
import json
from pathlib import Path

from temporal_v162.run_scan import confirmed_unfired


class StorageRecovery:
    def __init__(self, receipt):
        self.receipt = receipt

    @classmethod
    def load(cls, path, output, spool_dir):
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if Path(record["output"]).resolve() != output.resolve():
            raise ValueError("Storage recovery receipt belongs to a different experiment")
        if Path(record["scratch_spool"]).resolve() != spool_dir.resolve():
            raise ValueError("Selected scratch spool differs from the storage recovery receipt")
        if Path(record["condition"]).name != record["condition"]:
            raise ValueError("Invalid pressure condition in storage recovery receipt")
        allowed_errors = {
            "Reference not written to packed storage before valve trigger",
            "Final valve guard missed nominal target by >1 s; no valve burst",
        }
        if record.get("failure", "Reference not written to packed storage before valve trigger") not in allowed_errors:
            raise ValueError("Unexpected eligible recovery failure")
        return cls(record)

    def applies_to(self, condition):
        return condition.resolve() == Path(self.receipt["output"]).resolve() / self.receipt["condition"]

    def match(self, entry):
        record = self.receipt
        prior = entry.get("prior_attempts", [])
        if (
            entry.get("cycle") != record["cycle"] or entry.get("probe_delay_ms") != record["probe_delay_ms"]
            or entry.get("capture_status") != "started" or entry.get("recovery_override")
            or len(prior) != 1 or prior[0].get("capture_status") != "unfired"
        ):
            return None
        paths = [prior[0]["path"], entry["path"]]
        if paths != [attempt["path"] for attempt in record["failed_attempts"]]:
            return None
        for attempt in record["failed_attempts"]:
            report_path = Path(attempt["path"]) / "run_report.json"
            data = report_path.read_bytes()
            if sha256(data).hexdigest() != attempt["report_sha256"]:
                return None
            report = json.loads(data.decode("utf-8-sig"))
            if (
                not confirmed_unfired(report)
                or report.get("error") != record.get(
                    "failure", "Reference not written to packed storage before valve trigger"
                )
                or report.get("plan", {}).get("probe_delay_ms") != record["probe_delay_ms"]
            ):
                return None
        return record
