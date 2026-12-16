"""Live GC status: link, instrument and sequence state, run progress, latest results.

Reads each GC's cached status (never the network), once a second. Values are
stored as the GC gives them; only this display converts (column pressure Pa
to kPa).
"""

from collections.abc import Callable
from datetime import UTC, datetime
import tkinter as tk
from tkinter import ttk

from rig_control.devices.agilent_990_gc.driver import CONNECTED, STALE, Agilent990Gc, GcStatus
from rig_control.ui.common.theme import ERROR_TEXT, MUTED_TEXT, SECTION_FONT

_CONNECTION_COLOURS = {CONNECTED: "#1E7B34", STALE: "#B26A00"}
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
    return lines


def peak_rows(status: GcStatus) -> list[tuple[str, ...]]:
    record = status.latest_confirmed
    rows = []
    for peak in (record or {}).get("peaks", ()):
        if not peak["enabled"]:
            continue
        window = peak["rt_window_s"]
        check = {True: "ok", False: "OUTSIDE", None: ""}[peak["rt_in_window"]]
        rows.append((
            peak["label"], _number(peak["amount"], 4) if peak["detected"] else "not detected",
            peak["amount_units"], _number(peak["rt_s"], 2),
            "" if window is None else f"{window[0]:g}-{window[1]:g}", check))
    return rows


class GcStatusWindow:
    def __init__(self, root: tk.Misc, gcs: Callable[[], tuple[Agilent990Gc, ...]]) -> None:
        self._gcs = gcs
        self.window = tk.Toplevel(root)
        self.window.title("Gas chromatograph")
        self.window.minsize(640, 420)
        self.window.columnconfigure(0, weight=1)
        self._panels: dict[str, dict] = {}
        for row, gc in enumerate(gcs()):
            self._panels[gc.device_id] = self._build_panel(gc.device_id, row)
        ttk.Label(self.window, foreground=MUTED_TEXT, wraplength=620, justify="left", text=(
            "Read only: the GC is started and stopped in PROstation. Peak names, units, retention windows "
            "and the transit delay are in Settings > Instruments > Gas chromatograph.")).grid(
            row=len(self._panels), column=0, sticky="w", padx=12, pady=(0, 10))
        self._refresh()

    def _build_panel(self, device_id: str, row: int) -> dict:
        frame = ttk.LabelFrame(self.window, text=device_id, padding=10)
        frame.grid(row=row, column=0, sticky="nsew", padx=12, pady=10)
        frame.columnconfigure(0, weight=1)
        labels = {}
        for index, key in enumerate(("connection", "state", "progress", "run", "conditions", "alarms")):
            label = ttk.Label(frame, wraplength=600, justify="left",
                              font=SECTION_FONT if key in ("state", "run") else None)
            label.grid(row=index, column=0, sticky="w", pady=1)
            labels[key] = label
        progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
        progress.grid(row=6, column=0, sticky="ew", pady=(4, 6))
        columns = ("label", "amount", "unit", "rt", "window", "check")
        table = ttk.Treeview(frame, columns=columns, show="headings", height=7)
        for column, heading, width in zip(columns, ("Peak", "Amount", "Unit", "RT (s)", "RT window (s)", "RT check"),
                                          (130, 110, 70, 70, 100, 80)):
            table.heading(column, text=heading)
            table.column(column, width=width, anchor="w")
        table.tag_configure("outside", foreground=ERROR_TEXT)
        table.grid(row=7, column=0, sticky="ew")
        events = tk.Listbox(frame, height=5, activestyle="none")
        events.grid(row=8, column=0, sticky="ew", pady=(6, 0))
        return {"labels": labels, "progress": progress, "table": table, "events": events, "event_count": -1}

    def _refresh(self) -> None:
        if not self.window.winfo_exists():
            return
        try:
            now = datetime.now(UTC)
            for gc in self._gcs():
                panel = self._panels.get(gc.device_id)
                if panel is not None:
                    self._show(panel, gc.status_snapshot(now), now)
        except Exception as error:  # noqa: BLE001 - one bad tick must not stop the refresh
            for panel in self._panels.values():
                panel["labels"]["connection"].configure(text=f"Display error: {error}", foreground=ERROR_TEXT)
        self.window.after(REFRESH_MS, self._refresh)

    def _show(self, panel: dict, status: GcStatus, now: datetime) -> None:
        for key, text in gc_status_lines(status, now).items():
            panel["labels"][key].configure(text=text)
        panel["labels"]["connection"].configure(
            foreground=_CONNECTION_COLOURS.get(status.connection, ERROR_TEXT))
        panel["labels"]["alarms"].configure(
            foreground=ERROR_TEXT if not panel["labels"]["alarms"].cget("text").endswith("none") else "")
        running, total = status.live.get("running_time_s") or 0, status.method_run_time_s
        panel["progress"].configure(value=min(100, 100 * running / total) if total else 0)
        table: ttk.Treeview = panel["table"]
        table.delete(*table.get_children())
        for row in peak_rows(status):
            table.insert("", "end", values=row, tags=("outside",) if row[-1] == "OUTSIDE" else ())
        if len(status.recent_events) != panel["event_count"]:
            panel["event_count"] = len(status.recent_events)
            listbox: tk.Listbox = panel["events"]
            listbox.delete(0, "end")
            for event in reversed(status.recent_events[-20:]):
                listbox.insert("end", f"{event.timestamp.astimezone():%H:%M:%S}  {event.message}")
