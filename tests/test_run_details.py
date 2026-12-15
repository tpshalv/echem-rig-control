import json
import tkinter as tk

from openpyxl import load_workbook

from rig_control.ui.operation.run_details import conditions_extra, format_conditions
from tests.test_electrolysers import STARTED, make_model


def test_run_details_are_requested_at_start_on_both_operation_layouts(tmp_path, monkeypatch):
    from rig_control.ui.operation.window import OperationWindow
    from rig_control.ui.operation.window_v2 import OperationWindowV2

    calls = []
    def answer(parent, current, *, electrolyser_id, operator, rig, general,
               preconditions, description, notes, templates, template_root):
        calls.append((current, electrolyser_id, operator, rig, description, notes))
        return {"description": "Long run", "notes": "At room temperature",
                "general": {"project": "Catalyst screening", "objective": "Compare flow rates",
                            "repeat_of": "",
                            "protocol_or_recipe": "Stability v3", "rig": rig},
                "preconditions": {"purge_gas": "CO2", "purge_flow": "100",
                                  "purge_duration": "30 min", "break_in": "Ramp to 100 mA/cm²"},
                "conditions": {"experiment_type": "Fixed conditions",
                               "values": {"current_density": "100", "wet_co2_flow": "80",
                                          "dry_co2_flow": "20",
                                          "back_pressure": "1.5", "cell_temperature": "RT"},
                               "varied": []}}
    monkeypatch.setattr("rig_control.ui.operation.window.edit_run_details", answer)
    for window_type in (OperationWindow, OperationWindowV2):
        root = tk.Tk()
        root.withdraw()
        model = make_model()
        try:
            window = window_type(root, model, profile_name="test", default_output_directory=str(tmp_path))
            assert "area" not in window._entries
            assert "description" not in window._entries
            assert window._ask_run_details(root) is not None
            values = window._current_run_conditions()["values"]
            assert values == {"current_density": "100", "wet_co2_flow": "80",
                              "dry_co2_flow": "20",
                              "back_pressure": "1.5", "cell_temperature": "RT"}
            assert window.recording_details()["description"] == "Long run"
            assert window._run_general["project"] == "Catalyst screening"
            assert window._run_preconditions["purge_flow"] == "100"
        finally:
            model.shutdown()
            root.destroy()
    assert len(calls) == 2
    assert all(call[1] == "" for call in calls)
    assert all(call[3] == "test" for call in calls)


def test_run_dialog_has_general_preconditioning_and_conditions_tabs():
    from tkinter import ttk
    from rig_control.ui.operation.run_details import edit_run_details

    root = tk.Tk()
    root.withdraw()

    def widgets(parent):
        for child in parent.winfo_children():
            yield child
            yield from widgets(child)

    callback_errors = []

    def fill_dialog():
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        try:
            all_widgets = list(widgets(dialog))
            tabs = next(widget for widget in all_widgets if isinstance(widget, ttk.Notebook))
            assert [tabs.tab(tab, "text") for tab in tabs.tabs()] == [
                "General", "Preconditioning", "Settings"]
            labels = [widget.cget("text") for widget in all_widgets if isinstance(widget, ttk.Label)]
            assert "TPS-E261215A" in labels
            assert any("Change the selection in Operation" in text for text in labels)
            assert "Rig 2" in labels

            def field(caption):
                caption_widget = next(widget for widget in all_widgets if isinstance(widget, ttk.Label)
                                      and widget.cget("text") == caption)
                row = caption_widget.grid_info()["row"]
                return next(widget for widget in caption_widget.master.winfo_children()
                            if isinstance(widget, (ttk.Entry, tk.Text))
                            and widget.grid_info().get("row") == row)

            field("Short description").insert(0, "Flow study")
            run_id_caption = next(widget for widget in all_widgets if isinstance(widget, ttk.Label)
                                  and widget.cget("text") == "Run ID preview")
            run_id_value = next(widget for widget in run_id_caption.master.winfo_children()
                                if isinstance(widget, ttk.Label) and widget.grid_info().get("row") == 0
                                and widget is not run_id_caption)
            assert "Flow-study" in run_id_value.cget("text")
            field("Objective / long description").insert("1.0", "Compare reduced gas flow over 60 hours")
            assert "Experiment series" not in labels
            field("Purge gas").insert(0, "CO2")
            field("Purge flow rate (sccm)").insert(0, "100")
            field("Purge duration").insert(0, "30 min")
            field("Break-in procedure").insert("1.0", "Hold at 20 mA/cm² overnight, then ramp")
            field("Wet CO₂ flow").insert(0, "80")
            field("Dry CO₂ flow").insert(0, "20")
            next(widget for widget in all_widgets if isinstance(widget, ttk.Button)
                 and widget.cget("text") == "Continue").invoke()
        except Exception as error:
            callback_errors.append(error)
            dialog.destroy()

    try:
        root.after(10, fill_dialog)
        result = edit_run_details(root, {}, electrolyser_id="TPS-E261215A",
                                  operator="TPS", rig="Rig 2", general={"project": "Catalyst screening"})
        assert not callback_errors, callback_errors
        assert result["preconditions"]["break_in"] == "Hold at 20 mA/cm² overnight, then ramp"
        assert result["general"]["project"] == "Catalyst screening"
        assert result["general"]["objective"] == "Compare reduced gas flow over 60 hours"
        assert "experiment_series" not in result["general"]
        assert result["conditions"]["values"]["wet_co2_flow"] == "80"
        assert result["conditions"]["values"]["dry_co2_flow"] == "20"
    finally:
        root.destroy()


def test_previous_run_template_copies_fields_into_their_tabs(tmp_path):
    from tkinter import ttk
    from rig_control.data.run_templates import list_run_templates
    from rig_control.ui.operation.run_details import edit_run_details

    run = tmp_path / "TPS-E261210A" / "TPS_2026-12-10_09h30_flow-study"
    run.mkdir(parents=True)
    metadata = {
        "experiment_id": run.name, "started_at": "2026-12-10T09:30:00+00:00",
        "operator": "TPS", "electrolyser_id": "TPS-E261210A", "notes": "Old run note",
        "extra": {
            "description": "Flow study",
            "run_general_json": json.dumps({"project": "Catalyst screening",
                                            "objective": "Compare flows",
                                            "protocol_or_recipe": "Stability v3",
                                            "custom": {"Cell position": "Left"}}),
            "run_preconditions_json": json.dumps({"purge_flow": "100",
                                                   "break_in": "Ramp over 1 h",
                                                   "custom": {"Purge pressure": "1.2 bara"}}),
            "run_conditions_json": json.dumps({"experiment_type": "Parameter sweep",
                                                "values": {"wet_co2_flow": "80"},
                                                "varied": ["wet_co2_flow"],
                                                "custom": {"Humidifier setpoint": "25 C"}}),
        },
    }
    (run / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    templates = list_run_templates(tmp_path)
    assert len(templates) == 1 and templates[0].run_id == run.name

    root = tk.Tk()
    root.withdraw()
    errors = []

    def widgets(parent):
        for child in parent.winfo_children():
            yield child
            yield from widgets(child)

    def load_and_save():
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        try:
            descendants = list(widgets(dialog))
            choice = next(widget for widget in descendants if isinstance(widget, ttk.Combobox)
                          and templates[0].label in widget.cget("values"))
            choice.current(0)
            next(widget for widget in descendants if isinstance(widget, ttk.Button)
                 and widget.cget("text") == "Load").invoke()
            next(widget for widget in descendants if isinstance(widget, ttk.Button)
                 and widget.cget("text") == "Continue").invoke()
        except Exception as error:
            errors.append(error)
            dialog.destroy()

    try:
        root.after(10, load_and_save)
        result = edit_run_details(root, {}, operator="NEW", electrolyser_id="NEW-E261215A",
                                  rig="Rig 2", templates=templates, template_root=tmp_path)
        assert not errors, errors
        assert result["description"] == "Flow study"
        assert result["notes"] == ""  # A previous run's notes are not reused.
        assert result["general"]["project"] == "Catalyst screening"
        assert result["general"]["repeat_of"] == ""
        assert result["general"]["rig"] == "Rig 2"
        assert result["general"]["custom"] == {"Cell position": "Left"}
        assert result["preconditions"]["break_in"] == "Ramp over 1 h"
        assert result["preconditions"]["custom"] == {"Purge pressure": "1.2 bara"}
        assert result["conditions"]["values"]["wet_co2_flow"] == "80"
        assert result["conditions"]["varied"] == ["wet_co2_flow"]
        assert result["conditions"]["custom"] == {"Humidifier setpoint": "25 C"}
    finally:
        root.destroy()


def test_add_field_attaches_values_to_the_selected_run_tab():
    from tkinter import ttk
    from rig_control.ui.operation.run_details import edit_run_details

    root = tk.Tk()
    root.withdraw()
    errors = []

    def widgets(parent):
        for child in parent.winfo_children():
            yield child
            yield from widgets(child)

    def fill():
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        try:
            for section, name, value in (("General", "Lab notebook", "Book 3"),
                                         ("Preconditioning", "Purge line", "A"),
                                         ("Settings", "Sweep order", "Random")):
                next(widget for widget in widgets(dialog) if isinstance(widget, ttk.Button)
                     and widget.cget("text") == "Add field…").invoke()
                popup = next(child for child in dialog.winfo_children() if isinstance(child, tk.Toplevel))
                popup_widgets = list(widgets(popup))
                next(widget for widget in popup_widgets if isinstance(widget, ttk.Combobox)).set(section)
                fields = {widget.grid_info().get("row"): widget for widget in popup_widgets
                          if type(widget) is ttk.Entry}
                fields[1].insert(0, name)
                fields[2].insert(0, value)
                next(widget for widget in popup_widgets if isinstance(widget, ttk.Button)
                     and widget.cget("text") == "Add").invoke()
            next(widget for widget in widgets(dialog) if isinstance(widget, ttk.Button)
                 and widget.cget("text") == "Continue").invoke()
        except Exception as error:
            errors.append(error)
            dialog.destroy()

    try:
        root.after(10, fill)
        result = edit_run_details(root, {}, operator="TPS")
        assert not errors, errors
        assert result["general"]["custom"] == {"Lab notebook": "Book 3"}
        assert result["preconditions"]["custom"] == {"Purge line": "A"}
        assert result["conditions"]["custom"] == {"Sweep order": "Random"}
    finally:
        root.destroy()


def test_run_id_preview_updates_when_the_minute_changes(monkeypatch):
    from datetime import UTC, datetime
    from tkinter import ttk
    from rig_control.ui.operation import run_details

    real_datetime = datetime
    calls = [0]

    class Clock:
        @staticmethod
        def now(_zone):
            calls[0] += 1
            minute = 30 if calls[0] == 1 else 31
            return real_datetime(2026, 12, 15, 9, minute, tzinfo=UTC)

    monkeypatch.setattr(run_details, "datetime", Clock)
    root = tk.Tk()
    root.withdraw()
    errors = []

    def inspect():
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        try:
            def descendants(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from descendants(child)

            labels = list(descendants(dialog))
            run_id = next(widget for widget in labels if isinstance(widget, ttk.Label)
                          and "TPS_2026-12-15_" in widget.cget("text"))
            assert "09h31" in run_id.cget("text")
            next(widget for widget in labels if isinstance(widget, ttk.Button)
                 and widget.cget("text") == "Cancel").invoke()
        except Exception as error:
            errors.append(error)
            dialog.destroy()

    try:
        root.after(1100, inspect)
        assert run_details.edit_run_details(root, {}, operator="TPS") is None
        assert not errors, errors
        assert calls[0] >= 2
    finally:
        root.destroy()


def test_cancelled_run_details_do_not_start_manual_recording(tmp_path, monkeypatch):
    from rig_control.ui.operation.window import OperationWindow
    from rig_control.ui.operation.window_v2 import OperationWindowV2

    calls = []
    monkeypatch.setattr("rig_control.ui.operation.window.edit_run_details",
                        lambda *args, **kwargs: calls.append(True))
    for window_type in (OperationWindow, OperationWindowV2):
        root = tk.Tk()
        root.withdraw()
        model = make_model()
        try:
            window = window_type(root, model, profile_name="test",
                                 default_output_directory=str(tmp_path))
            window._entries["operator"].insert(0, "TPS")
            window._toggle_recording()
            assert not model.is_recording
        finally:
            model.shutdown()
            root.destroy()
    assert len(calls) == 2


def test_main_conditions_survive_recording_and_export(tmp_path):
    conditions = {
        "experiment_type": "Parameter sweep",
        "values": {"current_density": "100-300", "wet_co2_flow": "80", "dry_co2_flow": "20",
                   "back_pressure": "1.5", "cell_temperature": "RT"},
        "varied": ["current_density"],
        "custom": {"Sweep order": "Random"},
    }
    general = {"rig": "Rig 2", "project": "Catalyst screening",
               "objective": "Investigate effect of reduced gas flow",
               "repeat_of": "TPS_2026-12-10_09h30_flow-study",
               "protocol_or_recipe": "Standard stability v3",
               "custom": {"Lab notebook": "Book 3"}}
    preconditions = {"purge_gas": "CO2", "purge_flow": "100", "purge_duration": "30 min",
                     "break_in": "Hold at 20 mA/cm² overnight, then ramp",
                     "custom": {"Purge line": "A"}}
    assert "Current density 100-300" in format_conditions(conditions)
    model = make_model()
    try:
        assert model.start_recording(
            operator="TPS", output_directory=tmp_path, started_at=STARTED,
            description="Long current sweep",
            extra=conditions_extra(conditions, "Long current sweep", general, preconditions),
        ).succeeded
        model.stop_recording()
    finally:
        model.shutdown()
    run = next((tmp_path / "No-electrolyser").iterdir())
    metadata = json.loads((run / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["extra"]["description"] == "Long current sweep"
    assert json.loads(metadata["extra"]["run_conditions_json"]) == conditions
    assert json.loads(metadata["extra"]["run_general_json"]) == general
    assert json.loads(metadata["extra"]["run_preconditions_json"]) == preconditions
    workbook = load_workbook(run / f"{run.name}.xlsx", read_only=True)
    try:
        rows = {row[0]: row[1] for row in workbook["Overview"].values if len(row) > 1}
    finally:
        workbook.close()
    assert rows["Experiment type"] == "Parameter sweep"
    assert rows["Main: Current density"] == "100-300 mA/cm² (varied)"
    assert rows["Main: Wet CO₂ flow"] == "80 sccm"
    assert rows["Main: Dry CO₂ flow"] == "20 sccm"
    assert rows["Main: Back pressure"] == "1.5 bar(a)"
    assert rows["Objective / long description"] == general["objective"]
    assert rows["Project"] == general["project"]
    assert rows["Break-in procedure"] == preconditions["break_in"]
    assert rows["Short description"] == "Long current sweep"
    assert rows["General: Lab notebook"] == "Book 3"
    assert rows["Preconditioning: Purge line"] == "A"
    assert rows["Settings: Sweep order"] == "Random"
    assert "extra.run_conditions_json" not in rows
    assert "extra.run_general_json" not in rows
