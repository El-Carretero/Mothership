# Mothership — Local GUI

**2026-12-10:** This `main` branch is the local Windows desktop edition. The
classic Windows 95/98 console uses beveled controls, inset image panels and
DOS-style pressure/flow displays. The GUI redesign changes presentation only.
The control engine, experiment sequence and device drivers are retained.

| Edition | Branch | Start |
|---|---|---|
| Local desktop GUI | [`main`](https://github.com/El-Carretero/Mothership/tree/main) | `install.bat`, then `run_demo.bat` |
| EPICS server and browser UI | [`epics-server`](https://github.com/El-Carretero/Mothership/tree/epics-server) | See that branch's README |

Use separate checkouts and Python environments for the two editions. Existing
PC01 services and local device settings are not changed by checking out a branch.
The server branch includes the shared desktop sources for reuse, but its normal
entry point is `python -m epics_server` and its screen is `control_ui`.

`run_demo.bat` opens simulated devices for GUI review. `run.bat` is the existing
hardware-capable desktop entry point; launching it does not automatically enable
flow, trigger the DG645 or start camera capture.

The screenshots farther below show the earlier visual theme. The current GUI is
the classic console described above; device behavior and version remain 1.1.0.

**2026-11-17 / 1.1.0:** GUI error notifications and plot-lock waits corrected; all four storage and code-structure optimizations implemented. **230 tests passed, 13 SDK-dependent skips**; five repeated GUI suites passed. This release was validated with demo/mock devices. [Changes, reproductions and validation scope (한국어)](docs/RELEASE_1.1.0_KO.md).

For a standalone live CPT pressure display, run `run_cpt_monitor.bat`. It refreshes
the enabled CPT channels every 100 ms, marks stale values unavailable, and reuses
the existing CPT initialization/parser with the operator-selected `79 00 = zero`
interpretation. It never opens NEX/MFC, DG or camera devices. Close this display
before using CPTs in the integrated application; both share the laboratory lock.

Integrated gas control and dual-interferometry acquisition for the xLaPPLAs laboratory.

This repository contains **Gas Interferometry Control v1.1.0**, combining **MFCPT 2.2.0** and **DG645 Manta Dual Acquisition 1.1.0** in one Qt application.

## Capabilities

- CPT pressure monitoring and NEX1200 flow control for up to three channels.
- Manual flow control, automatic pressure control, and pressure–flow calibration scans.
- DG645 timing and dual Allied Vision Manta acquisition for Nomarski and Mach–Zehnder interferometry.
- Raw-image storage, phase reconstruction, and neutral-argon density analysis.
- SQLite pressure/flow recording, history inspection, CSV and figure export.
- Experiment-linked pressure/flow CSV, a common status display, and coordinated stop/cleanup.

## Quick start — Windows

Use 64-bit Python **3.11–3.13**. Clone the repository or download and extract its ZIP, then run:

```bat
install.bat
run_demo.bat
```

For real equipment, run `run.bat`. Camera operation requires the matching **Vimba X SDK and VmbPy 1.2.3**. The SDK is optional for demo mode.

```bat
install.bat --wheel "C:\path\to\SDK-provided-vmbpy-wheel.whl"
```

Existing MFCPT settings, maps, and sessions remain under `%LOCALAPPDATA%\MFCPT\laboratory`; demo data uses the separate `demo` directory. Neither connecting nor launching the application automatically enables flow output.

**Pressure/flow output and camera capture are started independently.** Stop All requests MFC shutdown and acquisition cancellation. It cannot cancel a DG645 pulse already scheduled by the instrument. Experiment-linked CSV timestamps are PC observation times, not hardware-synchronized exposure timestamps.

## Documentation

- [한국어 설치·사용 설명](README_KO.md)
- [Validation results and limitations](VALIDATION.md)
- [2026-11-15 real-hardware tests and unresolved items (한국어)](docs/HARDWARE_TEST_20261115_KO.md)
- [DG645 / Manta operation and analysis](docs/Acquisition_1.0.7_KO.md)
- [MFCPT device and control details](docs/MFCPT_2.1.1_KO.txt)

The v1.0.1 **two-valve** wiring profile routes AB to Valve1, CD to Valve2, EF to Manta1 and GH to Manta2. Existing configurations retain the legacy profile; select the profile matching the physical cabling. Valve2 timing and voltage are independent.
New configurations require entering the DG645 address; existing saved addresses are preserved.

## Verification

```bat
Run_Tests.bat
```

On 2026-11-15, v1.0.1 passed **218 regression tests with no skips** on the installed PC. Real DG645/two-Manta capture and cancellation also passed. Pressure validity, zero-flow confirmation and real-image phase/density analysis remain unresolved; see the hardware report above.

The initial integration passed **190 checks**, with **18 skipped** because of missing Vimba dependencies or restricted localhost networking in the validation environment. Physical instruments were not used. The included demo smoke test covers simultaneous flow control, capture, phase/density analysis, history/export, stop confirmation, and shutdown.

## Source layout

| Path | Purpose |
|---|---|
| `app.py` | Integrated application entry point |
| `integrated/` | Qt pressure interface, common window, experiment telemetry |
| `app_core.py` | MFCPT control and recording engine |
| `legacy_ui.py` | Optional legacy Tk interface |
| `shared_io.py`, `qt_helpers.py`, `version.py` | Shared file replacement, nonblocking notices and release versions |
| `dualcam/` | DG645 communication, Manta acquisition, analysis and storage |
| `tests_mfcpt/`, `tests_dualcam/`, `tests_integrated/` | Regression and integration checks |
| `tools/` | Installation and offline validation utilities |

## Screens

![Pressure and flow control](docs/pressure_view.png)

![Dual-camera acquisition and analysis](docs/acquisition_view.png)

## Pressure-controlled Temporal scan

`run_sequence.bat` prints the scan plan. The pressure preparation uses the registered Mothership flow maps and both CPT readings. Temporal acquisition stores the cameras' native Mono12Packed payloads for each delay and retains the complete raw stream. Use the separate offline analysis command when the data are ready to process. See the [sequence and storage instructions](docs/Temporal_Sequence_KO.md).
