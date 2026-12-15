"""Tabbed form for recording an electrolyser build or editing its details."""

import tkinter as tk
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from tkinter import ttk

from rig_control.data.electrolysers import (
    Electrolyser, create_electrolyser, list_electrolysers,
    suggest_name, update_electrolyser,
)
from rig_control.ui.common.theme import ERROR_TEXT, MUTED_TEXT, SECTION_FONT

_BLANK = "(new build; start blank)"
_QC = ("Not Specified", "None", "Minor", "Severe", "Failure")
_ISSUE_QC = frozenset(("Minor", "Severe", "Failure"))
_NO_QC = frozenset(("Not Specified", ""))
_LEGACY_QC = {"Not specified": "Not Specified", "Pass": "None",
              "Concern": "Minor", "Fail": "Failure"}
_SECTIONS = ("General", "Cathode", "Anode", "Membrane", "Assembly")
_FIELDS = {
    "General": (("design", "Cell design / type"), ("active_area_cm2", "Active area (cm²)"),
                ("project", "Project"), ("aim", "Build / experiment aim"),
                ("general_qc", "QC flag"), ("notes", "Notes")),
    "Cathode": (("cathode_id", "Electrode ID"), ("cathode_catalyst", "Catalyst"),
                ("cathode_ionomer", "Ionomer"), ("cathode_carbon", "Carbon support"),
                ("cathode_loading", "Total loading (mg/cm²)"),
                ("cathode_gdl", "GDL / PTL"),
                ("cathode_ink_catalyst", "Ink catalyst amount"),
                ("cathode_ink_ionomer", "Ink ionomer amount"),
                ("cathode_ink_carbon", "Ink carbon amount"),
                ("cathode_ink_ipa", "Ink IPA amount"),
                ("cathode_ink_water", "Ink H₂O amount"), ("cathode_qc", "QC flag")),
    "Anode": (("anode_id", "Electrode ID"), ("anode_catalyst", "Catalyst"),
              ("anode_ionomer", "Ionomer"), ("anode_carbon", "Carbon support"),
              ("anode_loading", "Total loading (mg/cm²)"),
              ("anode_ptl", "PTL / GDL"),
              ("anode_ink_catalyst", "Ink catalyst amount"),
              ("anode_ink_ionomer", "Ink ionomer amount"),
              ("anode_ink_carbon", "Ink carbon amount"),
              ("anode_ink_ipa", "Ink IPA amount"),
              ("anode_ink_water", "Ink H₂O amount"), ("anode_qc", "QC flag")),
    "Membrane": (("membrane", "Membrane"), ("membrane_type", "Type (BPM / AEM / PEM)"),
                 ("membrane_supplier", "Supplier"), ("membrane_batch", "Batch / ID"),
                 ("membrane_pretreatment", "Pretreatment"), ("membrane_qc", "QC flag")),
    "Assembly": (("gaskets", "Gasket material / arrangement"),
                 ("cathode_gasket_thickness", "Cathode gasket thickness"),
                 ("anode_gasket_thickness", "Anode gasket thickness"),
                 ("torque", "Assembly torque (N·m)"),
                 ("cathode_salt", "Cathode-side salt / loading"),
                 ("assembly_qc", "QC flag")),
}
_KNOWN = {key for fields in _FIELDS.values() for key, _ in fields}
_QC_DETAILS = {f"{key}_details" for key in _KNOWN if key.endswith("_qc")}


class ElectrolyserDialog:
    """Create a new build or edit an existing one; call ``on_saved`` on save."""

    def __init__(
        self, parent: tk.Misc, root_directory: str | Path, *, operator: str,
        on_saved: Callable[[Electrolyser], None], existing: Electrolyser | None = None,
        today: date | None = None,
    ) -> None:
        self._root_directory = Path(root_directory)
        self._operator = operator.strip()
        self._on_saved = on_saved
        self._existing = existing
        self._today = today or date.today()
        self._all = {item.name: item for item in list_electrolysers(root_directory, include_retired=True)}
        self._suggested = ""
        self._detail_entries: dict[str, ttk.Entry | ttk.Combobox] = {}
        self._qc_notes: dict[str, tuple[tk.Text, ttk.Frame]] = {}
        self._row_counts: dict[str, int] = {}

        top = self.window = tk.Toplevel(parent)
        top.transient(parent.winfo_toplevel())
        top.title(f"Electrolyser {existing.name}" if existing else "New electrolyser")
        top.geometry("920x640")
        top.minsize(790, 540)
        top.columnconfigure(0, weight=1)
        top.rowconfigure(0, weight=1)
        body = ttk.Frame(top, padding=12)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        if existing is None:
            source_row = ttk.Frame(body)
            source_row.grid(row=0, column=0, sticky="ew", pady=(0, 8))
            source_row.columnconfigure(1, weight=1)
            ttk.Label(source_row, text="Start from previous build:").grid(row=0, column=0, sticky="w")
            recent = sorted(self._all.values(), key=lambda item: (item.built_on or date.min, item.name),
                            reverse=True)
            self._source = ttk.Combobox(source_row, state="readonly",
                                        values=(_BLANK, *(item.name for item in recent)))
            self._source.grid(row=0, column=1, sticky="ew", padx=(8, 0))
            self._source.set(_BLANK)
            self._source.bind("<<ComboboxSelected>>", lambda _event: self._fill_details())
        else:
            ttk.Label(body, text=existing.name, font=SECTION_FONT).grid(
                row=0, column=0, sticky="w", pady=(0, 8))

        self._tabs = ttk.Notebook(body)
        self._tabs.grid(row=1, column=0, sticky="nsew")
        self._pages = {}
        for title in ("General", "Electrodes", "Membrane", "Assembly"):
            page = ttk.Frame(self._tabs, padding=12)
            self._tabs.add(page, text=title)
            self._pages[title] = page
        general = self._pages["General"]
        general.columnconfigure(0, weight=1)
        identity = ttk.Frame(general)
        identity.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        identity.columnconfigure(1, weight=1)
        self._builder = self._entry(identity, 0, "Builder initials")
        self._built_on = self._entry(identity, 1, "Build date (YYYY-MM-DD)")
        if existing is None:
            self._name = self._entry(identity, 2, "Electrolyser ID")
            ttk.Label(identity, text="Suggested from builder and date; editable",
                      foreground=MUTED_TEXT).grid(row=3, column=1, sticky="w")
        else:
            ttk.Label(identity, text=f"Electrolyser ID: {existing.name}").grid(
                row=2, column=0, columnspan=2, sticky="w", pady=2)

        self._section_frames = {"General": ttk.Frame(general)}
        self._section_frames["General"].grid(row=1, column=0, sticky="nsew")
        for section in ("Membrane", "Assembly"):
            self._section_frames[section] = ttk.Frame(self._pages[section])
            self._section_frames[section].pack(fill="both", expand=True)
        electrodes = self._pages["Electrodes"]
        for column, section in enumerate(("Cathode", "Anode")):
            electrodes.columnconfigure(column, weight=1)
            holder = ttk.LabelFrame(electrodes, text=section, padding=8)
            holder.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (6, 0))
            holder.columnconfigure(1, weight=1)
            self._section_frames[section] = holder

        footer = ttk.Frame(body)
        footer.grid(row=2, column=0, sticky="ew", pady=(9, 0))
        ttk.Button(footer, text="Add field…", command=self._add_field).pack(side="left")
        ttk.Label(footer, text="Fields are optional. QC defaults to Not Specified.",
                  foreground=MUTED_TEXT).pack(side="left", padx=12)
        if existing is not None:
            edits = ttk.Frame(body)
            edits.grid(row=3, column=0, sticky="ew", pady=(8, 0))
            edits.columnconfigure(1, weight=1)
            self._change = self._entry(edits, 0, "What changed")
            self._retired = tk.BooleanVar(master=top, value=existing.retired)
            ttk.Checkbutton(edits, text="Retired", variable=self._retired).grid(
                row=1, column=0, columnspan=2, sticky="w")
        self._error = ttk.Label(body, foreground=ERROR_TEXT, wraplength=760)
        self._error.grid(row=4, column=0, sticky="w", pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, sticky="e", pady=(8, 0))
        ttk.Button(buttons, text="Save", command=self._save, default="active").pack(side="left", padx=3)
        ttk.Button(buttons, text="Cancel", command=self.close).pack(side="left")
        top.bind("<Escape>", lambda _event: self.close())
        top.protocol("WM_DELETE_WINDOW", self.close)

        self._builder.insert(0, existing.builder if existing else self._operator)
        self._built_on.insert(0, existing.built_on.isoformat() if existing and existing.built_on
                              else self._today.isoformat() if existing is None else "")
        if existing is None:
            self._update_name()
            for entry in (self._builder, self._built_on):
                entry.bind("<KeyRelease>", lambda _event: self._update_name())
        self._show_details(existing.details if existing else {})
        top.grab_set()

    def _entry(self, parent: ttk.Frame, row: int, label: str) -> ttk.Entry:
        ttk.Label(parent, text=f"{label}:").grid(row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(parent, width=29)
        entry.grid(row=row, column=1, sticky="ew", padx=(8, 4), pady=2)
        return entry

    def _builder_or_date_typed(self) -> None:
        self._update_name()

    def _update_name(self) -> None:
        if self._name.get() != self._suggested:
            return
        try:
            suggested = suggest_name(self._root_directory, self._builder.get(),
                                     date.fromisoformat(self._built_on.get().strip()))
        except ValueError:
            suggested = ""
        self._name.delete(0, "end")
        self._name.insert(0, suggested)
        self._suggested = suggested

    def _fill_details(self) -> None:
        source = self._all.get(self._source.get())
        self._show_details(source.copied_as("", "", self._today).details if source else {})

    def _show_details(self, details: dict[str, str]) -> None:
        for frame in self._section_frames.values():
            for child in frame.winfo_children():
                child.destroy()
            frame.columnconfigure(1, weight=1)
        self._detail_entries = {}
        self._qc_notes = {}
        self._row_counts = {section: 0 for section in _SECTIONS}
        for section, fields in _FIELDS.items():
            for key, label in fields:
                self._add_detail_row(key, label, section, details.get(key, ""),
                                     details.get(f"{key}_details", "") if key.endswith("_qc") else "")
        for key, value in details.items():
            if key in _KNOWN or key in _QC_DETAILS:
                continue
            section, label = self._custom_location(key)
            self._add_detail_row(key, label, section, value)

    @staticmethod
    def _custom_location(key: str) -> tuple[str, str]:
        if key.startswith("custom."):
            parts = key.split(".", 2)
            if len(parts) == 3 and parts[1] in _SECTIONS:
                return parts[1], parts[2]
        return "General", key

    def _add_detail_row(self, key: str, label: str, section: str, value: str,
                        qc_details: str = "") -> None:
        frame = self._section_frames[section]
        row = self._row_counts[section]
        self._row_counts[section] += 1
        ttk.Label(frame, text=f"{label}:").grid(row=row, column=0, sticky="w", pady=2)
        if key.endswith("_qc"):
            entry = ttk.Combobox(frame, state="readonly", values=_QC, width=23)
            shown = _LEGACY_QC.get(value, value)
            entry.set(shown if shown in _QC else "Not Specified")
        else:
            entry = ttk.Entry(frame, width=27)
            entry.insert(0, value)
        entry.grid(row=row, column=1, sticky="ew", padx=(8, 2), pady=2)
        self._detail_entries[key] = entry
        if key.endswith("_qc"):
            notes_row = self._row_counts[section]
            self._row_counts[section] += 1
            panel = ttk.Frame(frame)
            panel.grid(row=notes_row, column=0, columnspan=2, sticky="ew", pady=(2, 6))
            panel.columnconfigure(1, weight=1)
            ttk.Label(panel, text="QC details:").grid(row=0, column=0, sticky="nw", padx=(0, 8))
            note = tk.Text(panel, width=27, height=3, wrap="word")
            note.insert("1.0", qc_details)
            note.grid(row=0, column=1, sticky="ew")
            self._qc_notes[key] = (note, panel)
            entry.bind("<<ComboboxSelected>>", lambda _event, qc_key=key: self._toggle_qc_details(qc_key))
            self._toggle_qc_details(key)

    def _toggle_qc_details(self, key: str) -> None:
        panel = self._qc_notes[key][1]
        if self._detail_entries[key].get() not in _ISSUE_QC:
            panel.grid_remove()
        else:
            panel.grid()

    def _add_field(self) -> None:
        dialog = tk.Toplevel(self.window)
        dialog.transient(self.window)
        dialog.title("Add build field")
        dialog.resizable(False, False)
        form = ttk.Frame(dialog, padding=12)
        form.pack(fill="both")
        ttk.Label(form, text="Section:").grid(row=0, column=0, sticky="w", pady=3)
        section = ttk.Combobox(form, values=_SECTIONS, state="readonly", width=26)
        section.grid(row=0, column=1, pady=3)
        current = self._tabs.tab(self._tabs.select(), "text")
        section.set("Cathode" if current == "Electrodes" else current)
        ttk.Label(form, text="Field name:").grid(row=1, column=0, sticky="w", pady=3)
        name = ttk.Entry(form, width=28)
        name.grid(row=1, column=1, pady=3)
        ttk.Label(form, text="Value:").grid(row=2, column=0, sticky="w", pady=3)
        value = ttk.Entry(form, width=28)
        value.grid(row=2, column=1, pady=3)
        message = ttk.Label(form, foreground=ERROR_TEXT)
        message.grid(row=3, column=0, columnspan=2, sticky="w")

        def add() -> None:
            label = name.get().strip()
            if not label or "." in label:
                message.configure(text="Enter a field name without a period.")
                return
            location = section.get()
            key = f"custom.{location}.{label}"
            if key in self._detail_entries or label in (item[1] for item in _FIELDS[location]):
                message.configure(text="This field is already in the section.")
                return
            self._add_detail_row(key, label, location, value.get())
            self._tabs.select(self._pages["Electrodes" if location in ("Cathode", "Anode") else location])
            dialog.destroy()
            self._detail_entries[key].focus_set()

        ttk.Button(form, text="Add", command=add).grid(row=4, column=1, sticky="e", pady=(8, 0))
        dialog.bind("<Return>", lambda _event: add())
        name.focus_set()

    def details(self) -> dict[str, str]:
        details = {key: value for key, entry in self._detail_entries.items()
                   if (value := entry.get().strip())
                   and (not key.endswith("_qc") or value not in _NO_QC)}
        for key, (note, _panel) in self._qc_notes.items():
            if details.get(key) in _ISSUE_QC and (value := note.get("1.0", "end-1c").strip()):
                details[f"{key}_details"] = value
        return details

    def _save(self) -> None:
        text = self._built_on.get().strip()
        try:
            built_on = date.fromisoformat(text) if text else None
        except ValueError:
            self._error.configure(text="Enter the build date as YYYY-MM-DD, or leave it blank.")
            self._tabs.select(self._pages["General"])
            return
        builder = self._builder.get().strip()
        try:
            if self._existing is None:
                source = self._all.get(self._source.get())
                saved = Electrolyser(name=self._name.get().strip(), builder=builder,
                                     built_on=built_on, details=self.details(),
                                     copied_from=source.name if source else "")
                folder = create_electrolyser(self._root_directory, saved)
                saved = replace(saved, name=folder.name)
            else:
                saved = update_electrolyser(
                    self._root_directory,
                    replace(self._existing, builder=builder, built_on=built_on,
                            details=self.details(), retired=self._retired.get()),
                    by=self._operator, change=self._change.get(),
                )
        except (OSError, ValueError) as error:
            self._error.configure(text=str(error))
            return
        self.close()
        self._on_saved(saved)

    def close(self) -> None:
        if self.window.winfo_exists():
            self.window.grab_release()
            self.window.destroy()
