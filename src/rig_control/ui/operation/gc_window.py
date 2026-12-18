"""Live GC status: link, instrument and sequence state, run progress, latest results.

Reads each GC's cached status (never the network), once a second. Values are
stored as the GC gives them; only this display converts (column pressure Pa
to kPa).
"""

from collections.abc import Callable
from datetime import UTC, datetime
import tkinter as tk
from tkinter import ttk

from rig_control.devices.agilent_990_gc.analysis import co_h2_split, concentration_ppm, species_key
from rig_control.devices.agilent_990_gc.driver import CONNECTED, STALE, Agilent990Gc, GcStatus
from rig_control.ui.common.theme_v2 import (
    BOLD_FONT, BORDER_SOFT, ERROR, GOOD_TEXT, HEADING_FONT, MUTED, NOTICE_TEXT, PANEL, SURFACE, TEXT,
)

_CONNECTION_COLOURS = {CONNECTED: GOOD_TEXT, STALE: NOTICE_TEXT}
REFRESH_MS = 1000


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min {seconds % 60:02d} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


def _number(value, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def gc_status_lines(status: GcStatus, now: datetime) -> dict[str, str]:
    """Text for each part of the panel; kept apart from Tk so it can be tested."""
    live = status.live
    lines: dict[str, str] = {}
    read = "never" if status.last_read_at is None else f"{_age((now - status.last_read_at).total_seconds())} ago"
    lines["connection"] = f"{status.connection} ({status.source}); last read {read}"
    if status.connection != CONNECTED and status.last_error:
        lines["connection"] += f"; {status.last_error}"
    lines["state"] = (f"{status.instrument_state_name or '—'}  ·  sequence: {status.sequence_state_name or '—'}")
    running = live.get("running_time_s")
    if running:
        total = status.method_run_time_s
        lines["progress"] = (f"Running: {running} s of {total:g} s" if total else f"Running: {running} s")
    else:
        lines["progress"] = "Not running"
    record = status.latest_confirmed
    if record is None:
        lines["run"] = "No run confirmed since the app started watching."
    else:
        when = record.get("injection_time_pc")
        injected = datetime.fromisoformat(when) if when else None
        since = "" if status.last_confirmed_at is None else (
            f"; confirmed {_age((now - status.last_confirmed_at).total_seconds())} ago")
        offset = record.get("gc_pc_clock_offset_s")
        lines["run"] = (
            f"Run {record.get('run_number')} ({record.get('sample_type_name')})"
            + (f", injected {injected.astimezone():%H:%M:%S}" if injected else "")
            + since
            + (f"; GC clock {offset:+.0f} s vs PC ({record.get('clock_offset_source')})" if offset is not None else ""))
    pressure = [live.get(f"ch{c}_column_pressure_pa") for c in (1, 2)]
    lines["conditions"] = (
        f"Cabinet {_number(live.get('cabinet_temperature_c'), 1)} °C, ambient "
        f"{_number(live.get('ambient_pressure_kpa'), 2)} kPa  ·  column "
        f"{_number(live.get('ch1_column_temperature_c'), 1)} / {_number(live.get('ch2_column_temperature_c'), 1)} °C, "
        + " / ".join(_number(None if p is None else p / 1000, 1) for p in pressure) + " kPa  ·  injector "
        f"{_number(live.get('ch1_injector_temperature_c'), 1)} / {_number(live.get('ch2_injector_temperature_c'), 1)} °C")
    alarms = [name for key, name in (("error_flag", "error flag"), ("overall_alarm", "overall alarm"),
                                     ("calibration_alarm", "calibration alarm")) if live.get(key) == 1]
    if live.get("error_number"):
        alarms.append(f"error {live['error_number']}")
    lines["alarms"] = "Alarms: " + (", ".join(alarms) if alarms else "none")
    lines["analysis"] = analysis_line((record or {}).get("analysis"))
    return lines


def analysis_line(analysis) -> str:
    """FE and carbon balance of the latest run, in one or two lines."""
    if not analysis:
        return "FE / carbon balance: none yet"
    if "error" in analysis:
        return f"FE / carbon balance failed: {analysis['error']}"
    inputs = analysis.get("inputs") or {}
    total = analysis.get("total_fe_percent")
    current = inputs.get("current_a")
    balance = analysis.get("carbon_balance") or {}

    def percent(value, digits=1):
        return "—" if value is None else f"{value:.{digits}f}%"

    parts = [f"Total FE  {percent(total)}",
             f"SPC  {percent(balance.get('single_pass_conversion_percent'), 3)}",
             f"Carbon accounted  {percent(balance.get('carbon_accounted_percent'))}",
             f"CO₂ depletion  {percent(balance.get('co2_depletion_percent'))}"]
    source = inputs.get("flow_source") or "no flow"
    flow = f"{_number(inputs.get('flow_sccm'), 1)} sccm ({source})"
    amps = f"{current * 1000:.4g} mA" if current is not None else "No current"
    lines = ["    ·    ".join(parts), f"{flow}    ·    {amps}"]
    if total is None and analysis.get("total_fe_status"):
        lines[-1] += f"    ·    {analysis['total_fe_status']}"
    for label, gas in (analysis.get("gases") or {}).items():
        if (gas.get("status") or "").startswith("Concentration outside"):
            lines.append(f"{label} — {gas['status']}")
    if inputs.get("qc_flags"):
        lines.append("QC  " + " · ".join(inputs["qc_flags"]))
    return "\n".join(lines)


def peak_rows(status: GcStatus) -> list[tuple[str, ...]]:
    record = status.latest_confirmed or {}
    gases = (record.get("analysis") or {}).get("gases") or {}
    rows = []
    for peak in record.get("peaks", ()):
        if not peak["enabled"]:
            continue
        window = peak["rt_window_s"]
        detected = peak["detected"]
        check = {True: "OK", False: "OUTSIDE", None: ""}[peak["rt_in_window"]] if detected else "Not detected"
        ppm = concentration_ppm(peak)
        gas = gases.get(peak["label"]) or {}
        if detected and ppm is None and check != "OUTSIDE":
            check = "Check unit" if (gas.get("status") or "").startswith("Concentration outside") else "No calibration"
        rows.append((
            peak["label"], _number(ppm, 2), _number(peak.get("area") if detected else 0, 1),
            _number(peak.get("height") if detected else 0, 1),
            _number(peak.get("rt_s") if detected else None, 2), _number(gas.get("fe_percent"), 2),
            "" if window is None else f"{window[0]:g}–{window[1]:g}", check))
    return rows


_COLOURS = {"co": "#246BD5", "h2": "#137D91"}


def _draw_fe_bars(canvas: tk.Canvas, analysis: dict | None) -> None:
    canvas.delete("all")
    analysis = analysis or {}
    gases = {species_key(label): gas for label, gas in (analysis.get("gases") or {}).items()}
    left, right = 95, max(310, canvas.winfo_width() - 94)
    width = right - left
    canvas.create_text(right, 9, text="100%", fill=MUTED)
    for index, (key, title) in enumerate((("co", "CO FE"), ("h2", "H₂ FE"))):
        value = gases.get(key, {}).get("fe_percent")
        y = 20 + 28 * index
        canvas.create_text(6, y + 10, anchor="w", text=title, font=BOLD_FONT, fill=TEXT)
        canvas.create_rectangle(left, y, right, y + 20, fill=SURFACE, outline=BORDER_SOFT)
        overflow = value is not None and value > 100
        if value is not None and value > 0:
            canvas.create_rectangle(left, y, left + width * min(value / 100, 1), y + 20,
                                    fill=_COLOURS[key], outline="")
        canvas.create_line(right, y - 2, right, y + 22, fill=ERROR if overflow else MUTED)
        text = "—" if value is None else f"{value:.1f}%" + (" ↑" if overflow else "")
        canvas.create_text(right + 8, y + 10, anchor="w", text=text, font=BOLD_FONT,
                           fill=ERROR if overflow else TEXT)
    canvas.create_line(6, 78, right + 80, 78, fill=BORDER_SOFT)
    canvas.create_text(6, 98, anchor="w", text="CO : H₂", font=BOLD_FONT, fill=TEXT)
    split = co_h2_split(analysis)
    if split is None:
        canvas.create_text(left, 98, anchor="w", text="No calibrated CO / H₂ split available", fill=MUTED)
        return
    boundary = left + width * split[0] / 100
    for key, start, end in (("co", left, boundary), ("h2", boundary, right)):
        if end > start:
            canvas.create_rectangle(start, 88, end, 108, fill=_COLOURS[key], outline="")
    if left < boundary < right:
        canvas.create_line(boundary, 88, boundary, 108, fill=PANEL, width=2)
    canvas.create_text(left, 121, anchor="w", text=f"CO  {split[0]:.1f}%", fill=_COLOURS["co"], font=BOLD_FONT)
    canvas.create_text(right, 121, anchor="e", text=f"H₂  {split[1]:.1f}%", fill=_COLOURS["h2"], font=BOLD_FONT)
    canvas.create_text((left + right) / 2, 121, text="Normalised concentration", fill=MUTED)


class GcStatusWindow:
    def __init__(self, root: tk.Misc, gcs: Callable[[], tuple[Agilent990Gc, ...]]) -> None:
        self._gcs = gcs
        self.window = tk.Toplevel(root)
        from rig_control.ui.operation.compact_panels import ScrollArea

        self.window.configure(background=SURFACE)
        self.window.title("Gas chromatograph")
        self.window.geometry("950x740")
        self.window.minsize(730, 510)
        area = ScrollArea(self.window, background=SURFACE)
        area.pack(fill="both", expand=True)
        area.inner.columnconfigure(0, weight=1)
        self._panels: dict[str, dict] = {}
        for row, gc in enumerate(gcs()):
            self._panels[gc.device_id] = self._build_panel(area.inner, gc.device_id, row)
        self._refresh()

    def _build_panel(self, parent, device_id: str, row: int) -> dict:
        frame = tk.Frame(parent, background=PANEL, padx=14, pady=12)
        frame.grid(row=row, column=0, sticky="nsew", padx=12, pady=10)
        frame.columnconfigure(0, weight=1)
        labels = {}
        tk.Label(frame, text=f"{device_id}    /    Latest injection", font=HEADING_FONT,
                 foreground=TEXT, background=PANEL).grid(row=0, column=0, sticky="w")
        for index, key in ((1, "run"), (2, "analysis"), (5, "alarms"), (6, "state"), (7, "progress"),
                           (9, "conditions"), (10, "connection")):
            label = tk.Label(frame, wraplength=810, justify="left", background=PANEL,
                             foreground=TEXT if index <= 2 else MUTED,
                             font=BOLD_FONT if key == "run" else None)
            label.grid(row=index, column=0, sticky="w", pady=1)
            labels[key] = label
        bars = tk.Canvas(frame, height=134, width=560, highlightthickness=0, background=PANEL)
        bars.grid(row=3, column=0, sticky="ew", pady=4)
        columns = ("label", "ppm", "area", "height", "rt", "fe", "window", "check")
        table = ttk.Treeview(frame, columns=columns, show="headings", height=6)
        for column, heading, width in zip(columns, ("Peak", "Conc. (ppm)", "Area", "Height", "RT (s)",
                                                    "FE (%)", "RT range (s)", "Status"),
                                          (110, 96, 95, 95, 66, 70, 92, 100)):
            anchor = "w" if column in {"label", "check"} else "e"
            table.heading(column, text=heading, anchor=anchor)
            table.column(column, width=width, anchor=anchor)
        table.tag_configure("outside", foreground=ERROR)
        table.tag_configure("absent", foreground=NOTICE_TEXT)
        table.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
        progress.grid(row=8, column=0, sticky="ew", pady=4)
        events = tk.Listbox(frame, height=3, activestyle="none", background=SURFACE, foreground=MUTED,
                            relief="flat", highlightthickness=0)
        events.grid(row=11, column=0, sticky="ew", pady=6)
        actions = tk.Frame(frame, background=PANEL)
        actions.grid(row=12, column=0, sticky="ew")
        ttk.Button(actions, text="Write GC summary now", command=lambda: self._write_summary(device_id)).pack(side="left")
        feedback = tk.Label(actions, text="Start and stop the GC in PROstation", background=PANEL,
                            foreground=MUTED, wraplength=540, justify="left")
        feedback.pack(side="left", padx=12)
        panel = {"labels": labels, "progress": progress, "bars": bars, "table": table, "feedback": feedback,
                 "events": events, "event_signature": (), "analysis": None, "rows": []}
        bars.bind("<Configure>", lambda event: _draw_fe_bars(bars, panel["analysis"]))
        return panel

    def _write_summary(self, device_id: str) -> None:
        for gc in self._gcs():
            if gc.device_id == device_id:
                problems = gc.finalize_summary()
                self._panels[device_id]["feedback"].configure(
                    text=" · ".join(problems) if problems else "Summary written to the recording’s gc folder",
                    foreground=ERROR if problems else GOOD_TEXT)
                break

    def _refresh(self) -> None:
        if not self.window.winfo_exists():
            return
        now = datetime.now(UTC)
        for gc in self._gcs():
            panel = self._panels.get(gc.device_id)
            if panel is not None:
                try:
                    self._show(panel, gc.status_snapshot(now), now)
                except Exception as error:
                    panel["labels"]["connection"].configure(text=f"Display error: {error}", foreground=ERROR)
        self.window.after(REFRESH_MS, self._refresh)

    def _show(self, panel: dict, status: GcStatus, now: datetime) -> None:
        for key, text in gc_status_lines(status, now).items():
            panel["labels"][key].configure(text=text)
        panel["labels"]["connection"].configure(
            foreground=_CONNECTION_COLOURS.get(status.connection, ERROR))
        panel["labels"]["alarms"].configure(
            foreground=ERROR if not panel["labels"]["alarms"].cget("text").endswith("none") else MUTED)
        running, total = status.live.get("running_time_s") or 0, status.method_run_time_s
        panel["progress"].configure(value=min(100, 100 * running / total) if total else 0)
        analysis = (status.latest_confirmed or {}).get("analysis")
        if analysis != panel["analysis"]:
            panel["analysis"] = analysis
            _draw_fe_bars(panel["bars"], analysis)
        rows = peak_rows(status)
        if rows != panel["rows"]:
            panel["rows"] = rows
            table = panel["table"]
            table.configure(height=max(1, len(rows)))
            table.delete(*table.get_children())
            for row in rows:
                tag = {"OUTSIDE": "outside", "Check unit": "outside", "Not detected": "absent"}.get(row[-1], "")
                table.insert("", "end", values=row, tags=(tag,) if tag else ())
        signature = tuple((event.timestamp, event.message) for event in status.recent_events[-20:])
        if signature != panel["event_signature"]:
            panel["event_signature"] = signature
            listbox: tk.Listbox = panel["events"]
            listbox.delete(0, "end")
            for event in reversed(status.recent_events[-20:]):
                listbox.insert("end", f"{event.timestamp.astimezone():%H:%M:%S}  {event.message}")
