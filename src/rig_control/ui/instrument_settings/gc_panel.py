"""Settings page for gas chromatographs: peak names, units, windows and timing.

Everything a user can set for the GC in this software is here. Where the GC
is (address, register map) is set in Device Setup; how it runs is set in
PROstation. Apply saves to the GC's settings file and the connected GC uses
the new settings from its next poll.
"""

from collections.abc import Callable
import tkinter as tk
from tkinter import ttk

from rig_control.devices.agilent_990_gc.codes import DEFAULT_TABLES
from rig_control.devices.agilent_990_gc.configuration import GcSettings, PeakSlot
from rig_control.instrument_settings.gc import GcSettingsService
from rig_control.ui.common.theme import MUTED_TEXT, SECTION_FONT
from rig_control.ui.instrument_settings.base import InstrumentSettingsPanel

_GENERAL = (
    ("transit_delay_s", "Sample-line transit delay (s)",
     "Time the gas takes from the cell outlet to the GC inlet. Each run's sample time is its injection "
     "time minus this, which lines GC results up with the cell's current for Faradaic efficiency."),
    ("method_run_time_s", "Method run time (s)",
     "How long one run takes, for the progress display (0 = unknown)."),
    ("stale_after_s", "Warn when no new run for (s)",
     "In automation, a warning is logged when no run has been confirmed for this long "
     "(about twice the cycle time)."),
    ("confirmation_polls", "Confirmation polls",
     "Unchanged polls before a run's results are confirmed (polls are about 2 s apart)."),
)


def parse_code_names(text: str) -> dict[str, dict[int, str]]:
    """'calibration_status 2 = out of date' lines -> {table: {code: name}}."""
    tables: dict[str, dict[int, str]] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        left, separator, name = line.partition("=")
        parts = left.split()
        if not separator or len(parts) != 2 or not name.strip():
            raise ValueError(f"Code names line {number}: write it as 'table code = name'")
        table, code = parts
        if table not in DEFAULT_TABLES:
            raise ValueError(f"Code names line {number}: unknown table {table!r} "
                             f"(use {', '.join(DEFAULT_TABLES)})")
        try:
            tables.setdefault(table, {})[int(code)] = name.strip()
        except ValueError:
            raise ValueError(f"Code names line {number}: code must be a whole number") from None
    return tables


def format_code_names(tables: dict[str, dict[int, str]]) -> str:
    return "\n".join(f"{table} {code} = {name}" for table, names in tables.items() for code, name in names.items())


class GcSettingsPanel(InstrumentSettingsPanel):
    def __init__(self, parent: tk.Misc, service_provider: Callable[[], GcSettingsService],
                 scroll_from_event: Callable[[tk.Event], None]) -> None:
        super().__init__(parent, padding=(4, 0))
        self._service_provider = service_provider
        self._scroll_from_event = scroll_from_event
        self._device_var = tk.StringVar(master=self)
        self._general: dict[str, tk.StringVar] = {key: tk.StringVar(master=self) for key, *_ in _GENERAL}
        self._slot_rows: list[dict] = []
        self._loaded_device = ""
        self._build()
        self.refresh()

    @property
    def _service(self) -> GcSettingsService:
        return self._service_provider()

    def _build(self) -> None:
        ttk.Label(self, text="Gas chromatograph", font=SECTION_FONT).grid(row=0, column=0, sticky="w", pady=(0, 8))
        chooser = ttk.Frame(self)
        chooser.grid(row=1, column=0, sticky="w")
        ttk.Label(chooser, text="GC:").grid(row=0, column=0, padx=(0, 6))
        self._device_chooser = ttk.Combobox(chooser, textvariable=self._device_var, state="readonly", width=24)
        self._device_chooser.grid(row=0, column=1)
        self._device_chooser.bind("<<ComboboxSelected>>", lambda _event: self._load(self._device_var.get()))
        ttk.Button(chooser, text="Reload", command=lambda: self._load(self._device_var.get())).grid(
            row=0, column=2, padx=(8, 0))
        self._info = ttk.Label(self, foreground=MUTED_TEXT, wraplength=620, justify="left")
        self._info.grid(row=2, column=0, sticky="w", pady=(6, 10))

        general = ttk.LabelFrame(self, text="Timing", padding=8)
        general.grid(row=3, column=0, sticky="ew")
        general.columnconfigure(2, weight=1)
        for row, (key, label, hint) in enumerate(_GENERAL):
            ttk.Label(general, text=label).grid(row=row, column=0, sticky="nw", padx=(0, 8), pady=3)
            ttk.Entry(general, textvariable=self._general[key], width=9, justify="right").grid(
                row=row, column=1, sticky="nw", pady=3)
            ttk.Label(general, text=hint, foreground=MUTED_TEXT, wraplength=380, justify="left").grid(
                row=row, column=2, sticky="w", padx=(10, 0), pady=3)

        peaks = ttk.LabelFrame(self, text="Peaks", padding=8)
        peaks.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(peaks, wraplength=620, foreground=MUTED_TEXT, justify="left", text=(
            "Name each position of the GC's peak tables as PROstation's method has it. Results are "
            "recorded under these labels and units; a peak whose retention time falls outside its "
            "window is flagged as a warning (the label is never changed for you). Leave the window "
            "empty to skip the check.")).grid(row=0, column=0, columnspan=7, sticky="w", pady=(0, 6))
        for column, header in enumerate(("Channel", "Peak", "Record", "Label", "Amount unit",
                                         "RT min (s)", "RT max (s)")):
            ttk.Label(peaks, text=header).grid(row=1, column=column, sticky="w", padx=(0, 8))
        self._peaks_frame = peaks

        codes = ttk.LabelFrame(self, text="Code names", padding=8)
        codes.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(codes, wraplength=620, foreground=MUTED_TEXT, justify="left", text=(
            "Extra or corrected names for codes the GC reports, one per line as 'table code = name', "
            f"e.g. 'calibration_status 2 = out of date'. Tables: {', '.join(DEFAULT_TABLES)}. Raw codes "
            "are always recorded; an unnamed code shows as 'code N'.")).grid(row=0, column=0, sticky="w")
        self._codes_text = tk.Text(codes, height=4, width=70)
        self._codes_text.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        self._status = ttk.Label(self, wraplength=620, justify="left")
        self._status.grid(row=6, column=0, sticky="w", pady=(10, 4))
        ttk.Label(self, text="Apply saves these settings.", foreground=MUTED_TEXT).grid(
            row=7, column=0, sticky="w", pady=(0, 8))
        for widget in (self, general, peaks, codes):
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(sequence, self._scroll_from_event, add="+")

    def refresh(self) -> None:
        try:
            device_ids = self._service.device_ids()
        except Exception as error:  # noqa: BLE001
            self._status.configure(text=f"GC settings unavailable: {error}")
            return
        self._device_chooser.configure(values=device_ids)
        if not device_ids:
            self._device_var.set("")
            self._info.configure(text="No gas chromatograph in this rig profile. Add one in Device Setup "
                                      "(Gas chromatograph > Agilent 990 Micro GC).")
            return
        if self._device_var.get() not in device_ids:
            self._device_var.set(device_ids[0])
        if self._loaded_device != self._device_var.get():
            self._load(self._device_var.get())

    def _load(self, device_id: str) -> None:
        try:
            view = self._service.read(device_id)
        except Exception as error:  # noqa: BLE001
            self._status.configure(text=f"Could not read GC settings: {type(error).__name__}: {error}")
            return
        self._loaded_device = device_id
        settings = view.settings
        self._info.configure(text=f"{view.friendly_name}: {view.connection_text}. Register map: {view.map_text}. "
                                  f"Settings file: {view.settings_path} (version {settings.version}).")
        for key, *_ in _GENERAL:
            self._general[key].set(f"{getattr(settings, key):g}")
        for row in self._slot_rows:
            for widget in row["widgets"]:
                widget.destroy()
        self._slot_rows = []
        for index, slot in enumerate(settings.slots, start=2):
            enabled = tk.BooleanVar(master=self, value=slot.enabled)
            variables = {name: tk.StringVar(master=self, value=value) for name, value in (
                ("label", slot.label), ("unit", slot.amount_unit),
                ("min", "" if slot.rt_min_s is None else f"{slot.rt_min_s:g}"),
                ("max", "" if slot.rt_max_s is None else f"{slot.rt_max_s:g}"))}
            widgets = [
                ttk.Label(self._peaks_frame, text=str(slot.channel)),
                ttk.Label(self._peaks_frame, text=str(slot.peak_number)),
                ttk.Checkbutton(self._peaks_frame, variable=enabled),
                ttk.Entry(self._peaks_frame, textvariable=variables["label"], width=18),
                ttk.Entry(self._peaks_frame, textvariable=variables["unit"], width=10),
                ttk.Entry(self._peaks_frame, textvariable=variables["min"], width=8, justify="right"),
                ttk.Entry(self._peaks_frame, textvariable=variables["max"], width=8, justify="right"),
            ]
            for column, widget in enumerate(widgets):
                widget.grid(row=index, column=column, sticky="w", padx=(0, 8), pady=1)
            self._slot_rows.append({"slot": slot, "enabled": enabled, "widgets": widgets, **variables})
        self._codes_text.delete("1.0", "end")
        self._codes_text.insert("1.0", format_code_names(settings.code_names))
        self._status.configure(text="")

    def settings_from_form(self) -> GcSettings:
        def number(key: str, label: str) -> float:
            try:
                return float(self._general[key].get())
            except ValueError:
                raise ValueError(f"{label} must be a number") from None

        def optional(text: str, label: str) -> float | None:
            text = text.strip()
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                raise ValueError(f"{label} must be a number or empty") from None

        slots = []
        for row in self._slot_rows:
            slot: PeakSlot = row["slot"]
            name = f"Channel {slot.channel} peak {slot.peak_number}"
            slots.append(PeakSlot(slot.channel, slot.peak_number, row["label"].get().strip(),
                                  row["enabled"].get(), row["unit"].get().strip(),
                                  optional(row["min"].get(), f"{name} RT min"),
                                  optional(row["max"].get(), f"{name} RT max")))
        polls = number("confirmation_polls", "Confirmation polls")
        if polls != int(polls):
            raise ValueError("Confirmation polls must be a whole number")
        return GcSettings(tuple(slots), number("method_run_time_s", "Method run time"),
                          number("stale_after_s", "Stale warning time"),
                          number("transit_delay_s", "Transit delay"), int(polls),
                          parse_code_names(self._codes_text.get("1.0", "end")))

    def apply_changes(self) -> bool:
        device_id = self._device_var.get()
        if not device_id:
            return True
        try:
            settings = self.settings_from_form()
        except ValueError as error:
            self._status.configure(text=f"Not saved: {error}")
            return False
        result = self._service.save(device_id, settings)
        self._status.configure(text=result.summary)
        if result.succeeded:
            self._load(device_id)
            self._status.configure(text=result.summary)
        return result.succeeded
