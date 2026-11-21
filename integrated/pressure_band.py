"""Confirm uninterrupted pressure agreement from recorded CPT samples."""

from collections.abc import Mapping


OPERATING_ERROR_MBAR = 1.3


def in_operating_band(value, target, tolerance=OPERATING_ERROR_MBAR):
    return abs(value-target) <= tolerance + 1e-8


class RecordedPressureBand:
    def __init__(self, target, stale, started, tolerance=OPERATING_ERROR_MBAR):
        self.targets = dict(target) if isinstance(target, Mapping) else dict.fromkeys(stale, target)
        self.stale = stale
        self.tolerance = tolerance
        self.cursor = 0
        self.reset(started)

    def reset(self, started):
        self.started = started
        self.first = dict.fromkeys(self.stale)
        self.last = dict.fromkeys(self.stale)

    def read(self, db, now):
        for seq, ch, stamp, value in db.execute(
                "SELECT id,channel,mono,value FROM pressure WHERE id>? ORDER BY id", (self.cursor,)):
            self.cursor = seq
            if ch not in self.last or stamp < self.started:
                continue
            last = self.last[ch]
            if not in_operating_band(value, self.targets[ch], self.tolerance):
                self.first[ch] = None
            elif self.first[ch] is None or (last is not None and stamp-last > self.stale[ch]):
                self.first[ch] = stamp
            self.last[ch] = stamp
        if any(self.first[ch] is None or now-self.last[ch] > self.stale[ch] for ch in self.stale):
            return 0.
        return max(0., min(self.last.values())-max(self.first.values()))
