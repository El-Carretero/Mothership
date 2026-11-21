"""Vimba X / VmbPy dual Manta acquisition, armed by one hardware edge.

Both cameras use AcquisitionStart/Line1/RisingEdge and their own fixed-rate
timers thereafter. This synchronizes the start; it does not phase-lock their
clocks. No per-frame, software-trigger, or free-run fallback is performed.

References (accessed 2026-10-16): Allied Vision GigE Features Reference V5.6.3,
pp. 16-26, 118, 136; Vimba X Python API and Image Transform manuals.
https://www.alliedvision.com/assets/support/Camera-Documentation/Allied-Vision/User-guides/GigE_Features_Reference.pdf
https://docs.alliedvision.com/pythonAPIManual.html
https://docs.alliedvision.com/imagetransformManual.html
"""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from ctypes import cast, c_void_p, string_at
import importlib
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any

import numpy as np
from .capture_only import CaptureOnlyStream


FPS_REL_TOL = 1e-4  # 100 ppm: accepts camera timer quantization, not 59.9 vs 60 Hz.
FPS_ABS_TOL = 1e-6
PER_CAMERA_STREAM_BUDGET = 55_000_000  # Two cameras: at most 110 MB/s total.
_UNSUPPORTED_CODES = {-17, -18}  # VmbError.NotImplemented_, VmbError.NotSupported
_APP_LOCAL_GIGE_CTI = Path(__file__).resolve().parents[1] / "vendor" / "GigE" / "VimbaGigETL.cti"


class CameraError(RuntimeError):
    """A configuration or acquisition error requiring operator attention."""


class FrameRateUnavailable(CameraError):
    """Verified capacity limit; permits only the explicit lossless packing retry."""


def _load_sdk():
    try:
        if (sys.platform == "win32" and "GENICAM_GENTL64_PATH" not in os.environ
                and _APP_LOCAL_GIGE_CTI.is_file()):
            os.environ.setdefault("GENICAM_GENTL64_PATH", str(_APP_LOCAL_GIGE_CTI.parent))
        return importlib.import_module("vmbpy")
    except Exception as exc:
        raise CameraError(
            "VmbPy/Vimba X is unavailable. Install Allied Vision Vimba X with its "
            "GigE transport layer, then run install.bat. Close Vimba Viewer before capture. "
            f"Details: {exc}"
        ) from exc


def _name(value: Any) -> str:
    if hasattr(value, "get_name"):
        return str(value.get_name())
    if hasattr(value, "name"):
        return str(value.name)
    return str(value)


def _feature_value(value: Any) -> Any:
    """Normalize SDK enum entries while preserving numeric/boolean readbacks.

    VmbPy 1.2.x EnumEntry exposes __str__ and as_tuple(), not get_name().
    Comparing that object directly with a requested string always mismatches.
    Keep support for named enum wrappers used by other SDK versions as well.
    """
    if any(hasattr(value, attr) for attr in ("get_name", "as_tuple", "name")):
        return _name(value)
    return value


def _find(cam, names):
    # The SDK keeps an inventory of feature objects. Use it to distinguish a
    # genuinely absent node from a lookup/access/transport failure.
    inventory = getattr(cam, "get_all_features", None)
    if callable(inventory):
        try:
            features = {feature.get_name(): feature for feature in inventory()}
        except Exception as exc:
            raise CameraError(f"Cannot enumerate camera features: {exc}") from exc
        return next(((name, features[name]) for name in names if name in features), (None, None))
    for name in names:
        try:
            return name, cam.get_feature_by_name(name)
        except KeyError:
            continue
        except Exception as exc:
            raise CameraError(f"Cannot look up camera feature {name}: {exc}") from exc
    return None, None


def _sdk_error_code(exc):
    """Read structured native errors through VmbFeatureError exception chaining."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        getter = getattr(exc, "get_error_code", None)
        if callable(getter):
            try:
                return int(getter())
            except (TypeError, ValueError):
                pass
        exc = exc.__cause__ if exc.__cause__ is not None else exc.__context__
    return None


def _zero_trigger_delay(cam, selector):
    """Verify zero without requiring optional range/increment queries.

    Some firmware exposes TriggerDelayAbs but cannot query its range for the
    selected trigger. A readable nonzero delay must be cleared and verified;
    failure after observing a nonzero value is never treated as unsupported.
    """
    name, node = _find(cam, ("TriggerDelayAbs", "TriggerDelay"))
    result = {"selector": selector, "node": name}
    if node is None:
        return {**result, "status": "not_exposed"}
    try:
        current = node.get()
    except Exception as exc:
        code = _sdk_error_code(exc)
        if code in _UNSUPPORTED_CODES:
            return {**result, "status": "unsupported", "sdk_error_code": code}
        raise CameraError(f"Cannot read {selector}/{name}: {exc}") from exc
    try:
        if not math.isfinite(float(current)):
            raise CameraError(f"{selector}/{name}: invalid delay readback {current!r}")
        if not math.isclose(float(current), 0.0, rel_tol=0, abs_tol=1e-6):
            node.set(0.0)
            current = node.get()
        if not math.isclose(float(current), 0.0, rel_tol=0, abs_tol=1e-6):
            raise CameraError(f"{selector}/{name}: zero required, readback {current!r}")
        return {**result, "status": "zero_verified", "value_us": float(current)}
    except CameraError:
        raise
    except Exception as exc:
        raise CameraError(f"Cannot clear and verify {selector}/{name}=0: {exc}") from exc


def _read(cam, names, default=None):
    if isinstance(names, str):
        names = (names,)
    _, feature = _find(cam, names)
    if feature is None:
        return default
    try:
        return _feature_value(feature.get())
    except Exception:
        return default


def _set(cam, names, value, *, required=True, tolerance=1e-6, abs_tolerance=None):
    """Write and verify a real node. Missing optional nodes alone are ignored."""
    if isinstance(names, str):
        names = (names,)
    name, feature = _find(cam, names)
    if feature is None:
        if required:
            raise CameraError(f"Required camera feature is unavailable: {' / '.join(names)}")
        return None, None
    try:
        if hasattr(feature, "get_available_entries"):
            available = [_name(item) for item in feature.get_available_entries()]
            if str(value) not in available:
                raise CameraError(f"{name}={value} is unsupported; available: {available}")
        old = _feature_value(feature.get())
        if old != value:
            feature.set(value)
        actual = _feature_value(feature.get())
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            if not math.isclose(float(actual), float(value), rel_tol=tolerance,
                                abs_tol=tolerance if abs_tolerance is None else abs_tolerance):
                raise CameraError(f"{name} readback {actual} differs from requested {value}")
        elif actual != value:
            raise CameraError(f"{name} readback {actual!r} differs from requested {value!r}")
        return name, actual
    except CameraError:
        raise
    except Exception as exc:
        limits = ""
        try:
            limits = f"; allowed range {feature.get_range()}"
        except Exception:
            pass
        raise CameraError(f"Cannot set {name}={value}{limits}: {exc}") from exc


def _number(cam, names, value, *, required=True, tolerance=1e-5, abs_tolerance=None,
            allow_tolerant_boundary=False, exact=False):
    """Apply representable numeric values and retain the quantized readback."""
    if isinstance(names, str):
        names = (names,)
    name, node = _find(cam, names)
    if node is None:
        if required:
            raise CameraError(f"Required numeric feature missing: {' / '.join(names)}")
        return None, None
    try:
        lo, hi = map(float, node.get_range())
        target = float(value)
        if not all(math.isfinite(v) for v in (lo, hi, target)) or lo > hi:
            raise CameraError(f"{name}: invalid numeric value/range: {value}, [{lo}, {hi}]")
        if not lo <= target <= hi:
            boundary = lo if target < lo else hi
            if allow_tolerant_boundary and math.isclose(
                    target, boundary, rel_tol=tolerance,
                    abs_tol=tolerance if abs_tolerance is None else abs_tolerance):
                target = boundary
            else:
                raise CameraError(f"{name}: requested {value} is outside [{lo}, {hi}]")
        current = node.get()
        try:
            step = node.get_increment()
            increment = 0.0 if step is None else float(step)
        except AttributeError:
            increment = 0.0
        except Exception as exc:
            if _sdk_error_code(exc) not in _UNSUPPORTED_CODES:
                raise
            increment = 0.0
        if increment > 0:
            target = float(lo) + round((target - float(lo)) / increment) * increment
            target = min(float(hi), max(float(lo), target))
        if isinstance(current, int):
            target = int(round(target))
        if exact and target != value:
            raise CameraError(f"{name}: exact value {value} required; representable value is {target}")
        return _set(cam, (name,), target, tolerance=tolerance, abs_tolerance=abs_tolerance)
    except CameraError:
        raise
    except Exception as exc:
        raise CameraError(f"Cannot set {name}={value}: {exc}") from exc


def _device_description(cam):
    return {"id": str(cam.get_id()), "serial": str(cam.get_serial()),
            "model": str(cam.get_model())}


def enumerate_cameras(*, probe_features=True) -> list[dict]:
    """Enumerate hardware, optionally opening cameras to read supported settings."""
    sdk = _load_sdk()
    result = []
    with sdk.VmbSystem.get_instance() as system:
        for cam in system.get_all_cameras():
            item = _device_description(cam)
            result.append(item)
            if not probe_features:
                continue
            try:
                with cam:
                    item["pixel_formats"] = [_name(f) for f in cam.get_pixel_formats()
                                             if _name(f) in ("Mono8", "Mono12", "Mono12Packed")]
                    item["firmware"] = _read(cam, "DeviceFirmwareVersion")
                    for label, nodes in (("exposure_range_us", ("ExposureTimeAbs", "ExposureTime")),
                                         ("gain_range_db", ("Gain", "GainAbs")),
                                         ("fps_range", ("AcquisitionFrameRateAbs", "AcquisitionFrameRate"))):
                        _, feat = _find(cam, nodes)
                        item[label] = list(feat.get_range()) if feat is not None else None
                    selector = cam.get_feature_by_name("TriggerSelector")
                    item["trigger_selectors"] = [_name(e) for e in selector.get_available_entries()]
            except Exception as exc:
                item["error"] = str(exc)
    return result


def copy_mono_frame(frame, sdk) -> tuple[np.ndarray, str, int]:
    """Own the pixels before requeue; packed -> Mono16 preserves 12-bit counts.

    VmbPy 1.2.3 exposes Mono16, not Mono12, as a conversion destination.
    Its ImageTransform conversion is LSB-aligned, little-endian and lossless.
    We never infer bit alignment from image brightness or rescale intensities.
    """
    fmt = _name(frame.get_pixel_format())
    if fmt not in ("Mono8", "Mono12", "Mono12Packed"):
        raise CameraError(f"Unexpected camera pixel format: {fmt}")
    source = frame.convert_pixel_format(sdk.PixelFormat.Mono16) if fmt == "Mono12Packed" else frame
    array = source.as_numpy_ndarray()
    if array.ndim == 3 and array.shape[2] == 1:
        array = array[:, :, 0]
    if array.ndim != 2 or not array.size:
        raise CameraError(f"Expected monochrome 2D data, received shape {array.shape}")
    bit_depth = 8 if fmt == "Mono8" else 12
    expected_dtype = np.dtype(np.uint8 if bit_depth == 8 else np.uint16)
    if array.dtype.kind != "u" or array.dtype.itemsize != expected_dtype.itemsize:
        raise CameraError(f"Invalid {fmt} dtype: {array.dtype}")
    # np.array(..., dtype=uint16) can retain VmbPy's equivalent dtype metadata,
    # which holds a native buffer reference and triggers NPY serialization warnings.
    # Allocate a clean destination explicitly, then copy the unchanged values.
    pixels = np.empty(array.shape, dtype=expected_dtype, order="C")
    np.copyto(pixels, array, casting="equiv")
    if bit_depth == 12 and pixels.size and int(pixels.max()) > 4095:
        raise CameraError("12-bit image exceeds 4095. Unsupported bit alignment; acquisition stopped.")
    return pixels, fmt, bit_depth


def copy_mono12_packed_frame(frame, native, expected_shape):
    """Copy the owned image span before the capture-only stream requeues it."""
    fmt = _name(frame.get_pixel_format())
    shape = (frame.get_height(), frame.get_width())
    if fmt != "Mono12Packed" or shape != expected_shape:
        raise CameraError(f"Expected Mono12Packed geometry {expected_shape}, received {fmt}/{shape}")
    height, width = shape
    size = height * width * 3 // 2
    # CaptureOnlyStream pins the VmbPy ABI. Its native frame accessor identifies
    # imageData even when it starts after the base allocation address.
    start = cast(native.buffer, c_void_p).value
    image = cast(native.imageData, c_void_p).value
    if not start or not image or not start <= image <= start + native.bufferSize - size:
        raise CameraError("Native Mono12Packed image span does not match its buffer")
    return string_at(image, size)


class MantaPair:
    """Context-managed pair. Call arm() before issuing the single DG trigger.

    get() returns a complete frame or raises queue.Empty on a timeout. Any data
    loss, unexpected ID, invalid frame, queue overflow, or SDK exception is fatal.
    A supervisor stops both streams outside of the SDK callbacks on failure.
    """
    def __init__(self, camera_configs: list[dict], fps: float, frame_count: int,
                 queue_size: int = 128, *, native_packed_shape=None):
        if len(camera_configs) != 2:
            raise ValueError("Exactly two camera configurations are required")
        if {c.get("role") for c in camera_configs} != {"nomarski", "mach_zehnder"}:
            raise ValueError("Camera roles must be nomarski and mach_zehnder")
        ids = [c.get("id") for c in camera_configs]
        if not all(ids) or len(set(ids)) != 2:
            raise ValueError("Select two different camera IDs")
        if not math.isfinite(fps) or not 1 <= fps <= 60:
            raise ValueError("FPS must be between 1 and 60")
        if isinstance(frame_count, bool) or int(frame_count) != frame_count or not 1 <= frame_count <= 65535:
            raise ValueError("Frame count must be an integer from 1 to 65535")
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        if native_packed_shape is not None:
            height, width = native_packed_shape
            if type(height) is not int or type(width) is not int or height < 1 or width < 2 or width % 2:
                raise ValueError("Native Mono12Packed requires an even width and positive height")
        self.configs = deepcopy(camera_configs)
        self.native_packed_shape = native_packed_shape
        self.fps, self.frame_count = float(fps), int(frame_count)
        self._queue = queue.Queue(maxsize=queue_size)
        self._stack = None
        self._sdk = None
        self._cameras = []
        self._started = []
        self._info = {"acquisition": "single_hardware_start_then_internal_fixed_rate",
                      "cross_camera_clock_synchronized": False, "requested_fps": self.fps,
                      "frame_count": self.frame_count, "cameras": {}}
        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._fatal = threading.Event()
        self._stopping = threading.Event()
        self._monitor = None
        self._errors = []
        self._counts = {c["role"]: 0 for c in self.configs}
        self._last_ids = {}
        self._last_timestamps = {}
        self._armed = False
        self._armed_once = False

    @property
    def info(self):
        with self._lock:
            return deepcopy(self._info)

    def health(self):
        with self._lock:
            return {"armed": self._armed, "received": dict(self._counts),
                    "queued": self._queue.qsize(), "errors": list(self._errors)}

    def _error(self, message):
        with self._lock:
            self._errors.append(str(message))
        self._fatal.set()

    def check_errors(self):
        if self._fatal.is_set():
            self.stop()
            with self._lock:
                message = "; ".join(self._errors)
            raise CameraError(message)

    def verify_waiting_for_trigger(self):
        """Reject any frame received before the caller sends its master trigger."""
        self.check_errors()
        with self._lock:
            received = dict(self._counts)
            arrived = any(received.values())
        if arrived:
            self._error("Frames arrived before the DG trigger; hardware acquisition-start gate failed; "
                        f"received={received}")
            self.check_errors()

    def __enter__(self):
        if self._stack is not None:
            raise CameraError("Camera pair is already open")
        self._sdk = _load_sdk()
        self._stack = ExitStack()
        try:
            system = self._stack.enter_context(self._sdk.VmbSystem.get_instance())
            version = getattr(system, "get_version", None)
            if callable(version):
                self._info["sdk_version"] = str(version())
            for cfg in self.configs:
                cam = self._stack.enter_context(system.get_camera_by_id(str(cfg["id"])))
                identity = _device_description(cam)
                for previous in self._info["cameras"].values():
                    if (identity["id"] == previous["id"] or
                            identity["serial"] and identity["serial"] == previous["serial"]):
                        raise CameraError("Two roles resolve to the same physical camera; select two different serial numbers")
                self._cameras.append((cfg["role"], cam))
                try:
                    self._info["cameras"][cfg["role"]] = self._configure(cam, cfg)
                except FrameRateUnavailable as exc:
                    # A transport packing change preserves the sensor's 12-bit
                    # samples and requested timing. It is not an FPS fallback.
                    if (cfg.get("pixel_format") != "Mono12" or not cfg.get("auto_pack_12bit", True)
                            or "Mono12Packed" not in {_name(f) for f in cam.get_pixel_formats()}):
                        raise
                    negotiation = {"requested": "Mono12", "attempted": "Mono12Packed",
                                   "reason": str(exc), "status": "preparing",
                                   "initial_configuration": deepcopy(self._info["cameras"][cfg["role"]])}
                    try:
                        self._configure(cam, {**cfg, "pixel_format": "Mono12Packed"})
                        negotiation["status"] = "applied"
                    except Exception:
                        negotiation["status"] = "failed"
                        raise
                    finally:
                        self._info["cameras"][cfg["role"]]["requested_pixel_format"] = "Mono12"
                        self._info["cameras"][cfg["role"]]["format_negotiation"] = negotiation
            # A pair must not silently run at different quantized rates.
            rates = [i["fps"] for i in self._info["cameras"].values()]
            if not math.isclose(rates[0], rates[1], rel_tol=1e-6, abs_tol=1e-6):
                raise CameraError(f"Camera FPS readbacks differ: {rates}")
            return self
        except Exception as exc:
            self._info["configuration_error"] = str(exc)
            self._info["configuration_sdk_error_code"] = _sdk_error_code(exc)
            self.__exit__(None, None, None)
            raise

    def _configure(self, cam, cfg):
        info = _device_description(cam)
        self._info["cameras"][cfg["role"]] = info
        info["configuration_stage"] = "identity"
        expected_serial = cfg.get("serial")
        if expected_serial and info["serial"] != str(expected_serial):
            raise CameraError(f"{cfg['role']}: serial mismatch: expected {expected_serial}, got {info['serial']}")
        if "G-046B" not in info["model"] and "G046B" not in info["model"]:
            raise CameraError(f"Expected Manta G-046B, got {info['model']}")
        requested_format = cfg.get("pixel_format", "Mono12Packed")
        info["requested_pixel_format"] = requested_format
        supported = {_name(item): item for item in cam.get_pixel_formats()}
        if requested_format not in ("Mono8", "Mono12", "Mono12Packed") or requested_format not in supported:
            raise CameraError(f"{info['id']}: {requested_format} unsupported; available {list(supported)}")

        # Disable other retained trigger selectors before configuring this run.
        info["configuration_stage"] = "trigger_selectors"
        selector = cam.get_feature_by_name("TriggerSelector")
        selectors = [_name(entry) for entry in selector.get_available_entries()]
        if "AcquisitionStart" not in selectors or "FrameStart" not in selectors:
            raise CameraError("This camera does not expose AcquisitionStart hardware triggering. "
                              "No software or per-frame fallback is allowed.")
        for value in selectors:
            _set(cam, "TriggerSelector", value)
            _set(cam, "TriggerMode", "Off")
        _set(cam, "AcquisitionMode", "MultiFrame")
        _number(cam, "AcquisitionFrameCount", self.frame_count, exact=True)

        info["configuration_stage"] = "sensor_settings"
        _set(cam, "ExposureAuto", "Off", required=False)
        _set(cam, "GainAuto", "Off", required=False)
        _set(cam, "GainSelector", "All", required=False)
        _set(cam, "ExposureMode", "Timed")
        _set(cam, "GammaEnable", False, required=False)
        _number(cam, "Gamma", 1.0, required=False)
        # LUTEnable applies to the selected bank, not globally. Disable every
        # exposed bank so a retained LUT1 cannot survive when LUT2 was selected.
        _, lut_selector = _find(cam, ("LUTSelector",))
        if lut_selector is not None:
            banks = [_name(entry) for entry in lut_selector.get_available_entries()]
            for bank in banks:
                _set(cam, "LUTSelector", bank)
                _set(cam, "LUTEnable", False)
            info["disabled_lut_banks"] = banks
        else:
            _set(cam, "LUTEnable", False, required=False)
        _set(cam, "ChunkModeActive", False, required=False)
        _set(cam, "StreamHoldEnable", "Off", required=False)
        _set(cam, "ReverseX", False, required=False)
        _set(cam, "ReverseY", False, required=False)
        # Full-sensor, unbinned acquisition prevents a retained Viewer ROI.
        for name in ("BinningHorizontal", "BinningVertical", "DecimationHorizontal", "DecimationVertical"):
            _number(cam, name, 1, required=False)
        _number(cam, "OffsetX", 0, required=False)
        _number(cam, "OffsetY", 0, required=False)
        for name in ("Width", "Height"):
            _, node = _find(cam, (name,))
            if node is None:
                raise CameraError(f"Required {name} feature missing")
            _number(cam, name, node.get_range()[1])
        cam.set_pixel_format(supported[requested_format])
        actual_format = _name(cam.get_pixel_format())
        if actual_format != requested_format:
            raise CameraError(f"Pixel format readback mismatch: {actual_format}")
        exp_node, exposure = _number(cam, ("ExposureTimeAbs", "ExposureTime"), float(cfg.get("exposure_us", 35.0)))
        gain_node, gain = _number(cam, ("Gain", "GainAbs"), float(cfg.get("gain_db", 0.0)))
        if exposure * self.fps >= 1e6:
            raise CameraError(f"Exposure {exposure} us is too long for {self.fps} Hz")

        info["configuration_stage"] = "network_bandwidth"
        width, height = int(_read(cam, "Width")), int(_read(cam, "Height"))
        if self.native_packed_shape is not None and (
            actual_format != "Mono12Packed" or (height, width) != self.native_packed_shape
        ):
            raise CameraError(f"Native recording requires Mono12Packed geometry {self.native_packed_shape}; "
                              f"configured {actual_format}/{(height, width)}")
        bytes_per_pixel = {"Mono8": 1.0, "Mono12Packed": 1.5, "Mono12": 2.0}[actual_format]
        image_bytes = math.ceil(width * height * bytes_per_pixel)
        reported_payload = _read(cam, "PayloadSize")
        payload = image_bytes if reported_payload is None else int(reported_payload)
        if payload < image_bytes:
            raise CameraError(f"Invalid PayloadSize {payload}; image requires {image_bytes} bytes")
        if self.native_packed_shape is not None and payload != image_bytes:
            raise CameraError(f"Native Mono12Packed requires an image-only payload of {image_bytes} bytes, got {payload}")
        required_rate = payload * self.fps
        # Preserve useful readbacks even when frame-rate preparation fails.
        info.update({"role": cfg["role"], "pixel_format": actual_format,
                     "width": width, "height": height, "payload_bytes": payload,
                     "payload_source": "PayloadSize" if reported_payload is not None else "image_calculation",
                     "exposure_us": float(exposure), "gain_db": float(gain),
                     "requested_fps": self.fps, "required_payload_bytes_per_second": required_rate,
                     "shared_link_budget_bytes_per_second": 2 * PER_CAMERA_STREAM_BUDGET})
        _set(cam, ("BandwidthControlMode", "BandwidthCtrlMode"), "StreamBytesPerSecond", required=False)
        # Set packet size before querying bandwidth-dependent frame-rate bounds.
        _number(cam, "GevSCPSPacketSize", 1500, required=False)
        _, bandwidth_node = _find(cam, ("StreamBytesPerSecond",))
        if bandwidth_node is None:
            raise CameraError("Required numeric feature missing: StreamBytesPerSecond")
        bandwidth_lo, bandwidth_hi = map(float, bandwidth_node.get_range())
        if not all(math.isfinite(v) for v in (bandwidth_lo, bandwidth_hi)) or bandwidth_lo > bandwidth_hi:
            raise CameraError("Invalid StreamBytesPerSecond range")
        budget_cap = min(PER_CAMERA_STREAM_BUDGET, bandwidth_hi)
        bandwidth = min(budget_cap, max(bandwidth_lo, 45_000_000, math.ceil(required_rate * 1.03)))
        info["per_camera_stream_budget_bytes_per_second"] = budget_cap
        if bandwidth_lo > budget_cap or required_rate > budget_cap:
            raise FrameRateUnavailable("Requested image format/FPS exceeds shared GigE bandwidth. "
                              "Use Mono12Packed or reduce FPS.")
        _, actual_bandwidth = _number(cam, "StreamBytesPerSecond", bandwidth)
        if actual_bandwidth > budget_cap:
            raise CameraError("StreamBytesPerSecond readback exceeds the shared-link budget")
        info["stream_bytes_per_second"] = int(actual_bandwidth)
        if actual_bandwidth < required_rate:
            raise CameraError("Camera bandwidth readback cannot carry requested FPS")
        _set(cam, "StreamFrameRateConstrain", True, required=False)
        info["stream_frame_rate_constrain"] = _read(cam, "StreamFrameRateConstrain")
        info["packet_size_bytes"] = _read(cam, "GevSCPSPacketSize")
        info["bandwidth_control_mode"] = _read(cam, ("BandwidthControlMode", "BandwidthCtrlMode"))

        _set(cam, "TriggerSelector", "FrameStart")
        _set(cam, "TriggerMode", "Off")
        # The vendor defines TriggerDelayAbs only for external trigger sources.
        # FrameStart is disabled here, so a retained delay is not applied.
        trigger_delays = {"FrameStart": {"selector": "FrameStart", "status": "not_applicable_internal_fixed_rate"}}
        info["configuration_stage"] = "frame_rate"
        # Payload * FPS is only an estimate. Read the device's actual ceiling
        # after network configuration. If needed, try the remaining shared-link
        # budget once; never bypass StreamFrameRateConstrain or change the user's
        # FPS, pixel format, exposure, frame count, or experiment timing.
        attempts = info["bandwidth_fps_attempts"] = []
        for attempt in range(2):
            fps_name, fps_feature = _find(cam, ("AcquisitionFrameRateAbs", "AcquisitionFrameRate"))
            if fps_feature is None:
                raise CameraError("Required camera frame-rate feature missing")
            fps_lo, fps_hi = map(float, fps_feature.get_range())
            _, limit_feature = _find(cam, ("AcquisitionFrameRateLimit",))
            limit = float(limit_feature.get()) if limit_feature is not None else fps_hi
            if not all(math.isfinite(v) for v in (fps_lo, fps_hi, limit)) or fps_lo > fps_hi or limit <= 0:
                raise CameraError("Invalid camera frame-rate range/limit")
            maximum = min(fps_hi, limit)
            info.update({"fps_available_range_hz": [fps_lo, fps_hi],
                         "fps_limit_hz": limit, "fps_max_hz": maximum})
            attempts.append({"stream_bytes_per_second": int(actual_bandwidth),
                             "fps_range_hz": [fps_lo, fps_hi], "fps_limit_hz": limit,
                             "fps_max_hz": maximum})
            if self.fps <= maximum or math.isclose(self.fps, maximum, rel_tol=FPS_REL_TOL, abs_tol=FPS_ABS_TOL):
                break
            if attempt == 0 and actual_bandwidth < budget_cap:
                _, actual_bandwidth = _number(cam, "StreamBytesPerSecond", budget_cap)
                info["stream_bytes_per_second"] = int(actual_bandwidth)
                if actual_bandwidth > budget_cap:
                    raise CameraError("StreamBytesPerSecond readback exceeds the shared-link budget")
                continue
            format_tip = ("Select Mono12Packed for BOTH cameras, or reduce FPS. "
                          if actual_format == "Mono12" else "Reduce the shared FPS setting. ")
            raise FrameRateUnavailable(
                f"{cfg['role']} ({info['id']}): requested {self.fps:g} FPS; current maximum {maximum:.6f} FPS. "
                f"{actual_format}, {width}x{height}, exposure {exposure:g} us, "
                f"StreamBytesPerSecond={int(actual_bandwidth)}, packet size={info['packet_size_bytes']}. "
                f"{format_tip}Check exposure and diagnostics.json. "
                "No DG trigger sent; requested FPS was not reduced.")
        fps_node, actual_fps = _number(cam, ("AcquisitionFrameRateAbs", "AcquisitionFrameRate"),
                                      self.fps, tolerance=FPS_REL_TOL, abs_tolerance=FPS_ABS_TOL,
                                      allow_tolerant_boundary=True)
        # Small hardware quantization is recorded; a materially lower rate is not accepted.
        if not math.isclose(actual_fps, self.fps, rel_tol=FPS_REL_TOL, abs_tol=FPS_ABS_TOL):
            raise CameraError(f"Camera cannot maintain requested FPS: {self.fps}, readback {actual_fps}")
        limit = _read(cam, "AcquisitionFrameRateLimit")
        if limit is not None and float(limit) < actual_fps and not math.isclose(
                float(limit), actual_fps, rel_tol=FPS_REL_TOL, abs_tol=FPS_ABS_TOL):
            raise CameraError(f"Camera frame-rate limit {limit} is below readback {actual_fps} Hz")

        info["configuration_stage"] = "acquisition_start_gate"
        # A retained 50 us glitch filter can discard the default 20 us pulse.
        # Reset only the input used by this application (GigE reference p.129).
        _, glitch_node = _find(cam, ("SyncInGlitchFilter",))
        if glitch_node is not None:
            _set(cam, "SyncInSelector", "SyncIn1")
            _, glitch_ns = _number(cam, "SyncInGlitchFilter", 0, exact=True)
            info["sync_in_glitch_filter_ns"] = glitch_ns
        _set(cam, "TriggerSelector", "AcquisitionStart")
        _set(cam, "TriggerSource", "Line1")
        _set(cam, "TriggerActivation", "RisingEdge")
        trigger_delays["AcquisitionStart"] = _zero_trigger_delay(cam, "AcquisitionStart")
        _set(cam, "TriggerMode", "On")
        info.update({"pixel_format": actual_format, "supported_pixel_formats": list(supported),
                     "configuration_stage": "configured",
                     "exposure_node": exp_node, "exposure_us": float(exposure),
                     "gain_node": gain_node, "gain_db": float(gain),
                     "fps_node": fps_node, "fps": float(actual_fps),
                     "requested_fps": self.fps,
                     "fps_error_ppm": (float(actual_fps) / self.fps - 1) * 1e6,
                     "fps_relative_tolerance": FPS_REL_TOL,
                     "trigger_delays": trigger_delays,
                     "width": width, "height": height, "payload_bytes": payload,
                     "stream_bytes_per_second": int(actual_bandwidth),
                     "trigger_selector": "AcquisitionStart", "trigger_source": "Line1",
                     "trigger_activation": "RisingEdge", "frame_start_mode": "Off (internal FixedRate)",
                     "frame_count": self.frame_count, "firmware": _read(cam, "DeviceFirmwareVersion"),
                     "timestamp_tick_hz": _read(cam, "GevTimestampTickFrequency"),
                     "timestamp_definition": "camera-local ticks; camera clocks are not synchronized",
                     "stored_intensity": ("native Mono12Packed" if self.native_packed_shape is not None
                                          else "uint8 0..255" if actual_format == "Mono8" else "uint16 LSB 0..4095")})
        return info

    def _handler(self, role):
        def on_frame(cam, stream, frame):
            if self._stopping.is_set():
                return
            try:
                status = frame.get_status()
                if status != self._sdk.FrameStatus.Complete:
                    raise CameraError(f"{role}: frame {frame.get_id()} status {_name(status)}")
                configured = self._info["cameras"][role]
                expected_shape = (configured["height"], configured["width"])
                dimensions = {}
                if self.native_packed_shape is not None:
                    pixels = copy_mono12_packed_frame(frame, stream.binding.frame_handle(frame), expected_shape)
                    fmt, bit_depth = "Mono12Packed", 12
                    dimensions = {"width": expected_shape[1], "height": expected_shape[0]}
                else:
                    pixels, fmt, bit_depth = copy_mono_frame(frame, self._sdk)
                    if fmt != configured["pixel_format"] or pixels.shape != expected_shape:
                        raise CameraError(f"{role}: received format/shape {fmt}/{pixels.shape} differs from configured "
                                          f"{configured['pixel_format']}/{expected_shape}")
                frame_id, timestamp = frame.get_id(), frame.get_timestamp()
                if (isinstance(frame_id, bool) or not isinstance(frame_id, (int, np.integer))
                        or frame_id < 1):
                    raise CameraError(f"{role}: invalid/unavailable frame ID {frame_id!r}")
                with self._lock:
                    index = self._counts[role]
                    if index >= self.frame_count:
                        raise CameraError(f"{role}: received more than {self.frame_count} frames")
                    previous = self._last_ids.get(role)
                    if previous is not None and frame_id is not None:
                        # Legacy GigE BlockID wraps 65535 -> 1, never zero.
                        if frame_id != previous + 1 and not (previous == 65535 and frame_id == 1):
                            raise CameraError(f"{role}: frame ID gap/reorder: {previous} -> {frame_id}")
                    previous_ts = self._last_timestamps.get(role)
                    if previous_ts is not None and timestamp is not None and timestamp <= previous_ts:
                        raise CameraError(f"{role}: non-increasing camera timestamp")
                    self._last_ids[role], self._last_timestamps[role] = frame_id, timestamp
                    self._counts[role] += 1
                self._queue.put_nowait({"role": role, "image": pixels, "index": index,
                                        "frame_id": frame_id, "timestamp": timestamp,
                                        "status": "Complete", "pixel_format": fmt,
                                        "bit_depth": bit_depth, "received_monotonic": time.monotonic(),
                                        "timestamp_tick_hz": self._info["cameras"][role]["timestamp_tick_hz"],
                                        **dimensions})
            except queue.Full:
                self._error("Capture queue is full; no frames are silently dropped. "
                            "Reduce FPS or use faster storage.")
            except Exception as exc:
                self._error(f"{role}: {exc}")
            finally:
                if not self._stopping.is_set() and not self._fatal.is_set():
                    try:
                        stream.queue_frame(frame)
                    except Exception as exc:
                        self._error(f"{role}: cannot requeue SDK buffer: {exc}")
        return on_frame

    def _watch_errors(self):
        while not self._stopping.is_set():
            if self._fatal.wait(0.05):
                self.stop()
                return

    def arm(self, quiet_seconds=0.25):
        if self._stack is None:
            raise CameraError("Open MantaPair in a with block before arming")
        if self._armed_once:
            raise CameraError("This pair has already been armed; create a new pair for each acquisition")
        self._armed_once = True
        try:
            for role, cam in self._cameras:
                diagnostics = self._info['cameras'][role]['capture_transport'] = {}
                capture = CaptureOnlyStream(cam, self._sdk, self._handler(role),
                                            self._error, diagnostics)
                # Register first so partial native preparation is cleaned up.
                self._started.append((role, capture))
                capture.start(buffer_count=16)
                # Host buffers are ready. No CAMERA AcquisitionStart command
                # has been sent: only the physical Line1 edge may start images.
                mode = _read(cam, "AcquisitionMode")
                count = _read(cam, "AcquisitionFrameCount")
                if mode != "MultiFrame" or count != self.frame_count:
                    raise CameraError(
                        f"{role}: acquisition changed after stream start: "
                        f"mode={mode!r}, count={count!r}; expected MultiFrame/{self.frame_count}"
                    )
                gate = {name: _read(cam, name) for name in
                        ("TriggerSelector", "TriggerMode", "TriggerSource", "TriggerActivation")}
                expected_gate = dict(TriggerSelector="AcquisitionStart", TriggerMode="On",
                                     TriggerSource="Line1", TriggerActivation="RisingEdge")
                if gate != expected_gate:
                    raise CameraError(f"{role}: trigger gate changed after stream start: {gate}")
                self._info["cameras"][role]["post_start_mode"] = mode
                self._info["cameras"][role]["post_start_frame_count"] = count
                self._info["cameras"][role]["post_start_trigger_gate"] = gate
            # The first frame would arrive asynchronously after exposure/readout;
            # an immediate empty-queue check cannot verify a hardware start gate.
            maximum_exposure_s = max(item["exposure_us"] for item in self._info["cameras"].values()) / 1e6
            gate_check_seconds = max(float(quiet_seconds), 0.250, maximum_exposure_s + 0.050)
            deadline = time.monotonic() + gate_check_seconds
            while True:
                self.verify_waiting_for_trigger()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._fatal.wait(min(remaining, 0.010))
            self._info["pretrigger_quiet_check_seconds"] = gate_check_seconds
            self._armed = True
            self._monitor = threading.Thread(target=self._watch_errors,
                                             name="Manta-pair-watchdog", daemon=True)
            self._monitor.start()
        except Exception:
            self.stop()
            raise

    def get(self, timeout: float = 1.0):
        self.check_errors()
        try:
            result = self._queue.get(timeout=timeout)
        except queue.Empty:
            self.check_errors()
            raise
        # Once dequeued, this complete owned frame must reach the writer. A
        # concurrent SDK failure is reported on the next health check; raising
        # here would discard this frame and create a hole in partial data.
        return result

    def stop(self):
        # The watchdog and consumer may stop concurrently. Never stop from callbacks.
        with self._stop_lock:
            self._stopping.set()
            self._armed = False
            while self._started:
                role, cam = self._started.pop()
                try:
                    cam.stop()
                except Exception as exc:
                    self._error(f"{role}: capture-only cleanup failed: {exc}")
        monitor = self._monitor
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=3.0)

    def drain_pending(self):
        """Yield already validated, owned frames after stop, even after failure.

        These remain partial/unverified data. No new SDK work, waiting, or
        replacement of missing frames is performed here.
        """
        if not self._stopping.is_set():
            raise CameraError("Stop acquisition before draining partial frames")
        while True:
            try:
                yield self._queue.get_nowait()
            except queue.Empty:
                return

    def __exit__(self, exc_type, exc_value, traceback):
        self.stop()
        if self._stack is not None:
            stack, self._stack = self._stack, None
            stack.close()
        return False
