"""Offline, fixed-vacuum-reference fringe analysis for version 1.0.4.

The Fourier carrier and filter are chosen from the reference, never from each
shot. No spatial phase mean, fitted plane, positive-value clipping, or automatic
sign flip is applied. This is not a dust/scattered-light restoration algorithm.

Sources
-------
M. Takeda, H. Ina and S. Kobayashi, JOSA 72, 156 (1982),
https://doi.org/10.1364/JOSA.72.000156 (Fourier sideband method).
E. R. Peck and D. J. Fisher, JOSA 54, 1362 (1964),
https://doi.org/10.1364/JOSA.54.001362 (neutral Ar dispersion at 15 C, 760 Torr).

Density uses a dilute-gas linear refractivity/number-density approximation,
with N_ref = p/(k_B T). It is the average along the specified optical path,
not a tomographic reconstruction. Absolute fringe order is NOT measured by a
single reference/shot pair. An explicit integer phase_branch chooses it.

For Nomarski, ideal_reference_arm assumes one sheared arm remains in vacuum.
If both arms sample gas, use finite_shear with a measured vertical shear and
a physically known zero-phase boundary, or differential_only. The ideal model
must not be silently interpreted as a calibrated general Nomarski inversion.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import breadth_first_order, minimum_spanning_tree
from scipy.sparse.linalg import spsolve_triangular

try:
    from skimage.restoration import unwrap_phase as _skimage_unwrap
except ImportError:
    _skimage_unwrap = None


SOURCES = [
    "https://doi.org/10.1364/JOSA.72.000156",
    "https://doi.org/10.1364/JOSA.54.001362",
]


def argon_refractivity_per_atom(wavelength_nm: float = 632.8) -> float:
    """Return dilute neutral-argon (n-1)/N in m^3/atom.

    The published formula is valid over approximately 468--2059 nm. The
    ideal-gas conversion at its reference state is an explicit approximation.
    """
    wavelength_nm = float(wavelength_nm)
    if not math.isfinite(wavelength_nm) or not 468 <= wavelength_nm <= 2059:
        raise ValueError("Argon dispersion wavelength must be 468--2059 nm.")
    wavelength_um = wavelength_nm / 1000.0
    refractivity = 1e-7 * (643.2135 + 286060.21 / (144.0 - wavelength_um ** -2))
    reference_number_density = 101325.0 / (1.380649e-23 * 288.15)
    return refractivity / reference_number_density


def argon_density_factor(wavelength_nm: float = 632.8, path_length_mm: float = 1.0) -> float:
    """Return path-averaged neutral Ar number density, cm^-3 per radian."""
    path_length_mm = float(path_length_mm)
    if not math.isfinite(path_length_mm) or path_length_mm <= 0:
        raise ValueError("Gas optical path length must be positive (mm).")
    coefficient = argon_refractivity_per_atom(wavelength_nm)
    return float(wavelength_nm) * 1e-9 / (2 * np.pi * path_length_mm * 1e-3 * coefficient) / 1e6


def _frequencies(shape: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    fy = np.fft.fftshift(np.fft.fftfreq(shape[0]))
    fx = np.fft.fftshift(np.fft.fftfreq(shape[1]))
    return np.meshgrid(fx, fy)


def _carrier(reference: np.ndarray, settings: dict) -> tuple[float, float, float]:
    """Return fx, fy in cycles/pixel and reference peak/background amplitude."""
    fx, fy = _frequencies(reference.shape)
    hann = np.outer(np.hanning(reference.shape[0]), np.hanning(reference.shape[1]))
    spectrum = np.abs(np.fft.fftshift(np.fft.fft2((reference - np.mean(reference)) * hann)))
    exclusion = max(3.0 / min(reference.shape), float(settings.get("dc_exclusion_radius", 0.025)))
    eligible = (np.hypot(fx, fy) > exclusion) & (np.hypot(fx, fy) < 0.46)
    canonical = (fx > 0) | ((fx == 0) & (fy > 0))
    candidates = eligible & canonical
    x = settings.get("carrier_x")
    y = settings.get("carrier_y")
    if x is None and y is None:
        iy, ix = np.unravel_index(np.argmax(np.where(candidates, spectrum, -1)), reference.shape)
        x, y = float(fx[iy, ix]), float(fy[iy, ix])
    elif x is None or y is None:
        raise ValueError("Specify both carrier_x and carrier_y, or leave both automatic.")
    else:
        x, y = float(x), float(y)
        if not np.isfinite([x, y]).all() or not 0 < np.hypot(x, y) < 0.5:
            raise ValueError("Carrier must be a nonzero spatial frequency below Nyquist.")
    carrier_distance = np.hypot(fx - x, fy - y)
    peak_region = carrier_distance <= max(2.0 / min(reference.shape), 0.008)
    background = spectrum[eligible & (carrier_distance > 0.04) & (np.hypot(fx + x, fy + y) > 0.04)]
    noise = float(np.median(background)) if background.size else 0.0
    peak = float(np.max(spectrum[peak_region])) if np.any(peak_region) else 0.0
    snr = peak / max(noise, np.finfo(float).eps * max(float(np.max(spectrum)), 1.0))
    if snr < float(settings.get("minimum_carrier_snr", 12.0)) or peak <= 1e-10:
        raise ValueError("No reliable reference fringe carrier was found. Check reference/FFT carrier settings.")
    return x, y, snr


def _filter(shape: tuple[int, int], x: float, y: float, requested_radius: float) -> tuple[np.ndarray, float]:
    if not math.isfinite(requested_radius) or requested_radius <= 0:
        raise ValueError("Fourier filter radius must be positive (cycles/pixel).")
    # Prevent overlap with the DC term, opposite order, or Nyquist boundary.
    radius = min(requested_radius, 0.70 * math.hypot(x, y), 0.48 - abs(x), 0.48 - abs(y))
    if radius < 2.0 / min(shape):
        raise ValueError("Carrier is too close to DC/Nyquist for an isolated sideband.")
    fx, fy = _frequencies(shape)
    distance = np.hypot(fx - x, fy - y)
    # A flat passband with a cosine edge; the cutoff is recorded, not hidden.
    taper = np.clip((distance / radius - 0.7) / 0.3, 0.0, 1.0)
    mask = 0.5 * (1.0 + np.cos(np.pi * taper))
    mask[distance >= radius] = 0.0
    return mask, radius


def _unwrap_component_scipy(wrapped: np.ndarray, component: np.ndarray) -> np.ndarray:
    """Unwrap along a reliability-guided minimum spanning tree using SciPy.

    This dependency fallback respects disconnected masks and the measured
    complex phase exactly. It is not independent row/column unwrapping or
    smoothing. Edges with low wrapped second-difference cost are used first.
    Like every spatial unwrap it assumes neighboring true increments < pi.
    """
    count = int(component.sum())
    index = np.full(component.shape, -1, np.int32)
    index[component] = np.arange(count, dtype=np.int32)
    wrap = lambda value: (value + np.pi) % (2 * np.pi) - np.pi
    reliability_cost = np.full(wrapped.shape, 1e-6)
    for axis in (0, 1):
        left = np.roll(wrapped, 1, axis=axis)
        right = np.roll(wrapped, -1, axis=axis)
        available = component & np.roll(component, 1, axis=axis) & np.roll(component, -1, axis=axis)
        if axis == 0:
            available[0] = available[-1] = False
        else:
            available[:, 0] = available[:, -1] = False
        curvature = wrap(wrapped - left) - wrap(right - wrapped)
        reliability_cost += np.where(available, curvature ** 2, np.pi ** 2)
    horizontal = component[:, :-1] & component[:, 1:]
    vertical = component[:-1] & component[1:]
    start = np.concatenate((index[:, :-1][horizontal], index[:-1][vertical]))
    end = np.concatenate((index[:, 1:][horizontal], index[1:][vertical]))
    costs = reliability_cost[component]
    graph = csr_matrix((costs[start] + costs[end], (start, end)), shape=(count, count))
    tree = minimum_spanning_tree(graph)
    order, predecessors = breadth_first_order(tree, 0, directed=False, return_predecessors=True)
    if len(order) != count:
        raise ValueError("Internal unwrap graph is disconnected.")
    position = np.empty(count, np.int32)
    position[order] = np.arange(count)
    parent_position = position[predecessors[order[1:]]]
    raw = wrapped[component]
    rhs = np.empty(count)
    rhs[0] = raw[order[0]]
    rhs[1:] = wrap(raw[order[1:]] - raw[predecessors[order[1:]]])
    rows = np.concatenate((np.arange(count), np.arange(1, count)))
    columns = np.concatenate((np.arange(count), parent_position))
    values = np.concatenate((np.ones(count), -np.ones(count - 1)))
    lower = csr_matrix((values, (rows, columns)), shape=(count, count))
    unwrapped = spsolve_triangular(lower, rhs, lower=True, unit_diagonal=True)
    output = np.full(wrapped.shape, np.nan)
    output[component] = unwrapped[position]
    return output


def _unwrap(wrapped: np.ndarray, valid: np.ndarray, branch: int) -> tuple[np.ndarray, dict]:
    phase = np.full(wrapped.shape, np.nan, dtype=np.float64)
    labels, count = ndimage.label(valid)
    anchors = []
    methods = set()
    # Independent masked islands have independent integer ambiguities. Preserve
    # them in metadata; never bridge them with artificial interpolated phase.
    for label, region in enumerate(ndimage.find_objects(labels), start=1):
        if region is None:
            continue
        component = labels[region] == label
        if int(component.sum()) < 9:
            valid[region][component] = False
            continue
        local_wrapped = wrapped[region]
        use_skimage = _skimage_unwrap is not None and min(component.shape) > 1
        component_phase = (np.asarray(_skimage_unwrap(np.ma.array(local_wrapped, mask=~component)))
                           if use_skimage
                           else _unwrap_component_scipy(local_wrapped, component))
        methods.add("skimage_reliability" if use_skimage else "scipy_reliability_mst")
        iy, ix = np.argwhere(component)[0]
        # Only an INTEGER 2pi branch is chosen; no continuous offset is removed.
        offset_cycles = int(np.rint((component_phase[iy, ix] - local_wrapped[iy, ix]) / (2 * np.pi)))
        phase[region][component] = component_phase[component] + (branch - offset_cycles) * 2 * np.pi
        anchors.append({"pixel_yx": [int(iy + region[0].start), int(ix + region[1].start)], "branch_cycles": branch})
    method = (next(iter(methods)) if len(methods) == 1 else
              "mixed_skimage_and_scipy_reliability" if methods else "none")
    return phase, {"connected_components": len(anchors), "branch_anchors": anchors,
                   "unwrap_method": method}


def reconstruct_vertical_shear(
    differential_phase: np.ndarray,
    shear_px: float,
    valid_mask: np.ndarray | None = None,
    boundary: str = "top",
    boundary_row: int | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Invert d(y,x)=phi(y,x)-phi(y-s,x) using known zero phase above.

    boundary='bottom' defines d(y,x)=phi(y,x)-phi(y+s,x), zero below.
    A fractional shear uses linear interpolation and a causal recurrence, with
    its inherent noise amplification. No regularization is silently applied.
    boundary_row marks the first/last reconstructed row; outside is ASSUMED
    vacuum. Invalid pixels propagate along a shear path, never interpolated.
    """
    data = np.asarray(differential_phase, dtype=np.float64)
    if data.ndim != 2:
        raise ValueError("Nomarski differential phase must be 2D.")
    shear_px = float(shear_px)
    if not math.isfinite(shear_px) or shear_px <= 0 or shear_px >= data.shape[0]:
        raise ValueError("Vertical shear must be positive and smaller than the image height.")
    if boundary not in ("top", "bottom"):
        raise ValueError("Shear zero boundary must be 'top' or 'bottom'.")
    good = np.isfinite(data) if valid_mask is None else np.asarray(valid_mask, bool) & np.isfinite(data)
    if good.shape != data.shape:
        raise ValueError("Mask and phase shapes differ.")
    row = (0 if boundary == "top" else data.shape[0] - 1) if boundary_row is None else int(boundary_row)
    if not 0 <= row < data.shape[0]:
        raise ValueError("Shear boundary row lies outside the image.")
    if boundary == "bottom":
        data, good = data[::-1], good[::-1]
        row = data.shape[0] - 1 - row
    phase = np.full(data.shape, np.nan, dtype=np.float64)
    valid = np.zeros(data.shape, dtype=bool)
    for y in range(row, data.shape[0]):
        preceding = y - shear_px
        low = int(math.floor(preceding))
        fraction = preceding - low
        rhs = data[y].copy()
        row_good = good[y].copy()
        self_weight = 0.0
        for position, weight in ((low, 1.0 - fraction), (low + 1, fraction)):
            if weight < 1e-12 or position < row:
                continue  # explicitly declared zero-vacuum boundary
            if position == y:
                self_weight += weight
            else:
                row_good &= valid[position]
                rhs += weight * np.where(valid[position], phase[position], 0.0)
        phase[y, row_good] = rhs[row_good] / (1.0 - self_weight)
        valid[y] = row_good
    if boundary == "bottom":
        phase, valid = phase[::-1], valid[::-1]
    return phase, valid


def analyze_pair(reference: np.ndarray, image: np.ndarray, settings: dict, role: str) -> dict[str, Any]:
    """Analyze one shot against its immutable vacuum reference.

    Core settings: carrier_x/y (cycles/pixel, None for auto), filter_radius
    (cycles/pixel, default .05), phase_sign (+1/-1), phase_branch (integer),
    wavelength_nm (632.8), path_length_mm (1), pixel_size_um (optional),
    nomarski_mode ('ideal_reference_arm', 'finite_shear', 'differential_only'),
    shear_px, shear_boundary ('top'/'bottom'), shear_boundary_row (optional).

    If a carrier cannot be identified, raises ValueError. Low-visibility shot
    pixels become NaN rather than invented values. Calibration and validity
    limitations accompany every result in metadata.
    """
    reference = np.asarray(reference, dtype=np.float64)
    image = np.asarray(image, dtype=np.float64)
    if reference.ndim != 2 or reference.shape != image.shape or min(reference.shape) < 32:
        raise ValueError("Reference and shot must be equal-size 2D images of at least 32 pixels per side.")
    if not np.isfinite(reference).all() or not np.isfinite(image).all():
        raise ValueError("Raw reference/shot images must contain only finite values.")
    settings = dict(settings or {})
    normalized_role = role.lower().replace("_", "-").replace(" ", "")
    is_nomarski = normalized_role in ("nomarski", "nom", "nomarski-cd")
    if not is_nomarski and normalized_role not in ("mach-zehnder", "machzehnder", "mz", "mzi", "mach-zehnder-ef"):
        raise ValueError(f"Unknown interferometer role: {role}")
    sign = float(settings.get("phase_sign", 1.0))
    if sign not in (-1, 1):
        raise ValueError("phase_sign must be +1 or -1; calibrate optical sign explicitly.")
    branch_value = float(settings.get("phase_branch", 0))
    if not np.isfinite(branch_value) or branch_value != round(branch_value):
        raise ValueError("phase_branch must be an integer fringe order.")
    branch = int(branch_value)
    wavelength = float(settings.get("wavelength_nm", 632.8))
    path_mm = float(settings.get("path_length_mm", 1.0))
    density_factor = argon_density_factor(wavelength, path_mm)
    cx, cy, snr = _carrier(reference, settings)
    mask, radius = _filter(reference.shape, cx, cy, float(settings.get("filter_radius", 0.05)))

    def sideband(raw: np.ndarray) -> np.ndarray:
        spectrum = np.fft.fftshift(np.fft.fft2(raw - np.mean(raw)))
        return np.fft.ifft2(np.fft.ifftshift(spectrum * mask))

    ref_complex, shot_complex = sideband(reference), sideband(image)
    ref_amp, shot_amp = np.abs(ref_complex), np.abs(shot_complex)
    ref_scale = float(np.median(ref_amp))
    fraction = float(settings.get("minimum_amplitude_fraction", 0.10))
    if not 0 < fraction < 1:
        raise ValueError("minimum_amplitude_fraction must lie between 0 and 1.")
    valid = (ref_amp >= max(ref_scale * fraction, 1e-12)) & (shot_amp >= max(ref_scale * fraction, 1e-12))
    visibility = 2 * ref_scale / max(abs(float(reference.mean())), 1e-12)
    if visibility < float(settings.get("minimum_reference_visibility", 0.02)):
        raise ValueError("Reference fringe contrast is too low for reliable phase recovery.")
    edge = int(settings.get("edge_margin_px", math.ceil(1.0 / radius)))
    if edge < 0 or edge * 2 >= min(reference.shape):
        raise ValueError("Edge exclusion is invalid for this image size.")
    if edge:
        valid[:edge] = valid[-edge:] = False
        valid[:, :edge] = valid[:, -edge:] = False
    saturation = settings.get("saturation_level")
    saturated_fraction = 0.0
    if saturation is not None:
        saturation = float(saturation)
        if not math.isfinite(saturation) or saturation <= 0:
            raise ValueError("Saturation level must be finite and positive.")
        saturated = (reference >= saturation) | (image >= saturation)
        saturated_fraction = float(saturated.mean())
        valid &= ~saturated
    wrapped = sign * np.angle(shot_complex * np.conj(ref_complex))
    differential, unwrap_metadata = _unwrap(wrapped, valid, branch)
    wrapped[~valid] = np.nan
    phase = differential.copy()
    density = None
    warnings = [
        "Fringe order is not measured: a single shot can have an unknown global 2pi multiple.",
        "Optical phase sign must be calibrated; automatic positive flipping is disabled.",
        "Static scattered light/occlusion restoration is not performed; quality masks are incomplete diagnostics.",
    ]
    phase_kind = "optical_path_phase"
    density_status = "vacuum_reference_branch_assumed"
    model = "mach_zehnder_direct"
    boundary_row = None
    if is_nomarski:
        model = str(settings.get("nomarski_mode", "ideal_reference_arm"))
        if model == "ideal_reference_arm":
            warnings.append("IDEAL NOMARSKI MODEL: one sheared arm is assumed vacuum at every analyzed pixel. Verify before quantitative use.")
            density_status = "ideal_reference_arm_assumption"
        elif model == "finite_shear":
            shear = float(settings.get("shear_px", 0))
            if shear <= 0:
                phase_kind = "vertical_shear_differential_phase"
                density_status = "unavailable_shear_not_calibrated"
                warnings.append("Density unavailable: specify a measured vertical shear and a known zero-phase boundary.")
            else:
                boundary = str(settings.get("shear_boundary", "top"))
                boundary_row = settings.get("shear_boundary_row")
                if boundary_row is None:
                    boundary_row = edge if boundary == "top" else reference.shape[0] - 1 - edge
                phase, valid = reconstruct_vertical_shear(differential, shear, valid, boundary, boundary_row)
                density_status = "finite_shear_zero_boundary_assumption"
                warnings.append("Finite-shear inversion assumes zero phase outside its declared boundary and can amplify noise.")
        elif model == "differential_only":
            phase_kind = "vertical_shear_differential_phase"
            density_status = "unavailable_differential_only"
        else:
            raise ValueError(f"Unknown Nomarski analysis model: {model}")
    if np.any(valid) and not density_status.startswith("unavailable"):
        density = phase * density_factor
    if not np.any(valid):
        density_status = "unavailable_no_valid_pixels"
        warnings.append("No valid shot pixels remain after fringe-visibility and boundary checks.")
    if unwrap_metadata["connected_components"] > 1:
        warnings.append("Disconnected phase regions have independent unresolved integer fringe orders.")
    if saturated_fraction:
        warnings.append("Saturated pixels were excluded. Clipping can also bias neighboring Fourier-filtered phase; no restoration was performed.")
    metadata = {
        "analysis_version": "1.0.4", "role": role, "reference_state": "vacuum", "gas": "neutral_Ar",
        "shape_yx": list(reference.shape), "carrier_x": cx, "carrier_y": cy,
        "carrier_units": "cycles/pixel", "reference_carrier_snr": snr,
        "reference_visibility_estimate": visibility, "filter_radius": radius,
        "filter_radius_requested": float(settings.get("filter_radius", 0.05)),
        "filter_type": "circular_flat_70_percent_cosine_edge", "edge_margin_px": edge,
        "phase_sign": sign, "phase_branch": branch, "phase_kind": phase_kind,
        "absolute_fringe_order_measured": False, "density_status": density_status,
        "density_definition": "neutral_Ar_number_density_average_along_optical_path_cm^-3",
        "wavelength_nm": wavelength, "path_length_mm": path_mm,
        "argon_refractivity_per_atom_m3": argon_refractivity_per_atom(wavelength),
        "density_cm3_per_rad": density_factor,
        "density_model": "linear_dilute_refractivity; reference_number_density=101325/(kB*288.15)",
        "nomarski_mode": model if is_nomarski else None,
        "shear_axis": "y" if is_nomarski else None,
        "shear_px": settings.get("shear_px") if is_nomarski else None,
        "shear_boundary": settings.get("shear_boundary", "top") if is_nomarski else None,
        "shear_boundary_row": boundary_row,
        "pixel_size_um": settings.get("pixel_size_um"),
        "saturation_level": saturation, "saturated_fraction": saturated_fraction,
        "valid_fraction": float(valid.mean()), "warnings": warnings, "sources": SOURCES,
        "no_spatial_mean_or_plane_subtraction": True, "negative_density_clipped": False,
        **unwrap_metadata,
    }
    return {"phase_rad": phase, "density_cm3": density, "valid_mask": valid,
            "wrapped_phase_rad": wrapped, "differential_phase_rad": differential,
            "metadata": metadata}


def save_analysis(result: dict, output_base: Path) -> dict[str, str]:
    """Publish complete numerical/plot files only after all rendering succeeds."""
    base = Path(output_base)
    base.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".analysis-", dir=base.parent) as temporary:
        staged = _save_analysis_files(result, Path(temporary) / base.name)
        outputs = {key: str(base.parent / Path(value).name) for key, value in staged.items()}
        for key, value in staged.items():
            os.replace(value, outputs[key])
    return outputs


from app_core import plot_locked as _shared_plot_lock


@_shared_plot_lock
def _save_analysis_files(result: dict, output_base: Path) -> dict[str, str]:
    """Save numeric arrays, metadata, and scientific PNGs without a GUI backend.

    NPZ includes NaNs and a validity mask; it does not replace missing density
    with zero. No pickle is needed to read metadata_json from the archive.
    """
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib import colormaps

    base = Path(output_base)
    base.parent.mkdir(parents=True, exist_ok=True)
    paths = {"npz": str(base) + ".npz", "phase_png": str(base) + "_phase.png",
             "density_png": str(base) + "_density.png", "metadata_json": str(base) + "_analysis.json"}
    metadata = result["metadata"]
    encoded = json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False)
    arrays = {"phase_rad": np.asarray(result["phase_rad"], np.float32),
              "valid_mask": np.asarray(result["valid_mask"], bool),
              "differential_phase_rad": np.asarray(result["differential_phase_rad"], np.float32),
              "wrapped_phase_rad": np.asarray(result["wrapped_phase_rad"], np.float32),
              "metadata_json": np.array(encoded)}
    if result["density_cm3"] is not None:
        arrays["density_cm3"] = np.asarray(result["density_cm3"], np.float32)
    np.savez_compressed(paths["npz"], **arrays)
    Path(paths["metadata_json"]).write_text(encoded, encoding="utf-8")
    shape = result["phase_rad"].shape
    pixel_um = metadata.get("pixel_size_um")
    calibrated_axes = pixel_um is not None and float(pixel_um) > 0
    scale = float(pixel_um) / 1000 if calibrated_axes else 1.0
    extent = [-0.5 * scale, (shape[1] - 0.5) * scale, (shape[0] - 0.5) * scale, -0.5 * scale]
    axis_unit = "mm" if calibrated_axes else "pixel"
    for key, field, label, title in (
        ("phase_png", "phase_rad", "Phase (rad)", "Differential phase" if metadata["phase_kind"].startswith("vertical") else "Phase relative to vacuum"),
        ("density_png", "density_cm3", r"Ar number density (cm$^{-3}$)", "Path-averaged neutral Ar density"),
    ):
        figure = Figure(figsize=(7.0, 5.3), dpi=130)
        FigureCanvasAgg(figure)
        axes = figure.add_subplot(111)
        data = result[field]
        axes.set_title(f"{metadata['role']} | {title}", fontsize=11)
        axes.set_xlabel(f"x ({axis_unit})")
        axes.set_ylabel(f"y ({axis_unit})")
        if data is None or not np.any(np.isfinite(data)):
            axes.text(0.5, 0.5, "Unavailable\n" + metadata["density_status"].replace("_", " "),
                      ha="center", va="center", transform=axes.transAxes, wrap=True)
        else:
            cmap = colormaps["RdBu_r"].copy()
            cmap.set_bad("#d9d9d9")
            limit = max(float(np.nanmax(np.abs(data))), 1e-12)
            shown = axes.imshow(data, cmap=cmap, vmin=-limit, vmax=limit, origin="upper", extent=extent, interpolation="nearest")
            figure.colorbar(shown, ax=axes, label=label, fraction=0.046, pad=0.04)
        footer = f"L={metadata['path_length_mm']:g} mm; vacuum reference; integer fringe order assumed ({metadata['phase_branch']:+d})"
        if metadata.get("nomarski_mode") == "ideal_reference_arm":
            footer += "\nIDEAL: one sheared arm remains vacuum"
        figure.text(0.5, 0.015, footer, ha="center", va="bottom", fontsize=7, color="#444444")
        figure.tight_layout(rect=(0, 0.06, 1, 1))
        figure.savefig(paths[key], dpi=130)
        figure.clear()
    return paths
