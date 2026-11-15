from __future__ import annotations
import copy
import os
from pathlib import Path

ROLES = ("nomarski", "mach_zehnder")
ROLE_LABELS = {"nomarski": "Manta1 · Nomarski", "mach_zehnder": "Manta2 · Mach–Zehnder"}

def default_output_root() -> str:
    # User explicitly requested this directory, not Windows' localized display alias.
    return str(Path.home() / "사진")

def settings_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "xLaPPLAs" / "MantaDualAcquisition" / "settings.json"

def default_config() -> dict:
    base_analysis = dict(wavelength_nm=632.8, path_length_mm=1.0,
                         carrier_x=None, carrier_y=None, filter_radius=0.05,
                         phase_sign=1, phase_branch=0, pixel_size_um=0.0,
                         nomarski_mode="ideal_reference_arm", shear_px=0)
    return {
        "backend": "hardware", "output_root": default_output_root(),
        "dg": {"host": "", "port": 5024, "wiring_profile": "legacy",
               "valve2_delay_ms": 50.0, "valve2_width_ms": 100.0,
               "valve2_amplitude_v": 5.0, "valve2_offset_v": 0.0,
               "camera_delay_ms": 0.0, "valve_delay_ms": 50.0,
               "valve_width_ms": 100.0, "camera_width_us": 20.0,
               "camera_amplitude_v": 5.0, "valve_amplitude_v": 5.0,
               "camera_offset_v": 0.0, "valve_offset_v": 0.0},
        "acquisition": {"mode": "continuous", "fps": 60.0, "duration_s": 1.0,
                        "single_measure_delay_ms": 20.0, "auto_analyze": True,
                        "file_format": "TIFF"},
        "cameras": [{"role": role, "id": "", "exposure_us": 35.0,
                     "gain_db": 0.0, "pixel_format": "Mono12Packed", "auto_pack_12bit": True} for role in ROLES],
        "analysis": {role: copy.deepcopy(base_analysis) for role in ROLES},
    }

def merge_defaults(value: dict) -> dict:
    def merge(a, b):
        for k, v in b.items():
            if isinstance(v, dict) and isinstance(a.get(k), dict):
                merge(a[k], v)
            else:
                a[k] = copy.deepcopy(v)
        return a
    return merge(default_config(), value)
