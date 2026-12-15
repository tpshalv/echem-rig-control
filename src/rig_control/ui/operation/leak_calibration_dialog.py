"""Ask, as each recording starts, which leak calibration excess flow should use."""

from __future__ import annotations

import tkinter as tk
from datetime import UTC, datetime
from statistics import mean
from tkinter import ttk

from rig_control.flow.indicator import NO_CALIBRATION
from rig_control.ui.common.theme import MUTED_TEXT, WARNING_TEXT

_WRAP = 470
#: Older than this, a calibration's age is shown as a warning.
STALE_DAYS = 7
PA_PER_PSI = 6894.757


def _when(calibration, now: datetime) -> tuple[str, float]:
    made = datetime.fromisoformat(calibration["created_utc"])
    days = (now - made).total_seconds() / 86_400
    if days < 1 / 24:
        age = "less than an hour ago"
    elif days < 1:
        age = f"{days * 24:.0f} h ago"
    else:
        age = f"{days:.0f} day{'' if round(days) == 1 else 's'} ago"
    return f"{made.astimezone():%d %b %Y %H:%M} ({age})", days


def option_label(calibration, now: datetime | None = None) -> str:
    """One line for the dropdown: when, and the notes."""

    if calibration["id"] == NO_CALIBRATION:
        return "None: excess flow = outlet − inlet"
    when, _days = _when(calibration, now or datetime.now(UTC))
    notes = str(calibration.get("notes") or "").strip().replace("\n", " ")
    return f"{when}  ·  {notes}" if notes else when


def describe(calibration, now: datetime | None = None) -> tuple[str, bool]:
    """Details of one choice, and whether its age deserves a warning."""

    now = now or datetime.now(UTC)
    inlets = " + ".join(calibration["inlet_ids"])
    outlet = calibration["outlet_id"]
    if calibration["id"] == NO_CALIBRATION:
        return (f"Excess flow = {outlet} − ({inlets}), with no allowance for leaks or for "
                "the meters reading differently. Choose this when no leak check matches the "
                "rig as it is now; the values are then only comparable within a run."), False
    when, days = _when(calibration, now)
    lines = [f"Made: {when}"]
    notes = str(calibration.get("notes") or "").strip()
    lines.append(f"Notes: {notes}" if notes else "Notes: none")
    lines.append(f"Inlet {inlets} → outlet {outlet}")
    sign = "+" if calibration["intercept_sccm"] >= 0 else "−"
    lines.append(f"Line: outlet = {calibration['slope']:.4f} × inlet {sign} "
                 f"{abs(calibration['intercept_sccm']):.2f} sccm "
                 f"(RMSE {calibration.get('rmse_sccm', 0):.2f} sccm)")
    points = calibration.get("points") or ()
    if points:
        lines.append("Outlet − inlet at each flow: " + ",  ".join(
            f"{p['inlet_sccm']:.0f} → {p['outlet_sccm'] - p['inlet_sccm']:+.1f}" for p in points)
            + " sccm")
        pressures = [p.get("conditions", {}).get("pressure_pa") for p in points]
        pressures = [value for value in pressures if isinstance(value, (int, float))]
        if pressures:
            pa = mean(pressures)
            lines.append(f"Outlet pressure during the check: {pa / PA_PER_PSI:.2f} psia "
                         f"({pa / 1e5:.3f} bar abs)")
        flagged = sum(1 for p in points if p.get("flags"))
        if flagged:
            lines.append(f"{flagged} point{'' if flagged == 1 else 's'} flagged noisy or sparse")
    return "\n".join(lines), days > STALE_DAYS


class LeakCalibrationDialog:
    """Modal choice of calibration; ``result`` is the chosen id, or None if cancelled."""

    def __init__(self, parent: tk.Misc, options, *, selected_id: str | None,
                 now_text: str = "", action: str = "Start recording") -> None:
        self.result: str | None = None
        self._options = tuple(options)
        self._labels = [option_label(option) for option in self._options]
        top = self._top = tk.Toplevel(parent)
        top.transient(parent.winfo_toplevel())
        top.title("Leak calibration for this run")
        top.resizable(False, False)
        body = ttk.Frame(top, padding=14)
        body.grid(row=0, column=0, sticky="nsew")
        ttk.Label(body, wraplength=_WRAP, justify="left", text=(
            "Excess flow is the outlet flow minus what the leak calibration expects from the "
            "inlet. Use a calibration only if it was made with the rig as it is now: same "
            "cell, plumbing and outlet pressure.")).grid(row=0, column=0, sticky="w")
        self._choice = ttk.Combobox(body, values=self._labels, state="readonly", width=74)
        self._choice.grid(row=1, column=0, sticky="ew", pady=(10, 8))
        ids = [option["id"] for option in self._options]
        self._choice.current(ids.index(selected_id) if selected_id in ids else 0)
        self._choice.bind("<<ComboboxSelected>>", lambda _e: self._show())
        self._details = ttk.Label(body, wraplength=_WRAP, justify="left")
        self._details.grid(row=2, column=0, sticky="w")
        self._age = ttk.Label(body, wraplength=_WRAP, justify="left", foreground=WARNING_TEXT)
        self._age.grid(row=3, column=0, sticky="w", pady=(4, 0))
        if now_text:
            ttk.Label(body, text=now_text, foreground=MUTED_TEXT, wraplength=_WRAP,
                      justify="left").grid(row=4, column=0, sticky="w", pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text=action, command=self._ok, default="active").pack(side="left", padx=3)
        ttk.Button(buttons, text="Cancel", command=self._close).pack(side="left")
        top.bind("<Return>", lambda _e: self._ok())
        top.bind("<Escape>", lambda _e: self._close())
        top.protocol("WM_DELETE_WINDOW", self._close)
        self._show()
        top.grab_set()

    @property
    def window(self) -> tk.Toplevel:
        return self._top

    @property
    def selected(self):
        return self._options[self._choice.current()]

    def select(self, calibration_id: str) -> None:
        self._choice.current([option["id"] for option in self._options].index(calibration_id))
        self._show()

    def _show(self) -> None:
        text, stale = describe(self.selected)
        self._details.configure(text=text)
        self._age.configure(text=(f"⚠ Made more than {STALE_DAYS} days ago: check the rig has "
                                  "not changed since." if stale else ""))

    def _ok(self) -> None:
        self.result = self.selected["id"]
        self._close()

    def _close(self) -> None:
        if self._top.winfo_exists():
            self._top.grab_release()
            self._top.destroy()


def ask_leak_calibration(parent: tk.Misc, indicator, *, now_text: str = "",
                         action: str = "Start recording") -> bool:
    """Ask which calibration the next recording uses; False if the operator cancels.

    Nothing is asked when the rig cannot calculate excess flow at all.
    """

    if indicator is None:
        return True
    options = list(indicator.recent_calibrations())
    none = indicator.no_calibration()
    if none is not None:
        options.append(none)
    if not options:
        return True
    in_use = indicator.current_calibration()
    dialog = LeakCalibrationDialog(
        parent, options, selected_id=in_use["id"] if in_use else None,
        now_text=now_text, action=action)
    parent.wait_window(dialog.window)
    if dialog.result is None:
        return False
    indicator.choose(dialog.result)
    return True

