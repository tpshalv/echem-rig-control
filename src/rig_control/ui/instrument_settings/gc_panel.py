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
from rig_control.devices.agilent_990_gc.configuration import (
    FLOW_AUTO, FLOW_INLET, FLOW_NONE, GcSettings, PeakSlot,
)
from rig_control.instrument_settings.gc import GcInstrumentChoices, GcSettingsService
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


def flow_options(choices: GcInstrumentChoices, current: str, *, fallback: bool) -> list[tuple[str, str]]:
    """(value, text) for the flow source or its fallback; a saved value not on the rig is kept."""
    outlets = [(key, f"{key} (outlet {kind})") for key, kind in choices.outlets]
    inlet = (FLOW_INLET, "Inlet: sum of the MFCs (assumes outlet = inlet)")
    options = ([inlet, (FLOW_NONE, "None: leave FE blank")] + outlets if fallback
               else [(FLOW_AUTO, "Auto: outlet BPR, else outlet flow meter")] + outlets + [inlet])
    if current and current not in {value for value, _text in options}:
        options.append((current, f"{current} (not on this rig)"))
    return options


def current_options(choices: GcInstrumentChoices, current: str) -> list[tuple[str, str]]:
    options = [("", "Same as the excess-flow current source")] + [(key, key) for key in choices.supplies]
    if current and current not in choices.supplies:
        options.append((current, f"{current} (not on this rig)"))
    return options


def parse_gas_list(text: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in text.replace(";", ",").split(",") if part.strip())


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
        self._analysis = {key: tk.StringVar(master=self) for key in
                          ("flow_source", "flow_fallback", "current_source", "averaging_window_s", "fe_gases")}
        self._choice_lists: dict[str, list[tuple[str, str]]] = {}
        self._co2_inlets: dict[str, tk.BooleanVar] = {}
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

        analysis = ttk.LabelFrame(self, text="Faradaic efficiency and carbon balance", padding=8)
        analysis.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        analysis.columnconfigure(2, weight=1)
        ttk.Label(analysis, wraplength=620, foreground=MUTED_TEXT, justify="left", text=(
            "Calculated for each confirmed run from the GC amounts (the peak's amount unit must be %, ppm "
            "or fraction), the flow and the current averaged up to the sample time (injection "
            "time minus the transit delay). Saved in the GC files and the run's .gcsummary for the "
            "viewer.")).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
        self._combos: dict[str, ttk.Combobox] = {}
        rows = (("flow_source", "Flow for FE", "The outlet flow is the right one: it includes the products. "
                 "Auto uses the outlet BPR, else an outlet flow meter."),
                ("flow_fallback", "If unavailable, use", "Used when the flow above has no reading near the "
                 "sample time. Inlet flow ignores the volume the products add."),
                ("current_source", "Current from", "Supply whose current is averaged for FE."))
        for row, (key, label, hint) in enumerate(rows, start=1):
            ttk.Label(analysis, text=label).grid(row=row, column=0, sticky="nw", padx=(0, 8), pady=3)
            combo = ttk.Combobox(analysis, state="readonly", width=40)
            combo.grid(row=row, column=1, sticky="nw", pady=3)
            combo.bind("<<ComboboxSelected>>", lambda _event, k=key, c=combo: self._choose(k, c))
            self._combos[key] = combo
            ttk.Label(analysis, text=hint, foreground=MUTED_TEXT, wraplength=230, justify="left").grid(
                row=row, column=2, sticky="w", padx=(10, 0), pady=3)
        for row, (key, label, hint, width) in enumerate((
                ("averaging_window_s", "Averaging window (s)",
                 "Flow and current are averaged over this trailing window before the sample/injection time.", 9),
                ("fe_gases", "Gases in total FE", "Peak labels, comma separated, e.g. H2, CO.", 24)), start=4):
            ttk.Label(analysis, text=label).grid(row=row, column=0, sticky="nw", padx=(0, 8), pady=3)
            ttk.Entry(analysis, textvariable=self._analysis[key], width=width).grid(
                row=row, column=1, sticky="nw", pady=3)
            ttk.Label(analysis, text=hint, foreground=MUTED_TEXT, wraplength=230, justify="left").grid(
                row=row, column=2, sticky="w", padx=(10, 0), pady=3)
        ttk.Label(analysis, text="CO2 inlet MFCs").grid(row=6, column=0, sticky="nw", padx=(0, 8), pady=3)
        self._co2_frame = ttk.Frame(analysis)
        self._co2_frame.grid(row=6, column=1, sticky="nw", pady=3)
        ttk.Label(analysis, text="CO2 fed to the cell, the carbon-balance basis: each gas out is shown as % "
                  "of it. None ticked = every MFC.",
                  foreground=MUTED_TEXT, wraplength=230, justify="left").grid(
            row=6, column=2, sticky="w", padx=(10, 0), pady=3)

        peaks = ttk.LabelFrame(self, text="Peaks", padding=8)
        peaks.grid(row=5, column=0, sticky="ew", pady=(10, 0))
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
        codes.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(codes, wraplength=620, foreground=MUTED_TEXT, justify="left", text=(
            "Extra or corrected names for codes the GC reports, one per line as 'table code = name', "
            f"e.g. 'calibration_status 2 = out of date'. Tables: {', '.join(DEFAULT_TABLES)}. Raw codes "
            "are always recorded; an unnamed code shows as 'code N'.")).grid(row=0, column=0, sticky="w")
        self._codes_text = tk.Text(codes, height=4, width=70)
        self._codes_text.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        self._status = ttk.Label(self, wraplength=620, justify="left")
        self._status.grid(row=7, column=0, sticky="w", pady=(10, 4))
        ttk.Label(self, text="Apply saves these settings.", foreground=MUTED_TEXT).grid(
            row=8, column=0, sticky="w", pady=(0, 8))
        for widget in (self, general, analysis, peaks, codes):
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
        self._load_analysis(settings)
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

    def _choose(self, key: str, combo: ttk.Combobox) -> None:
        index = combo.current()
        if index >= 0:
            self._analysis[key].set(self._choice_lists[key][index][0])

    def _load_analysis(self, settings: GcSettings) -> None:
        try:
            choices = self._service.instrument_choices()
        except Exception:  # noqa: BLE001 - the saved values are still shown
            choices = GcInstrumentChoices((), (), ())
        self._choice_lists = {
            "flow_source": flow_options(choices, settings.flow_source, fallback=False),
            "flow_fallback": flow_options(choices, settings.flow_fallback, fallback=True),
            "current_source": current_options(choices, settings.current_source),
        }
        for key, options in self._choice_lists.items():
            value = getattr(settings, key)
            combo = self._combos[key]
            combo.configure(values=[text for _value, text in options])
            index = next((i for i, (option, _text) in enumerate(options) if option == value), 0)
            combo.current(index)
            self._analysis[key].set(options[index][0])
        self._analysis["averaging_window_s"].set(f"{settings.averaging_window_s:g}")
        self._analysis["fe_gases"].set(", ".join(settings.fe_gases))
        for child in self._co2_frame.winfo_children():
            child.destroy()
        self._co2_inlets = {}
        inlets = list(choices.inlets) + [key for key in settings.co2_inlet_ids if key not in choices.inlets]
        for column, key in enumerate(inlets):
            variable = tk.BooleanVar(master=self, value=key in settings.co2_inlet_ids)
            ttk.Checkbutton(self._co2_frame, text=key, variable=variable).grid(
                row=column // 3, column=column % 3, sticky="w", padx=(0, 8))
            self._co2_inlets[key] = variable
        if not inlets:
            ttk.Label(self._co2_frame, text="No MFC on this rig", foreground=MUTED_TEXT).grid(row=0, column=0)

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
        try:
            window = float(self._analysis["averaging_window_s"].get())
        except ValueError:
            raise ValueError("Averaging window must be a number") from None
        return GcSettings(tuple(slots), number("method_run_time_s", "Method run time"),
                          number("stale_after_s", "Stale warning time"),
                          number("transit_delay_s", "Transit delay"), int(polls),
                          parse_code_names(self._codes_text.get("1.0", "end")),
                          flow_source=self._analysis["flow_source"].get() or FLOW_AUTO,
                          flow_fallback=self._analysis["flow_fallback"].get() or FLOW_INLET,
                          current_source=self._analysis["current_source"].get(),
                          averaging_window_s=window,
                          fe_gases=parse_gas_list(self._analysis["fe_gases"].get()),
                          co2_inlet_ids=tuple(key for key, variable in self._co2_inlets.items() if variable.get()))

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
