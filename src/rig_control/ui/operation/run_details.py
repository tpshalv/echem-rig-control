"""General run metadata and planned operating conditions entered at run start."""

import json
import tkinter as tk
from datetime import UTC, datetime
from pathlib import Path
from tkinter import filedialog, ttk

from rig_control.data.experiment_naming import make_experiment_id
from rig_control.data.run_conditions import (
    FIELDS, GENERAL_METADATA_KEY, METADATA_KEY, PRECONDITION_METADATA_KEY, TYPES,
)
from rig_control.data.run_templates import RunTemplate, load_run_template


def format_conditions(data: dict) -> str:
    if not data:
        return "Add main run conditions…"
    names = {key: label for key, label, _unit in FIELDS}
    units = {key: unit for key, _label, unit in FIELDS}
    parts = [data.get("experiment_type", "")]
    for key in ("current_density", "wet_co2_flow", "dry_co2_flow", "co2_flow", "back_pressure"):
        value = data.get("values", {}).get(key)
        if value:
            parts.append(f"{names[key]} {value} {units[key]}")
    varied = data.get("varied", [])
    if varied:
        parts.append("Varied: " + ", ".join(names.get(key, key) for key in varied))
    return " · ".join(filter(None, parts))


def edit_run_details(parent: tk.Misc, current: dict, *, electrolyser_id: str = "",
                     operator: str = "", rig: str = "", general: dict | None = None,
                     preconditions: dict | None = None, description: str = "",
                     notes: str = "", templates: list[RunTemplate] | None = None,
                     template_root: str | Path | None = None) -> dict | None:
    """Return run fields on Continue, or None if the operator cancels."""
    general = general or {}
    preconditions = preconditions or {}
    templates = templates or []
    dialog = tk.Toplevel(parent)
    dialog.title("Start run details")
    dialog.transient(parent.winfo_toplevel())
    dialog.resizable(False, False)
    body = ttk.Frame(dialog, padding=12)
    body.grid(sticky="nsew")
    body.columnconfigure(0, weight=1)
    template_bar = ttk.Frame(body)
    template_bar.grid(row=0, column=0, sticky="ew", pady=(0, 9))
    template_bar.columnconfigure(1, weight=1)
    ttk.Label(template_bar, text="Use previous run as template:").grid(row=0, column=0, sticky="w")
    template_labels = [item.label for item in templates]
    template_choice = ttk.Combobox(template_bar, values=template_labels, state="readonly", width=46)
    template_choice.grid(row=0, column=1, sticky="ew", padx=(8, 5))
    template_choice.set("Choose a run…")
    tabs = ttk.Notebook(body)
    tabs.grid(row=1, column=0, sticky="nsew")
    general_page = ttk.Frame(tabs, padding=12)
    precondition_page = ttk.Frame(tabs, padding=12)
    conditions_page = ttk.Frame(tabs, padding=12)
    tabs.add(general_page, text="General")
    tabs.add(precondition_page, text="Preconditioning")
    tabs.add(conditions_page, text="Settings")
    general_page.columnconfigure(1, weight=1)
    precondition_page.columnconfigure(1, weight=1)
    conditions_page.columnconfigure(1, weight=1)

    def label(page: ttk.Frame, row: int, caption: str) -> None:
        ttk.Label(page, text=caption).grid(row=row, column=0, sticky="nw", padx=(0, 10), pady=3)

    def entry(page: ttk.Frame, row: int, caption: str, value: str = "") -> ttk.Entry:
        label(page, row, caption)
        field = ttk.Entry(page, width=46)
        field.insert(0, value)
        field.grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)
        return field

    label(general_page, 0, "Run ID preview")
    run_id_label = ttk.Label(general_page, width=52)
    run_id_label.grid(row=0, column=1, columnspan=2, sticky="w", pady=3)
    label(general_page, 1, "Electrolyser ID")
    ttk.Label(general_page, text=electrolyser_id or "No electrolyser").grid(
        row=1, column=1, columnspan=2, sticky="w", pady=3)
    ttk.Label(general_page, text="Change the selection in Operation before starting. "
              "Use Edit there for build details.", wraplength=440).grid(
        row=2, column=1, columnspan=2, sticky="w", pady=(0, 7))
    label(general_page, 3, "Date and time")
    date_label = ttk.Label(general_page)
    date_label.grid(row=3, column=1, columnspan=2, sticky="w", pady=3)
    for row, caption, value in (
        (4, "Operator", operator or "Not entered"),
        (5, "Rig", rig or "Not specified"),
    ):
        label(general_page, row, caption)
        ttk.Label(general_page, text=value).grid(row=row, column=1, columnspan=2, sticky="w", pady=3)
    project = entry(general_page, 6, "Project", general.get("project", ""))
    label(general_page, 7, "Experiment type")
    kind = ttk.Combobox(general_page, values=TYPES, width=43)
    kind.set(current.get("experiment_type", TYPES[0]))
    kind.grid(row=7, column=1, columnspan=2, sticky="ew", pady=3)
    short = entry(general_page, 8, "Short description", description)
    ttk.Label(general_page, text="Used in the generated Run ID; the final time is set when recording starts.",
              wraplength=440).grid(row=9, column=1, columnspan=2, sticky="w")
    label(general_page, 10, "Objective / long description")
    objective = tk.Text(general_page, width=45, height=4, wrap="word")
    objective.insert("1.0", general.get("objective", ""))
    objective.grid(row=10, column=1, columnspan=2, sticky="ew", pady=3)
    repeat = entry(general_page, 12, "Repeat of", general.get("repeat_of", ""))
    protocol = entry(general_page, 13, "Protocol or recipe", general.get("protocol_or_recipe", ""))
    notes_entry = entry(general_page, 14, "Start notes", notes)

    def refresh_id() -> None:
        now = datetime.now(UTC)
        try:
            preview = make_experiment_id(operator, now, short.get().strip())
        except ValueError:
            preview = "Enter operator initials in Operation"
        run_id_label.configure(text=preview)
        date_label.configure(text=now.astimezone().strftime("%d/%m/%Y %H:%M"))

    timer_id = [None]

    def refresh_time() -> None:
        if dialog.winfo_exists():
            refresh_id()
            timer_id[0] = dialog.after(1000, refresh_time)

    def close() -> None:
        if timer_id[0] is not None:
            dialog.after_cancel(timer_id[0])
            timer_id[0] = None
        dialog.destroy()

    short_text = tk.StringVar(master=dialog, value=description)
    short.configure(textvariable=short_text)
    short_text.trace_add("write", lambda *_args: refresh_id())
    refresh_time()

    ttk.Label(precondition_page, text="Preparation before the main operating conditions.",
              wraplength=470).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 9))
    purge_gas = entry(precondition_page, 1, "Purge gas", preconditions.get("purge_gas", ""))
    purge_flow = entry(precondition_page, 2, "Purge flow rate (sccm)",
                       preconditions.get("purge_flow", ""))
    purge_duration = entry(precondition_page, 3, "Purge duration",
                           preconditions.get("purge_duration", ""))
    label(precondition_page, 4, "Break-in procedure")
    break_in = tk.Text(precondition_page, width=45, height=5, wrap="word")
    break_in.insert("1.0", preconditions.get("break_in", current.get("break_in", "")))
    break_in.grid(row=4, column=1, columnspan=2, sticky="ew", pady=3)

    ttk.Label(conditions_page, text="Main part of the run; brief break-in and end tests can be left out.",
              wraplength=470).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 9))
    ttk.Label(conditions_page, text="Main condition").grid(row=1, column=1, sticky="w")
    varied_header = ttk.Label(conditions_page, text="Varied?")
    varied_header.grid(row=1, column=2)
    entries, checks, checkboxes = {}, {}, []
    visible_fields = [item for item in FIELDS
                      if item[0] != "co2_flow" or current.get("values", {}).get("co2_flow")]
    for row, (key, caption, unit) in enumerate(visible_fields, start=2):
        label(conditions_page, row, caption)
        field = ttk.Entry(conditions_page, width=30)
        field.insert(0, current.get("values", {}).get(key, ""))
        field.grid(row=row, column=1, sticky="ew", pady=3)
        entries[key] = field
        flag = tk.BooleanVar(master=dialog, value=key in current.get("varied", []))
        checks[key] = flag
        checkbox = ttk.Checkbutton(conditions_page, variable=flag, takefocus=True)
        checkbox.grid(row=row, column=2, padx=(9, 0))
        checkboxes.append(checkbox)
        ttk.Label(conditions_page, text=unit).grid(row=row, column=3, sticky="w", padx=(5, 0))
    ttk.Label(conditions_page, text="Use a usual value, a range, or leave a field blank.",
              wraplength=470).grid(row=len(visible_fields) + 2, column=0, columnspan=4,
                                   sticky="w", pady=(8, 0))

    pages = {"General": general_page, "Preconditioning": precondition_page,
             "Settings": conditions_page}
    custom_frames = {}
    custom_entries: dict[str, dict[str, ttk.Entry]] = {section: {} for section in pages}
    for section, (page, row) in {
        "General": (general_page, 15),
        "Preconditioning": (precondition_page, 5),
        "Settings": (conditions_page, 100),
    }.items():
        frame = ttk.Frame(page)
        frame.grid(row=row, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        frame.columnconfigure(1, weight=1)
        custom_frames[section] = frame

    def add_custom(section: str, name: str, value: str = "") -> None:
        frame = custom_frames[section]
        row = len(custom_entries[section])
        ttk.Label(frame, text=f"{name}:").grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
        field = ttk.Entry(frame, width=42)
        field.insert(0, value)
        field.grid(row=row, column=1, sticky="ew", pady=3)
        custom_entries[section][name] = field

    def show_custom(section: str, values: object) -> None:
        frame = custom_frames[section]
        for child in frame.winfo_children():
            child.destroy()
        custom_entries[section] = {}
        if isinstance(values, dict):
            for name, value in values.items():
                if isinstance(name, str) and isinstance(value, str):
                    add_custom(section, name, value)

    show_custom("General", general.get("custom"))
    show_custom("Preconditioning", preconditions.get("custom"))
    show_custom("Settings", current.get("custom"))

    def add_field() -> None:
        popup = tk.Toplevel(dialog)
        popup.transient(dialog)
        popup.title("Add run field")
        popup.resizable(False, False)
        form = ttk.Frame(popup, padding=12)
        form.grid()
        ttk.Label(form, text="Tab:").grid(row=0, column=0, sticky="w", pady=3)
        location = ttk.Combobox(form, values=tuple(pages), state="readonly", width=25)
        location.grid(row=0, column=1, pady=3)
        location.set(tabs.tab(tabs.select(), "text"))
        ttk.Label(form, text="Field name:").grid(row=1, column=0, sticky="w", pady=3)
        name = ttk.Entry(form, width=28)
        name.grid(row=1, column=1, pady=3)
        ttk.Label(form, text="Value:").grid(row=2, column=0, sticky="w", pady=3)
        value = ttk.Entry(form, width=28)
        value.grid(row=2, column=1, pady=3)
        error = ttk.Label(form, foreground="red")
        error.grid(row=3, column=0, columnspan=2, sticky="w")

        def add() -> None:
            section, field_name = location.get(), name.get().strip()
            standard = {"General": {"Run ID preview", "Electrolyser ID", "Date and time",
                                    "Operator", "Rig", "Project", "Experiment type",
                                    "Short description", "Objective / long description",
                                    "Repeat of", "Protocol or recipe", "Start notes"},
                        "Preconditioning": {"Purge gas", "Purge flow rate (sccm)",
                                            "Purge duration", "Break-in procedure"},
                        "Settings": {label for _key, label, _unit in FIELDS}}[section]
            if not field_name or field_name.casefold() in {x.casefold() for x in
                                                       (*standard, *custom_entries[section])}:
                error.configure(text="Enter a new field name for this tab.")
                return
            add_custom(section, field_name, value.get())
            tabs.select(pages[section])
            popup.destroy()
            dialog.grab_set()
            custom_entries[section][field_name].focus_set()

        ttk.Button(form, text="Add", command=add).grid(row=4, column=1, sticky="e", pady=(8, 0))
        def cancel_popup() -> None:
            popup.destroy()
            dialog.grab_set()

        popup.protocol("WM_DELETE_WINDOW", cancel_popup)
        popup.bind("<Escape>", lambda _event: cancel_popup())
        name.focus_set()
        popup.grab_set()

    def custom_values(section: str) -> dict[str, str]:
        return {name: value for name, field in custom_entries[section].items()
                if (value := field.get().strip())}

    def toggle(_event=None) -> None:
        sweep = kind.get() == "Parameter sweep"
        if sweep:
            varied_header.grid()
            for checkbox in checkboxes:
                checkbox.grid()
        else:
            varied_header.grid_remove()
            for flag in checks.values():
                flag.set(False)
            for checkbox in checkboxes:
                checkbox.grid_remove()

    kind.bind("<<ComboboxSelected>>", toggle)
    toggle()

    def set_entry(field: ttk.Entry, value: object) -> None:
        field.delete(0, "end")
        field.insert(0, str(value or ""))

    def set_text(field: tk.Text, value: object) -> None:
        field.delete("1.0", "end")
        field.insert("1.0", str(value or ""))

    def show_legacy_flow() -> None:
        if "co2_flow" in entries:
            return
        row = len(visible_fields) + 3
        label(conditions_page, row, "CO₂ flow (older run)")
        field = ttk.Entry(conditions_page, width=30)
        field.grid(row=row, column=1, sticky="ew", pady=3)
        entries["co2_flow"] = field
        flag = tk.BooleanVar(master=dialog, value=False)
        checks["co2_flow"] = flag
        checkbox = ttk.Checkbutton(conditions_page, variable=flag)
        checkbox.grid(row=row, column=2, padx=(9, 0))
        checkboxes.append(checkbox)
        if kind.get() != "Parameter sweep":
            checkbox.grid_remove()
        ttk.Label(conditions_page, text="sccm").grid(row=row, column=3, sticky="w", padx=(5, 0))

    def apply_template(template: RunTemplate) -> None:
        template_general = template.general
        template_preconditions = template.preconditions
        template_conditions = template.conditions
        set_entry(short, template.description)
        set_entry(notes_entry, "")
        set_entry(project, template_general.get("project") or general.get("project", ""))
        set_text(objective, template_general.get("objective"))
        set_entry(repeat, "")
        set_entry(protocol, template_general.get("protocol_or_recipe"))
        set_entry(purge_gas, template_preconditions.get("purge_gas"))
        set_entry(purge_flow, template_preconditions.get("purge_flow"))
        set_entry(purge_duration, template_preconditions.get("purge_duration"))
        set_text(break_in, template_preconditions.get("break_in") or template_conditions.get("break_in"))
        kind.set(template_conditions.get("experiment_type") or TYPES[0])
        values = template_conditions.get("values")
        values = values if isinstance(values, dict) else {}
        if values.get("co2_flow"):
            show_legacy_flow()
        for key, field in entries.items():
            set_entry(field, values.get(key))
        varied = template_conditions.get("varied")
        for key, flag in checks.items():
            flag.set(isinstance(varied, list) and key in varied)
        toggle()
        show_custom("General", template_general.get("custom"))
        show_custom("Preconditioning", template_preconditions.get("custom"))
        show_custom("Settings", template_conditions.get("custom"))
        tabs.select(general_page)

    def load_selected() -> None:
        index = template_choice.current()
        if 0 <= index < len(templates):
            apply_template(templates[index])

    def browse_template() -> None:
        path = filedialog.askopenfilename(
            parent=dialog, title="Choose a previous run's metadata.json",
            initialdir=str(template_root or Path.cwd()),
            filetypes=(("Run metadata", "metadata.json"), ("JSON files", "*.json")),
        )
        if path:
            template = load_run_template(path)
            if template is None:
                template_choice.set("Could not read run metadata")
                return
            apply_template(template)
            template_choice.set(template.label)

    ttk.Button(template_bar, text="Load", command=load_selected).grid(row=0, column=2)
    ttk.Button(template_bar, text="Browse…", command=browse_template).grid(row=0, column=3,
                                                                         padx=(5, 0))
    answer = [None]

    def save() -> None:
        values = {key: value for key, field in entries.items() if (value := field.get().strip())}
        answer[0] = {
            "description": short.get().strip(), "notes": notes_entry.get().strip(),
            "general": {
                "project": project.get().strip(),
                "objective": objective.get("1.0", "end-1c").strip(),
                "repeat_of": repeat.get().strip(),
                "protocol_or_recipe": protocol.get().strip(),
                "rig": rig,
                "custom": custom_values("General"),
            },
            "conditions": {
                "experiment_type": kind.get().strip(), "values": values,
                "varied": [key for key, flag in checks.items() if flag.get()],
                "custom": custom_values("Settings"),
            },
            "preconditions": {
                "purge_gas": purge_gas.get().strip(),
                "purge_flow": purge_flow.get().strip(),
                "purge_duration": purge_duration.get().strip(),
                "break_in": break_in.get("1.0", "end-1c").strip(),
                "custom": custom_values("Preconditioning"),
            },
        }
        close()

    buttons = ttk.Frame(body)
    buttons.grid(row=2, column=0, sticky="e", pady=(9, 0))
    ttk.Button(buttons, text="Add field…", command=add_field).pack(side="left", padx=(0, 20))
    ttk.Button(buttons, text="Cancel", command=close).pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="Continue", command=save).pack(side="left")
    dialog.protocol("WM_DELETE_WINDOW", close)
    dialog.bind("<Escape>", lambda _event: close())
    short.focus_set()
    dialog.grab_set()
    parent.wait_window(dialog)
    return answer[0]


def conditions_extra(data: dict, description: str, general: dict | None = None,
                     preconditions: dict | None = None) -> dict[str, str]:
    extra = {}
    if data:
        extra[METADATA_KEY] = json.dumps(data, ensure_ascii=False)
    if general:
        extra[GENERAL_METADATA_KEY] = json.dumps(general, ensure_ascii=False)
    if preconditions and any(str(value).strip() for value in preconditions.values()):
        extra[PRECONDITION_METADATA_KEY] = json.dumps(preconditions, ensure_ascii=False)
    if description.strip():
        extra["description"] = description.strip()
    return extra
