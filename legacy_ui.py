"""Optional Tk interface; the shared engine remains independent of GUI frameworks."""
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
import time
from app_core import (ChannelConfig, TrendFigure, VERSION, ValidationError, clamp,
    diagnostics_archive, display_number, export_recording, history_info,
    history_inspect, history_plot, history_view_range, map_figure, number,
    plot_locked, range_config, serial_ports)


def run_gui(engine):
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog, font as tkfont
    from concurrent.futures import ThreadPoolExecutor
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg as BaseTkCanvas

    class FigureCanvasTkAgg(BaseTkCanvas):
        @plot_locked
        def draw(self): return super().draw()

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title(f"MFCPT {VERSION}" + ("  |  SIMULATION" if engine.demo else "  |  Laboratory control"))
            self.geometry("1280x850"); self.minsize(1050, 730)
            self.configure(bg="#edf1f5")
            self.engine = engine; self.current = 1; self.pending = []
            self.start_generation = {i: 0 for i in (1, 2, 3)}
            self.closing = False; self.paused_end = None; self.last_plot = 0.; self.cards = {}
            self.paused_rows = None
            self.digit_font = tkfont.Font(family="Consolas", size=23, weight="bold")
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="History/export")
            self.jobs = []; self.last_log = None; self.status_until = 0.
            self.style = ttk.Style(self)
            if "clam" in self.style.theme_names(): self.style.theme_use("clam")
            self.style.configure("TFrame", background="#edf1f5")
            self.style.configure("TLabel", background="#edf1f5", font=("Segoe UI", 10))
            self.style.configure("TButton", padding=(10, 6), font=("Segoe UI", 10))
            self.style.configure("TNotebook", background="#edf1f5")
            self.status = tk.StringVar(value="Connect sets flow to zero and OFF, then verifies measurements. Start enables output.")
            self._build()
            self.select_channel(1)
            self.protocol("WM_DELETE_WINDOW", self.on_close)
            self.after(100, self.poll)

        def _build(self):
            header = ttk.Frame(self); header.pack(fill="x", padx=16, pady=(12, 6))
            ttk.Label(header, text="MFCPT", font=("Segoe UI", 20, "bold")).pack(side="left")
            ttk.Label(header, text="  PRESSURE / FLOW" + ("  •  SIMULATED DATA" if engine.demo else ""), foreground="#526376").pack(side="left")
            ttk.Button(header, text="STOP ALL", command=lambda: self.send("stop_all")).pack(side="right")
            ttk.Button(header, text="Diagnostics", command=self.diagnostics).pack(side="right", padx=5)
            ttk.Button(header, text="Open recording", command=self.open_history).pack(side="right", padx=5)
            cardrow = ttk.Frame(self); cardrow.pack(fill="x", padx=16, pady=6)
            for idx in (1, 2, 3):
                cardrow.columnconfigure(idx - 1, weight=1, uniform="channel")
                card = tk.Frame(cardrow, bg="white", highlightbackground="#ccd5df", highlightthickness=1, padx=12, pady=10)
                card.grid(row=0, column=idx - 1, sticky="nsew", padx=(0, 8) if idx < 3 else 0)
                title = tk.Label(card, text=f"CH{idx}", bg="white", fg="#233346", font=("Segoe UI", 12, "bold"), anchor="w")
                title.grid(row=0, column=0, columnspan=3, sticky="w")
                labels = []
                for col, (caption, color) in enumerate((("PRESSURE · mbar", "#17649a"), ("ACTUAL FLOW", "#087f71"), ("SETPOINT · ACK", "#556274"))):
                    card.columnconfigure(col, weight=1)
                    tk.Label(card, text=caption, bg="white", fg="#687789", font=("Segoe UI", 8)).grid(row=1, column=col, sticky="w", pady=(8, 0))
                    label = tk.Label(card, text="—", bg="white", fg=color, font=self.digit_font, width=1, anchor="w")
                    label.grid(row=2, column=col, sticky="ew", padx=(0, 8)); labels.append(label)
                state = tk.Label(card, text="DISCONNECTED", bg="white", fg="#687789", font=("Segoe UI", 9), anchor="w")
                state.grid(row=3, column=0, columnspan=3, sticky="w", pady=(5, 0))
                age = tk.Label(card, text="", bg="white", fg="#687789", font=("Segoe UI", 8), anchor="w")
                age.grid(row=4, column=0, columnspan=3, sticky="w")
                self.cards[idx] = (title, labels, state, age, card)
                for widget in [card, title, state, age] + labels:
                    widget.bind("<Button-1>", lambda e, i=idx: self.select_channel(i))
            body = ttk.Frame(self); body.pack(fill="both", expand=True, padx=16, pady=(6, 8))
            left_shell = ttk.Frame(body, width=290); left_shell.pack(side="left", fill="y", padx=(0, 14)); left_shell.pack_propagate(False)
            left_canvas = tk.Canvas(left_shell, bg="#edf1f5", highlightthickness=0, width=270)
            left_scroll = ttk.Scrollbar(left_shell, orient="vertical", command=left_canvas.yview)
            left_scroll.pack(side="right", fill="y"); left_canvas.pack(side="left", fill="both", expand=True)
            left_canvas.configure(yscrollcommand=left_scroll.set)
            left = ttk.Frame(left_canvas)
            left_window = left_canvas.create_window((0, 0), window=left, anchor="nw")
            left.bind("<Configure>", lambda e: left_canvas.configure(scrollregion=left_canvas.bbox("all")))
            left_canvas.bind("<Configure>", lambda e: left_canvas.itemconfigure(left_window, width=e.width))
            right = ttk.Frame(body); right.pack(side="left", fill="both", expand=True)
            picker = ttk.Frame(left); picker.pack(fill="x", pady=(0, 6))
            self.chvar = tk.IntVar(value=1)
            for i in (1, 2, 3):
                ttk.Radiobutton(picker, text=f"CH{i}", variable=self.chvar, value=i, command=lambda: self.select_channel(self.chvar.get())).pack(side="left", padx=5)
            ttk.Button(left, text="Device / control settings", command=self.settings).pack(fill="x", pady=3)
            connection = ttk.Frame(left); connection.pack(fill="x", pady=3)
            ttk.Button(connection, text="Connect", command=lambda: self.send("connect", self.current)).pack(side="left", expand=True, fill="x")
            ttk.Button(connection, text="Disconnect", command=lambda: self.send("disconnect", self.current)).pack(side="left", expand=True, fill="x", padx=(4, 0))
            ttk.Label(left, text="Connect initializes 0 / OFF and verifies fresh pressure and zero flow.",
                      foreground="#687789", wraplength=265).pack(fill="x", pady=(3, 0))
            ttk.Separator(left).pack(fill="x", pady=10)
            ttk.Label(left, text="CONTROL", font=("Segoe UI", 10, "bold")).pack(anchor="w")
            self.mode = tk.StringVar(value="MANUAL")
            ttk.Combobox(left, textvariable=self.mode, values=("MANUAL", "AUTO"), state="readonly").pack(fill="x", pady=5)
            self.target = tk.StringVar(value="150"); self.manual = tk.StringVar(value="0")
            for label, var in (("Target pressure (mbar)", self.target), ("Manual flow (device unit)", self.manual)):
                field_label = ttk.Label(left, text=label); field_label.pack(anchor="w", pady=(5, 2))
                if var is self.manual: self.manual_label = field_label
                entry = ttk.Entry(left, textvariable=var, font=("Consolas", 13)); entry.pack(fill="x")
                entry.bind("<Return>", lambda e: self.apply())
            ttk.Button(left, text="Apply settings", command=self.apply).pack(fill="x", pady=(8, 3))
            ttk.Label(left, text="Edited values take effect on Apply or Enter.", foreground="#687789", wraplength=265).pack(fill="x")
            ttk.Button(left, text="START OUTPUT", command=lambda: self.apply(start=True)).pack(fill="x", pady=3)
            ttk.Button(left, text="STOP OUTPUT", command=lambda: self.send("stop", self.current)).pack(fill="x", pady=3)
            ttk.Button(left, text="Clear fault / verify stop", command=lambda: self.send("clear_fault", self.current)).pack(fill="x", pady=3)
            ttk.Button(left, text="AutoScan pressure–flow map", command=self.start_scan).pack(fill="x", pady=(8, 3))
            ttk.Button(left, text="View pressure–flow map", command=self.show_map).pack(fill="x", pady=3)
            self.detail = tk.StringVar(value="")
            ttk.Label(left, textvariable=self.detail, wraplength=265, justify="left", foreground="#425669").pack(fill="x", pady=10)
            if engine.demo:
                self.fault = tk.StringVar(value="")
                ttk.Label(left, text="Simulation fault").pack(anchor="w")
                ttk.Combobox(left, textvariable=self.fault, values=("", "pressure loss", "MFC timeout", "bad reply", "high pressure"), state="readonly").pack(fill="x")
                ttk.Button(left, text="Inject / clear", command=lambda: self.send("demo_fault", self.current, kind=self.fault.get())).pack(fill="x", pady=4)
            graphbar = ttk.Frame(right); graphbar.pack(fill="x", pady=(0, 5))
            ttk.Label(graphbar, text="Time window").pack(side="left")
            self.window = tk.StringVar(value="60 s")
            ttk.Combobox(graphbar, textvariable=self.window, values=("20 s", "60 s", "300 s", "900 s", "1800 s"), width=8, state="readonly").pack(side="left", padx=6)
            self.pause_button = ttk.Button(graphbar, text="Pause graph", command=self.pause); self.pause_button.pack(side="left")
            self.auto_y = tk.BooleanVar(value=True)
            ttk.Checkbutton(graphbar, text="Auto Y", variable=self.auto_y).pack(side="left", padx=8)
            ttk.Button(graphbar, text="Export view", command=self.export_live).pack(side="right")
            self.chart = TrendFigure()
            self.canvas = FigureCanvasTkAgg(self.chart.figure, master=right)
            self.canvas.get_tk_widget().pack(fill="both", expand=True)
            self.graph_note = ttk.Label(right, text="Fixed time width · right edge = now. Graph pause keeps the digits live.", foreground="#687789", wraplength=650)
            self.graph_note.pack(fill="x", pady=(4, 0))
            right.bind("<Configure>", lambda e: self.graph_note.configure(wraplength=max(300, e.width - 8)))
            self.logtext = tk.Text(self, height=4, state="disabled", font=("Consolas", 9), bg="#f7f9fb", fg="#425669", relief="flat")
            self.logtext.pack(fill="x", padx=16, pady=(0, 4))
            ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w", padding=5).pack(fill="x")

        def select_channel(self, idx):
            self.current = idx; self.chvar.set(idx); self.chart.reset_limits()
            view = engine.snapshot().get(idx)
            if view:
                self.mode.set(view["mode"]); self.target.set(f"{view['configured_target']:g}"); self.manual.set(f"{view['manual']:g}")
            else:
                cfg = engine.configs[idx - 1]
                self.mode.set("MANUAL"); self.target.set("150"); self.manual.set("0")
            self.manual_label.configure(text=f"Manual flow ({engine.configs[idx - 1].flow_unit})")

        def send(self, action, channel=None, on_success=None, **payload):
            if action == "stop_all":
                for idx in self.start_generation: self.start_generation[idx] += 1
            elif action in ("stop", "disconnect") and channel in self.start_generation:
                self.start_generation[channel] += 1
            future = engine.request(action, channel, **payload)
            self.pending.append((future, on_success))

        def apply(self, start=False):
            idx = self.current
            self.start_generation[idx] += 1
            generation = self.start_generation[idx]
            def start_if_current():
                if not self.closing and self.start_generation[idx] == generation:
                    self.send("start", idx)
            self.send("apply", idx, mode=self.mode.get(), target=self.target.get(), manual=self.manual.get(),
                      on_success=start_if_current if start else None)

        def start_scan(self):
            cfg = engine.configs[self.current - 1]
            if messagebox.askokcancel("AutoScan", f"CH{self.current}: sweep {cfg.scan_min_flow:g} to {cfg.scan_max_flow:g} {cfg.flow_unit}\n"
                    f"Step {cfg.scan_step:g}; stop at {cfg.scan_max_pressure:g} mbar.\n"
                    "Output is stopped after completion or failure. Start control explicitly afterwards.", parent=self):
                self.send("scan", self.current)

        def show_map(self):
            view = engine.snapshot().get(self.current, {})
            if not view.get("map_points"):
                messagebox.showinfo("Pressure–flow map", "No validated map is available for this setup.", parent=self); return
            win = tk.Toplevel(self); win.title(f"CH{self.current} pressure–flow map"); win.geometry("720x530")
            ttk.Label(win, text=f"Source: {view['map_source']}", padding=10).pack(fill="x")
            canvas = FigureCanvasTkAgg(map_figure(view["map_points"], view["flow_unit"], view["pressure_label"]), master=win)
            canvas.get_tk_widget().pack(fill="both", expand=True); canvas.draw_idle(); win.map_canvas = canvas

        def pause(self):
            self.paused_end = time.time() if self.paused_end is None else None
            self.paused_rows = ({i: engine.plot_rows(i, self.paused_end - 1800, self.paused_end)
                                 for i in (1, 2, 3)} if self.paused_end is not None else None)
            self.pause_button.configure(text="Resume live" if self.paused_end else "Pause graph")
            self.last_plot = 0.

        def job(self, func, success): self.jobs.append((self.pool.submit(func), success))

        def export_live(self):
            directory = filedialog.askdirectory(title="Export CSV and figures", parent=self)
            if not directory: return
            end = self.paused_end or time.time(); start = end - float(self.window.get().split()[0]); channel = self.current
            self.status.set("Exporting recording and figures…")
            self.job(lambda: export_recording(engine.store.db_path, directory, channel, start, end),
                     lambda paths: self.status.set(f"Exported {len(paths)} files to {directory}"))

        def diagnostics(self):
            path = filedialog.asksaveasfilename(title="Save diagnostics", initialfile="MFCPT_diagnostics.zip", defaultextension=".zip", filetypes=[("ZIP", "*.zip")], parent=self)
            if path:
                views = engine.snapshot()
                self.job(lambda: diagnostics_archive(engine.store, engine.root, path, views), lambda p: self.status.set(f"Saved diagnostics: {p}"))

        def settings(self):
            idx = self.current; cfg = replace(engine.configs[idx - 1])
            win = tk.Toplevel(self); win.title(f"CH{idx} settings"); win.geometry("760x730"); win.minsize(590, 450)
            notebook = ttk.Notebook(win); notebook.pack(fill="both", expand=True, padx=12, pady=12)
            inventory = serial_ports(); ports = [p["port"] for p in inventory]
            variables = {}
            pages = [
                ("Devices", [("enabled", "Enable channel"), ("name", "Channel name"), ("cpt_port", "CPT port"), ("nex_port", "NEX port"),
                    ("mfc_channel", "MFC channel (1–8)"), ("flow_unit", "Flow unit from instrument"), ("flow_max", "Full-scale flow"),
                    ("setup_tag", "Gas / plumbing / pump setup ID"), ("high_pressure_limit", "Pressure trip limit (mbar)"),
                    ("stale_seconds", "Pressure timeout (s)"), ("poll_interval", "Flow read interval (s)"), ("slew_per_second", "Maximum output ramp (flow unit/s)"),
                    ("flow_response_timeout", "Flow tracking timeout (s)")]),
                ("Control / Scan", [("kp", "PI Kp multiplier"), ("ki", "PI Ki multiplier"), ("deadband", "Deadband (mbar)"),
                    ("filter_tau", "Pressure filter time constant (s)"), ("trim_limit", "Maximum PI trim (flow unit)"),
                    ("lock_error", "Freeze band ± (mbar; chart shading)"), ("release_error", "Release error (mbar)"),
                    ("flow_tolerance", "Allowed flow tracking error"), ("zero_tolerance", "Zero-flow tolerance"),
                    ("scan_min_flow", "Scan minimum flow"), ("scan_step", "Scan flow step"), ("scan_max_flow", "Scan maximum flow"), ("scan_max_pressure", "Scan maximum pressure"),
                    ("scan_dwell", "Minimum dwell (s)"), ("scan_timeout", "Point timeout (s)"),
                    ("scan_window", "Stability observation window (s)"), ("scan_hold", "Stable hold duration (s)"),
                    ("scan_std", "Maximum scan standard deviation (mbar)"), ("scan_slope", "Maximum scan drift (mbar/s)"),
                    ("scan_mean_delta", "Maximum scan mean change (mbar)")]),
                ("Protocol / Calibration", [("nex_baud", "NEX baud"), ("terminator", "NEX terminator CR / CRLF"),
                    ("serial_timeout", "NEX response timeout (s)"), ("ack_pattern", "Full-match success response regex"),
                    ("flow_pattern", "Optional flow regex, named value group"), ("cpt_a", "CPT count scale A"), ("cpt_b", "CPT offset B"),
                    ("pressure_reference", "CPT pressure reference (mbar)"), ("pressure_min", "Valid minimum pressure"),
                    ("pressure_max", "Valid maximum pressure"), ("pressure_label", "Pressure basis / calibration description")])]
            if hasattr(cfg, "cpt_zero_status_is_measurement"):
                pages[-1][1].append(("cpt_zero_status_is_measurement", "Verified zero-status frame is a measurement"))
            for title, fields in pages:
                shell = ttk.Frame(notebook); notebook.add(shell, text=title)
                canvas = tk.Canvas(shell, bg="#edf1f5", highlightthickness=0)
                scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
                scrollbar.pack(side="right", fill="y"); canvas.pack(side="left", fill="both", expand=True)
                canvas.configure(yscrollcommand=scrollbar.set)
                page = ttk.Frame(canvas, padding=12); page.columnconfigure(1, weight=1)
                page_window = canvas.create_window((0, 0), window=page, anchor="nw")
                page.bind("<Configure>", lambda e, c=canvas: c.configure(scrollregion=c.bbox("all")))
                canvas.bind("<Configure>", lambda e, c=canvas, w=page_window: c.itemconfigure(w, width=e.width))
                for row, (key, label) in enumerate(fields):
                    ttk.Label(page, text=label, wraplength=270).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=6)
                    if isinstance(getattr(cfg, key), bool):
                        var = tk.BooleanVar(value=getattr(cfg, key)); ttk.Checkbutton(page, variable=var).grid(row=row, column=1, sticky="w")
                    else:
                        var = tk.StringVar(value=str(getattr(cfg, key)))
                        if key in ("cpt_port", "nex_port"):
                            ttk.Combobox(page, textvariable=var, values=ports, width=38).grid(row=row, column=1, sticky="ew")
                        else: ttk.Entry(page, textvariable=var, width=38).grid(row=row, column=1, sticky="ew")
                    variables[key] = var
                if title == "Protocol / Calibration":
                    ttk.Label(page, text="CPT conversion is inherited from v1.4; checksum and pressure basis need hardware verification.\n"
                        "NEX default: numeric RF response and OK for SS/SF, per manufacturer manual.\n"
                        "Unknown replies stop output. Change patterns only for a verified firmware variant.\n"
                        "Enable a zero-status frame only after confirming its meaning with the physical gauge.",
                        wraplength=520, foreground="#785a2c").grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=12)
                if title == "Devices":
                    text = "\n".join(f"{p['port']} | {p['description']} | USB serial {p['serial'] or '(none)'}" for p in inventory)
                    ttk.Label(page, text=text or "No serial adapters detected (DEMO does not require adapters).", wraplength=520, foreground="#687789").grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=12)
                # Per-widget binding keeps wheel scrolling inside this settings tab.
                def wheel(event, c=canvas):
                    if event.delta: c.yview_scroll(-1 if event.delta > 0 else 1, "units")
                canvas.bind("<MouseWheel>", wheel)
                for child in page.winfo_children(): child.bind("<MouseWheel>", wheel)
            def save():
                try:
                    values = asdict(cfg)
                    for key, var in variables.items():
                        old = values[key]
                        if isinstance(old, bool): values[key] = bool(var.get())
                        elif isinstance(old, int):
                            v = number(var.get(), name=key)
                            if int(v) != v: raise ValidationError(f"{key} must be an integer")
                            values[key] = int(v)
                        elif isinstance(old, float): values[key] = number(var.get(), name=key)
                        else: values[key] = var.get().strip()
                    for kind in ("cpt", "nex"):
                        if values[f"{kind}_port"] != getattr(cfg, f"{kind}_port"):
                            values[f"{kind}_serial"] = ""; values[f"{kind}_location"] = ""
                        matches = [p for p in inventory if p["port"].upper() == values[f"{kind}_port"].upper()]
                        if len(matches) == 1:
                            values[f"{kind}_serial"] = matches[0]["serial"]; values[f"{kind}_location"] = matches[0]["location"]
                    updated = ChannelConfig(**values).validate()
                    self.send("config", idx, config=updated, on_success=win.destroy)
                except Exception as e: messagebox.showerror("Invalid setting", str(e), parent=win)
            ttk.Label(win, text="Device changes require Disconnect. Apply operational target/flow from the main screen.", padding=6).pack(fill="x")
            ttk.Button(win, text="Save settings", command=save).pack(pady=(0, 12))

        def open_history(self):
            path = filedialog.askopenfilename(title="Open current or previous recording", initialdir=engine.root / "sessions",
                filetypes=[("SQLite database", "*.sqlite *.db"), ("All files", "*")], parent=self)
            if not path: return
            self.job(lambda: history_info(path), lambda info: HistoryWindow(self, path, info))

        def poll(self):
            for item in self.pending[:]:
                future, success = item
                if future.done():
                    self.pending.remove(item)
                    try:
                        future.result()
                        if success: success()
                    except Exception as e:
                        self.status.set(str(e)); self.status_until = time.monotonic() + 8
                        if not self.closing: messagebox.showerror("Operation not completed", str(e), parent=self)
            for item in self.jobs[:]:
                future, success = item
                if future.done():
                    self.jobs.remove(item)
                    try:
                        success(future.result()); self.status_until = time.monotonic() + 6
                    except Exception as e:
                        self.status.set(str(e)); self.status_until = time.monotonic() + 8
                        if not self.closing: messagebox.showerror("File operation failed", str(e), parent=self)
            views = engine.snapshot()
            for idx, view in views.items():
                title, labels, state, age, card = self.cards[idx]
                title.configure(text=f"{view['name']}  ·  {view['flow_unit']}")
                for label, key in zip(labels, ("pressure", "flow_actual", "flow_acknowledged")):
                    digits = display_number(view[key])
                    available = max(55, (card.winfo_width() - 32) / 3 - 8)
                    size = max(11, min(23, int(23 * available / max(1, self.digit_font.measure(digits)))))
                    label.configure(text=digits, font=("Consolas", size, "bold"))
                color = "#b23b31" if view["state"] in ("FAULT", "STOPPING") else "#087f71" if view["state"] in ("RUNNING", "SCANNING") else "#687789"
                state.configure(text=view["state"], fg=color)
                a = view["pressure_age"]
                stale = a is not None and view["pressure"] is None
                flow_stale = view["flow_age"] is not None and view["flow_actual"] is None
                pressure_age = (f"P stale {a:.1f} s · last {display_number(view['last_pressure'])} mbar" if stale
                                else f"P age {a:.2f} s" if a is not None else "P: no measurement")
                flow_age = (f"F stale {view['flow_age']:.1f} s" if flow_stale
                            else f"F age {view['flow_age']:.2f} s" if view["flow_age"] is not None else "F: no measurement")
                age.configure(text=f"{pressure_age}\n{flow_age} · ACK = accepted command, not measured flow",
                    wraplength=max(190, card.winfo_width() - 26), fg="#b23b31" if stale or flow_stale else "#687789")
                card.configure(highlightbackground="#17649a" if idx == self.current else "#ccd5df", highlightthickness=2 if idx == self.current else 1)
            view = views.get(self.current)
            if view:
                def fmt(v, unit=""): return display_number(v) + unit if v is not None else "—"
                maptext = f"{view['map_range'][0]:.2f} to {view['map_range'][1]:.2f} mbar" if view["map_range"] else "No validated map"
                self.detail.set(f"{view['message']}\n\nApplied: {view['mode']}\n"
                    f"Target {view['configured_target']:g} mbar · manual {view['manual']:g}\n"
                    f"Flow request: {fmt(view['flow_requested'])}\n"
                    f"Last sent: {fmt(view['flow_commanded'])}\n"
                    f"Accepted (ACK): {fmt(view['flow_acknowledged'])}\n"
                    f"Error: {fmt(view['pressure_error'], ' mbar')}\n"
                    f"Std (3 s): {fmt(view['pressure_std'], ' mbar')}\n"
                    f"Drift: {fmt(view['pressure_slope'], ' mbar/s')}\n"
                    f"AUTO: {view['auto_state']}\nMap: {maptext}")
                self.manual_label.configure(text=f"Manual flow ({view['flow_unit']})")
                if not self.closing and time.monotonic() >= self.status_until:
                    recording = f"RECORDING ERROR: {engine.store.error}" if engine.store.failed.is_set() else engine.store.directory.name
                    self.status.set(f"CH{self.current}: {view['cpt_status']} | Recording: {recording}")
            now = time.time()
            if now - self.last_plot >= .25 and view:
                end = self.paused_end or now; window = float(self.window.get().split()[0])
                rows = self.paused_rows[self.current] if self.paused_rows is not None else engine.plot_rows(self.current, end - window, end)
                self.chart.update(rows, end, window, view["flow_unit"], autoscale=self.auto_y.get(),
                    target_tolerance=engine.configs[self.current - 1].lock_error, pressure_label=view["pressure_label"])
                self.canvas.draw_idle(); self.last_plot = now
                self.graph_note.configure(text=(f"GRAPH PAUSED at {datetime.fromtimestamp(end).strftime('%H:%M:%S')} · digits above remain live."
                    if self.paused_end is not None else "Fixed time width · right edge = now. Graph pause keeps the digits live.") +
                    "  Shading: target ± freeze band; gaps: missing measurements.")
            events = engine.recent_events()
            new = [x for x in events if self.last_log is None or x[0] > self.last_log]
            if new:
                self.logtext.configure(state="normal")
                for wall, level, source, message in new:
                    self.logtext.insert("end", f"{datetime.fromtimestamp(wall).strftime('%H:%M:%S')} {level:7} {source} {message}\n")
                lines = int(self.logtext.index("end-1c").split(".")[0])
                if lines > 500: self.logtext.delete("1.0", f"{lines - 500}.0")
                self.logtext.see("end"); self.logtext.configure(state="disabled"); self.last_log = new[-1][0]
            if self.closing and engine.closed.is_set() and not self.jobs:
                self.pool.shutdown(wait=False)
                if engine.close_error: messagebox.showwarning("Shutdown status", engine.close_error, parent=self)
                self.destroy(); return
            self.after(100, self.poll)

        def on_close(self):
            if self.closing: return
            if messagebox.askokcancel("Exit", "Stop output, finish recording and exit?", parent=self):
                self.closing = True; self.status.set("Stopping output and finishing recording…")
                engine.request("shutdown")

    class HistoryWindow(tk.Toplevel):
        def __init__(self, parent, path, info):
            super().__init__(parent); self.parent = parent; self.path = path; self.info = info
            self.title("Recorded data — " + Path(path).name); self.geometry("1080x760"); self.minsize(850, 610)
            self.generation = 0; self.plotdata = None; self.range_start = None; self.range_end = None
            self.cursor_generation = 0; self.loading = False; self.load_after = None; self.adjusting_range = False
            if info["start"] is None or info["end"] is None:
                self.destroy(); raise ValidationError("Recording contains no data yet")
            controls = ttk.Frame(self, padding=10); controls.pack(fill="x")
            self.ch = tk.IntVar(value=info["channels"][0]); self.window = tk.StringVar(value="60")
            ttk.Label(controls, text="Channel").pack(side="left")
            channel_box = ttk.Combobox(controls, textvariable=self.ch, values=info["channels"], width=5, state="readonly")
            channel_box.pack(side="left", padx=6); channel_box.bind("<<ComboboxSelected>>", lambda e: self.load())
            ttk.Label(controls, text="Window (s / All)").pack(side="left")
            window_box = ttk.Combobox(controls, textvariable=self.window, values=("20", "60", "300", "900", "1800", "All"), width=8, state="readonly")
            window_box.pack(side="left", padx=6); window_box.bind("<<ComboboxSelected>>", lambda e: self.load())
            ttk.Button(controls, text="◀ Previous", command=lambda: self.move(-1)).pack(side="left", padx=3)
            ttk.Button(controls, text="Next ▶", command=lambda: self.move(1)).pack(side="left", padx=3)
            ttk.Button(controls, text="Export CSV + figures", command=self.export).pack(side="right")
            self.offset = tk.DoubleVar(value=max(0., info["end"] - info["start"] - 60))
            self.slider = ttk.Scale(self, from_=0, to=max(1, info["end"] - info["start"] - 60), variable=self.offset, orient="horizontal")
            self.slider.pack(fill="x", padx=12); self.offset.trace_add("write", self.slide)
            self.label = tk.StringVar(value="Slide to inspect a fixed-width range.")
            ttk.Label(self, textvariable=self.label, padding=(10, 6), wraplength=1000).pack(fill="x")
            self.readout = tk.StringVar(value="Click the graph for exact stored pressure / flow values. Display bins are used only for drawing.")
            ttk.Label(self, textvariable=self.readout, font=("Consolas", 11), padding=(10, 7),
                      wraplength=1000, foreground="#233346").pack(fill="x")
            self.chart = TrendFigure(figsize=(9, 5.5)); self.canvas = FigureCanvasTkAgg(self.chart.figure, master=self)
            self.canvas.get_tk_widget().pack(fill="both", expand=True)
            self.canvas.mpl_connect("button_press_event", self.inspect)
            ttk.Label(self, text="Selected range keeps its time width while scrolling. Choose All only for the full recording overview.",
                      foreground="#687789", padding=(10, 6), wraplength=1000).pack(fill="x")
            self.bind("<Alt-Left>", lambda e: self.move(-1)); self.bind("<Alt-Right>", lambda e: self.move(1))
            self.load()

        def slide(self, *_):
            if self.adjusting_range: return
            if self.load_after is not None: self.after_cancel(self.load_after)
            self.load_after = self.after(220, self.load)

        def move(self, direction):
            if self.window.get() == "All": return
            _, _, maximum = history_view_range(self.info["start"], self.info["end"], self.offset.get(), self.window.get())
            self.adjusting_range = True
            try: self.offset.set(clamp(self.offset.get() + direction * float(self.window.get()), 0., maximum))
            finally: self.adjusting_range = False
            self.load()

        def load(self):
            if self.load_after is not None:
                self.after_cancel(self.load_after); self.load_after = None
            self.generation += 1; generation = self.generation
            self.cursor_generation += 1; self.loading = True
            start, end, maximum = history_view_range(self.info["start"], self.info["end"], self.offset.get(), self.window.get())
            self.adjusting_range = True
            try:
                self.slider.configure(to=max(1., maximum), state="normal" if maximum > 0 else "disabled")
                self.offset.set(start - self.info["start"])
            finally: self.adjusting_range = False
            idx = self.ch.get(); self.chart.set_cursor()
            self.label.set("Loading…")
            self.readout.set("Click the graph for exact stored values in the selected range.")
            def done(data):
                if not self.winfo_exists() or generation != self.generation: return
                self.loading = False
                self.plotdata = data; self.range_start = start; self.range_end = end; self.loaded_ch = idx
                cfg = range_config(data["info"]["metadata"], idx, start, end)
                self.chart.reset_limits(); self.chart.update(data["control"], end, end - start, cfg.get("flow_unit", "device unit"), live=False,
                    pressure_rows=data["pressure"], target_tolerance=cfg.get("lock_error", 0.), pressure_label=cfg.get("pressure_label", "Pressure"))
                self.canvas.draw_idle()
                self.label.set(f"{datetime.fromtimestamp(start).isoformat(timespec='seconds')}  to  {datetime.fromtimestamp(end).isoformat(timespec='seconds')}\n"
                    f"CH{idx} · fixed width {end - start:g} s · display bin {data['bin_seconds']:.3g} s. "
                    "Blue shading = pressure min/max; orange = target freeze band. CSV keeps original samples.")
            self.parent.job(lambda: history_plot(self.path, idx, start, end), done)

        def inspect(self, event):
            if self.loading or self.plotdata is None or event.inaxes not in self.chart.axes or event.xdata is None or event.button != 1: return
            x = clamp(event.xdata, 0., self.range_end - self.range_start); wall = self.range_start + x
            self.chart.set_cursor(x); self.canvas.draw_idle()
            self.cursor_generation += 1; cursor_generation = self.cursor_generation; generation = self.generation
            start, end, idx = self.range_start, self.range_end, self.loaded_ch
            self.readout.set("Reading exact stored samples…")
            def done(data):
                if not self.winfo_exists() or generation != self.generation or cursor_generation != self.cursor_generation: return
                stamp = datetime.fromtimestamp(wall).strftime("%H:%M:%S.%f")[:-3]
                def sampled(key):
                    t = data[key]
                    return "missing" if t is None else datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]
                self.readout.set(f"Cursor {stamp} | P {display_number(data['pressure'])} mbar | "
                    f"Flow {display_number(data['flow_actual'])} {data['flow_unit']} | ACK {display_number(data['flow_acknowledged'])}\n"
                    f"Exact sample times: pressure {sampled('pressure_wall')} · control {sampled('control_wall')} | "
                    f"request {display_number(data['flow_requested'])} · sent {display_number(data['flow_commanded'])}")
            self.parent.job(lambda: history_inspect(self.path, idx, wall, start, end), done)

        def export(self):
            if self.plotdata is None: return
            directory = filedialog.askdirectory(title="Export selected range", parent=self)
            if directory:
                start, end, idx = self.range_start, self.range_end, self.loaded_ch
                self.parent.job(lambda: export_recording(self.path, directory, idx, start, end),
                                lambda paths: self.parent.status.set(f"Exported {len(paths)} files to {directory}"))

    app = App()
    try: app.mainloop()
    finally:
        if not engine.closed.is_set(): engine.shutdown()

