"""Choose which channels a recording keeps: always, on change or not at all."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import ttk

from rig_control.data.recording_policy import HEARTBEAT_SECONDS, MODE_LABELS
from rig_control.ui.common.theme import MUTED_TEXT, SECTION_FONT
from rig_control.ui.common.widgets import VerticalScrolledFrame

_WRAP = 460
_MODE_BY_LABEL = {label: mode for mode, label in MODE_LABELS.items()}


class RecordedChannelsDialog:
    """Modal: ``on_save({(device_id, channel): mode})`` when Save is chosen."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        choices,
        recording: bool,
        on_save: Callable[[dict[tuple[str, str], str]], None],
    ) -> None:
        self._on_save = on_save
        self._choices = tuple(choices)
        top = self._top = tk.Toplevel(parent)
        top.transient(parent.winfo_toplevel())
        top.title("Recorded channels")
        top.geometry("540x620")
        top.minsize(460, 360)
        top.columnconfigure(0, weight=1)
        top.rowconfigure(1, weight=1)

        heartbeat = f"{HEARTBEAT_SECONDS:g}"
        intro = (
            "Always: every reading.  On change: only when the value changes, plus a "
            f"reminder every {heartbeat} s; the CSV and Excel files fill the value in "
            "between.  Off: not saved (still shown on screens and graphs).\n"
            "Setpoints, limits and on/off states default to On change."
        )
        if recording:
            intro += "\nThe current recording keeps its choices; changes apply from the next one."
        ttk.Label(top, text=intro, wraplength=_WRAP, justify="left", padding=(14, 12, 14, 8)
                  ).grid(row=0, column=0, sticky="ew")

        scrolled = VerticalScrolledFrame(top)
        scrolled.grid(row=1, column=0, sticky="nsew", padx=(14, 6))
        body = scrolled.content
        body.columnconfigure(0, weight=1)
        self._modes: dict[tuple[str, str], tk.StringVar] = {}
        self._defaults: dict[tuple[str, str], str] = {}
        row = 0
        device = None
        if not self._choices:
            ttk.Label(body, text="No channels are reporting yet; connect the devices first.",
                      foreground=MUTED_TEXT).grid(row=0, column=0, sticky="w")
        for choice in self._choices:
            if choice.device_id != device:
                device = choice.device_id
                ttk.Label(body, text=choice.device_name, font=SECTION_FONT).grid(
                    row=row, column=0, columnspan=3, sticky="w", pady=(10 if row else 0, 2))
                row += 1
            variable = tk.StringVar(value=MODE_LABELS[choice.mode])
            self._modes[choice.key] = variable
            self._defaults[choice.key] = choice.default
            ttk.Label(body, text=choice.channel_name).grid(row=row, column=0, sticky="w", padx=(10, 8))
            ttk.Combobox(body, textvariable=variable, values=tuple(MODE_LABELS.values()),
                         state="readonly", width=11).grid(row=row, column=1, pady=1)
            ttk.Label(body, text=f"default: {MODE_LABELS[choice.default]}",
                      foreground=MUTED_TEXT).grid(row=row, column=2, sticky="w", padx=(8, 0))
            row += 1

        buttons = ttk.Frame(top, padding=(14, 10, 14, 12))
        buttons.grid(row=2, column=0, sticky="ew")
        ttk.Button(buttons, text="All to defaults", command=self._defaults_all).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self._close).pack(side="right")
        ttk.Button(buttons, text="Save", command=self._save, default="active").pack(
            side="right", padx=(0, 6))
        top.bind("<Escape>", lambda _e: self._close())
        top.protocol("WM_DELETE_WINDOW", self._close)
        top.grab_set()

    @property
    def window(self) -> tk.Toplevel:
        return self._top

    def chosen(self) -> dict[tuple[str, str], str]:
        return {key: _MODE_BY_LABEL[variable.get()] for key, variable in self._modes.items()}

    def _defaults_all(self) -> None:
        for key, variable in self._modes.items():
            variable.set(MODE_LABELS[self._defaults[key]])

    def _save(self) -> None:
        modes = self.chosen()
        self._close()
        self._on_save(modes)

    def _close(self) -> None:
        if self._top.winfo_exists():
            self._top.grab_release()
            self._top.destroy()
