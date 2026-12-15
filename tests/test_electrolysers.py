import json
import tkinter as tk
from datetime import UTC, date, datetime
from functools import partial

import pytest
from openpyxl import load_workbook

from rig_control.control.service import RigControlService
from rig_control.data.directory_writer import DirectoryExperimentWriter
from rig_control.data.electrolysers import (
    ELECTROLYSER_FILE,
    Electrolyser,
    create_electrolyser,
    latest_by,
    list_electrolysers,
    load_electrolyser,
    make_electrolyser_name,
    next_number,
    parse_name,
    run_folder,
    suggest_name,
    update_electrolyser,
)
from rig_control.data.experiment_naming import existing_recording
from rig_control.devices.manager import DeviceManager
from rig_control.devices.simulated_sensor import SimulatedSensor
from rig_control.experiment_recording import ExperimentRecorder
from rig_control.polling import PollingService
from rig_control.ui.operation.model import OperationViewModel

BUILT = date(2026, 11, 3)
STARTED = datetime(2026, 11, 3, 10, 15, 30).astimezone()


def build(root, name, builder="TPS", **details):
    return create_electrolyser(root, Electrolyser(name=name, builder=builder, built_on=BUILT,
                                                  details=details))


# --- names and numbers ---

def test_name_is_builder_three_digit_number_and_build_month() -> None:
    assert make_electrolyser_name("TPS", 57, BUILT) == "TPS-E057-2026-11"
    assert make_electrolyser_name("T.P.S", 3, BUILT) == "TPS-E003-2026-11"
    assert make_electrolyser_name("TPS", 1000, BUILT) == "TPS-E1000-2026-11"
    assert parse_name("TPS-E057-2026-11") == ("TPS", 57)
    assert parse_name("TPS_2026-11-03_10h15") is None  # A run is never an electrolyser.
    with pytest.raises(ValueError, match="initials"):
        make_electrolyser_name(" ", 1, BUILT)


def test_next_number_follows_the_builders_highest_and_never_reuses(tmp_path) -> None:
    assert next_number(tmp_path, "TPS") == 1
    build(tmp_path, "TPS-E055-2026-09")
    (tmp_path / "TPS-E056-2026-10").mkdir()  # Abandoned, no electrolyser.json: still taken.
    build(tmp_path, "JDS-E090-2026-10", builder="JDS")
    build(tmp_path, "B142")  # Older, hand-named cells are ignored.

    assert next_number(tmp_path, "TPS") == 57
    assert next_number(tmp_path, "tps") == 57
    assert next_number(tmp_path, "JDS") == 91
    assert next_number(tmp_path / "missing", "TPS") == 1


def test_new_build_ids_advance_within_the_day_and_do_not_reuse_letters(tmp_path) -> None:
    day = date(2026, 12, 15)
    assert suggest_name(tmp_path, "T.P.S", day) == "TPS-E261215A"
    (tmp_path / "TPS-E261215A").mkdir()
    (tmp_path / "TPS-E261215C").mkdir()
    assert suggest_name(tmp_path, "tps", day) == "TPS-E261215D"
    assert suggest_name(tmp_path, "TPS", date(2026, 12, 16)) == "TPS-E261216A"


# --- the record ---

def test_record_round_trips_and_keeps_fields_it_does_not_know(tmp_path) -> None:
    folder = build(tmp_path, "TPS-E001-2026-11", membrane="N115", **{"Membrane batch": "L42"})
    data = json.loads((folder / ELECTROLYSER_FILE).read_text(encoding="utf-8"))
    data["added_later"] = {"rigorous": True}
    (folder / ELECTROLYSER_FILE).write_text(json.dumps(data), encoding="utf-8")

    loaded = load_electrolyser(folder)
    assert loaded is not None
    assert (loaded.builder, loaded.built_on, loaded.number) == ("TPS", BUILT, 1)
    assert loaded.details == {"membrane": "N115", "Membrane batch": "L42"}
    update_electrolyser(tmp_path, loaded, by="TPS", change="tightened")
    assert json.loads((folder / ELECTROLYSER_FILE).read_text(encoding="utf-8"))["added_later"] == {
        "rigorous": True}


def test_nothing_but_the_name_is_compulsory(tmp_path) -> None:
    folder = create_electrolyser(tmp_path, Electrolyser(name="TPS-E001-2026-11"))
    loaded = load_electrolyser(folder)
    assert loaded is not None and loaded.details == {} and loaded.built_on is None


@pytest.mark.parametrize("name, problem", [
    ("", "name"), ("No-electrolyser", "kept for runs"), ("TPS_E001", "underscores"),
])
def test_unusable_names_are_refused(tmp_path, name, problem) -> None:
    with pytest.raises(ValueError, match=problem):
        create_electrolyser(tmp_path, Electrolyser(name=name))


def test_an_existing_electrolyser_is_never_overwritten(tmp_path) -> None:
    build(tmp_path, "TPS-E001-2026-11", membrane="N115")
    with pytest.raises(FileExistsError):
        build(tmp_path, "TPS-E001-2026-11", membrane="other")
    assert load_electrolyser(tmp_path / "TPS-E001-2026-11").details == {"membrane": "N115"}


def test_a_copy_keeps_the_build_details_but_not_the_notes(tmp_path) -> None:
    build(tmp_path, "TPS-E001-2026-10", membrane="N115", notes="leaked at 2 bar",
          membrane_qc="Concern", membrane_qc_details="Small crease at edge",
          **{"Membrane batch": "L42"})
    build(tmp_path, "TPS-E002-2026-11", membrane="N117")
    build(tmp_path, "JDS-E009-2026-11", builder="JDS", membrane="other")
    found = list_electrolysers(tmp_path)

    latest = latest_by(found, "TPS")
    assert latest is not None and latest.name == "TPS-E002-2026-11"
    copy = found[1].copied_as("TPS-E003-2026-11", "TPS", BUILT)
    assert copy.details == {"membrane": "N115", "Membrane batch": "L42"}
    assert copy.copied_from == "TPS-E001-2026-10"
    assert latest_by(found, "XYZ") is None


def test_changes_are_logged_and_retired_cells_leave_the_list(tmp_path) -> None:
    build(tmp_path, "TPS-E001-2026-11", membrane="N115")
    original = load_electrolyser(tmp_path / "TPS-E001-2026-11")

    assert update_electrolyser(tmp_path, original, by="TPS") == original  # Nothing changed.
    from dataclasses import replace
    updated = update_electrolyser(
        tmp_path, replace(original, details={"membrane": "N117"}, retired=True),
        by="TPS", change="membrane replaced",
    )

    assert [(entry["by"], entry["change"], entry["fields"]) for entry in updated.history] == [
        ("TPS", "membrane replaced", "membrane, retired")]
    assert list_electrolysers(tmp_path) == []
    assert [item.name for item in list_electrolysers(tmp_path, include_retired=True)] == [
        "TPS-E001-2026-11"]
    assert next_number(tmp_path, "TPS") == 2


def test_runs_are_filed_in_their_electrolyser(tmp_path) -> None:
    assert run_folder(tmp_path, "TPS-E001-2026-11") == tmp_path / "TPS-E001-2026-11"
    assert run_folder(tmp_path, "") == tmp_path / "No-electrolyser"
    assert run_folder(tmp_path, None) == tmp_path / "No-electrolyser"


# --- recordings ---

def make_model():
    manager = DeviceManager()
    manager.register(SimulatedSensor("probe", 25.0, "degC"))
    recorder = ExperimentRecorder(writer_factory=partial(
        DirectoryExperimentWriter, live_export_interval_seconds=0))
    polling = PollingService(manager, interval_seconds=60.0, batch_handler=recorder.record_batch)
    model = OperationViewModel(manager, polling, recorder, RigControlService(manager),
                               profile_id="simulation")
    model.start_monitoring()
    return model


def test_a_run_carries_its_electrolysers_details_as_they_were(tmp_path) -> None:
    build(tmp_path, "TPS-E001-2026-11", membrane="N115", active_area_cm2="5")
    model = make_model()
    try:
        assert model.start_recording(operator="TPS", output_directory=tmp_path, started_at=STARTED,
                                     electrolyser_id="TPS-E001-2026-11").succeeded
        model.stop_recording()
    finally:
        model.shutdown()
    # Editing the cell afterwards does not change what the run recorded.
    from dataclasses import replace
    update_electrolyser(tmp_path, replace(load_electrolyser(tmp_path / "TPS-E001-2026-11"),
                                          details={"membrane": "N117"}), by="TPS")

    run = tmp_path / "TPS-E001-2026-11" / "TPS_2026-11-03_10h15"
    metadata = json.loads((run / "metadata.json").read_text(encoding="utf-8"))
    assert json.loads(metadata["extra"]["electrolyser_json"])["details"]["membrane"] == "N115"
    workbook = load_workbook(run / f"{run.name}.xlsx", read_only=True)
    try:
        overview = {row[0]: row[1] for row in workbook["Overview"].values if len(row) > 1}
    finally:
        workbook.close()
    assert overview["Electrolyser: Membrane"] == "N115"
    assert overview["Electrolyser build date"] == "2026-11-03"
    assert "extra.electrolyser_json" not in overview


def test_manual_and_recipe_runs_are_named_and_filed_the_same(tmp_path) -> None:
    build(tmp_path, "TPS-E001-2026-11")
    model = make_model()
    try:
        details = dict(operator="TPS", output_directory=tmp_path, started_at=STARTED,
                       description="humidity", electrolyser_id="TPS-E001-2026-11", notes="n")
        manual_root, manual = model.plan_recording(**details)
        recipe_root, recipe = model.plan_recording(**details, experiment_type="recipe")
    finally:
        model.shutdown()

    assert manual_root == recipe_root == tmp_path / "TPS-E001-2026-11"
    assert manual.experiment_id == recipe.experiment_id == "TPS_2026-11-03_10h15_humidity"
    assert (manual.experiment_type, recipe.experiment_type) == ("manual", "recipe")
    assert dict(manual.extra) == dict(recipe.extra)  # Profile, calibrations, build details.
    assert "rig_profile_id" in recipe.extra and "electrolyser_json" in recipe.extra


def test_planning_refuses_a_run_that_cannot_be_named(tmp_path) -> None:
    model = make_model()
    try:
        with pytest.raises(ValueError, match="initials"):
            model.plan_recording(operator=" ", output_directory=tmp_path, started_at=STARTED)
        with pytest.raises(ValueError, match="output folder"):
            model.plan_recording(operator="TPS", output_directory=" ", started_at=STARTED)
    finally:
        model.shutdown()


def test_a_recipe_replaces_an_old_recording_only_when_it_can_start(tmp_path) -> None:
    from tests.test_recipes import make_runner
    from rig_control.recipes import Recipe, WaitStep

    model = make_model()
    try:
        assert model.start_recording(operator="TPS", output_directory=tmp_path,
                                     started_at=STARTED).succeeded
        root, metadata = model.plan_recording(operator="TPS", output_directory=tmp_path,
                                              started_at=STARTED, experiment_type="recipe")
        runner, _supply, _mfc = make_runner()
        runner._recorder = model._experiment_recorder
        with pytest.raises(RuntimeError, match="recording is still running"):
            runner.start(Recipe("r", steps=(WaitStep(0),)), recording_root=root,
                         metadata=metadata, replace_existing=True)
        assert existing_recording(root, metadata.experiment_id) is not None  # Kept.

        model.stop_recording()
        runner.start(Recipe("r", steps=(WaitStep(0),)), recording_root=root,
                     metadata=metadata, replace_existing=True)
        runner.join(5)
    finally:
        model.shutdown()
    recorded = json.loads((root / metadata.experiment_id / "metadata.json").read_text(encoding="utf-8"))
    assert recorded["experiment_type"] == "recipe"


# --- the form ---

@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    try:
        yield window
    finally:
        window.destroy()


def test_new_build_form_starts_blank_and_can_copy_a_previous_build(root, tmp_path) -> None:
    from rig_control.ui.operation.electrolyser_dialog import ElectrolyserDialog

    build(tmp_path, "TPS-E056-2026-10", membrane="N115", notes="old notes")
    build(tmp_path, "JDS-E002-2026-10", builder="JDS", membrane="JDS membrane")
    saved = []
    dialog = ElectrolyserDialog(root, tmp_path, operator="TPS", on_saved=saved.append, today=BUILT)
    try:
        assert dialog._name.get() == "TPS-E261103A"
        assert dialog._source.get() == "(new build; start blank)"
        assert dialog.details() == {}
        assert [dialog._tabs.tab(tab, "text") for tab in dialog._tabs.tabs()] == [
            "General", "Electrodes", "Membrane", "Assembly"]
        assert dialog._detail_entries["cathode_qc"].get() == "Not Specified"
        assert dialog._detail_entries["anode_qc"].get() == "Not Specified"

        # Another builder changes the ID suggestion; copying is an explicit choice.
        dialog._builder.delete(0, "end"); dialog._builder.insert(0, "JDS")
        dialog._builder_or_date_typed()
        assert dialog._name.get() == "JDS-E261103A"
        assert dialog.details() == {}
        dialog._builder.delete(0, "end"); dialog._builder.insert(0, "TPS")
        dialog._builder_or_date_typed()
        dialog._source.set("TPS-E056-2026-10")
        dialog._fill_details()
        assert dialog.details() == {"membrane": "N115"}

        dialog._detail_entries["anode_loading"].insert(0, "2.0")
        dialog._detail_entries["cathode_id"].insert(0, "C-42")
        dialog._detail_entries["assembly_qc"].set("Minor")
        dialog._qc_notes["assembly_qc"][0].insert("1.0", "Retorqued after leak check")
        dialog._add_detail_row("custom.Cathode.Spray date", "Spray date", "Cathode", "2026-11-01")
        dialog._save()
    finally:
        dialog.close()

    assert [item.name for item in saved] == ["TPS-E261103A"]
    created = load_electrolyser(tmp_path / "TPS-E261103A")
    assert created.details == {"membrane": "N115", "anode_loading": "2.0",
                               "cathode_id": "C-42", "assembly_qc": "Minor",
                               "assembly_qc_details": "Retorqued after leak check",
                               "custom.Cathode.Spray date": "2026-11-01"}
    assert (created.copied_from, created.built_on) == ("TPS-E056-2026-10", BUILT)


def test_qc_details_appear_only_for_a_selected_flag(root, tmp_path) -> None:
    from rig_control.ui.operation.electrolyser_dialog import ElectrolyserDialog

    dialog = ElectrolyserDialog(root, tmp_path, operator="TPS", on_saved=lambda _item: None,
                                today=BUILT)
    try:
        for key in ("general_qc", "cathode_qc", "anode_qc", "membrane_qc", "assembly_qc"):
            flag = dialog._detail_entries[key]
            note, panel = dialog._qc_notes[key]
            assert flag.get() == "Not Specified"
            assert not panel.grid_info()
            flag.set("Minor")
            flag.event_generate("<<ComboboxSelected>>")
            assert panel.grid_info()
            note.insert("1.0", f"Issue with {key}")
            assert dialog.details()[f"{key}_details"] == f"Issue with {key}"
            for issue in ("Severe", "Failure"):
                flag.set(issue)
                flag.event_generate("<<ComboboxSelected>>")
                assert panel.grid_info()
            flag.set("None")
            flag.event_generate("<<ComboboxSelected>>")
            assert not panel.grid_info()
            assert dialog.details()[key] == "None"
            assert f"{key}_details" not in dialog.details()
            flag.set("Not Specified")
            flag.event_generate("<<ComboboxSelected>>")
            assert not panel.grid_info()
            assert key not in dialog.details()
    finally:
        dialog.close()


def test_legacy_qc_values_open_with_the_new_choices(root, tmp_path) -> None:
    from rig_control.ui.operation.electrolyser_dialog import ElectrolyserDialog

    folder = build(tmp_path, "TPS-E001-2026-11", general_qc="Pass",
                   cathode_qc="Concern", cathode_qc_details="Edge damage",
                   membrane_qc="Fail")
    dialog = ElectrolyserDialog(root, tmp_path, operator="TPS", on_saved=lambda _item: None,
                                existing=load_electrolyser(folder))
    try:
        assert dialog._detail_entries["general_qc"].get() == "None"
        assert not dialog._qc_notes["general_qc"][1].grid_info()
        assert dialog._detail_entries["cathode_qc"].get() == "Minor"
        assert dialog._qc_notes["cathode_qc"][1].grid_info()
        assert dialog.details()["cathode_qc_details"] == "Edge damage"
        assert dialog._detail_entries["membrane_qc"].get() == "Failure"
    finally:
        dialog.close()


def test_operation_lists_electrolysers_fills_the_area_and_files_the_run(root, tmp_path, monkeypatch) -> None:
    from rig_control.ui.operation.window import OperationWindow

    build(tmp_path, "TPS-E001-2026-11", active_area_cm2="5", project="Catalyst screening")
    build(tmp_path, "TPS-E002-2026-11")
    monkeypatch.setattr("rig_control.ui.operation.window.RunReviewDialog", lambda *args, **kwargs: None)
    monkeypatch.setattr("rig_control.ui.operation.window.edit_run_details", lambda *args, **kwargs: {
        "description": "", "notes": "", "conditions": {"experiment_type": "Fixed conditions",
                                                    "values": {}, "varied": [], "break_in": ""}})
    model = make_model()
    window = OperationWindow(root, model, profile_name="test", default_output_directory=str(tmp_path))
    try:
        window._entries["operator"].insert(0, "TPS")
        box = window._entries["electrolyser"]
        assert tuple(box.cget("values")) == ("No-electrolyser", "TPS-E001-2026-11", "TPS-E002-2026-11")
        assert window.recording_preview().startswith("No-electrolyser / TPS_")

        box.set("TPS-E001-2026-11"); window._electrolyser_chosen()
        assert "area" not in window._entries and model.cell_area.cm2 == 5.0
        assert window._run_general["project"] == "Catalyst screening"
        assert window.recording_preview().startswith("TPS-E001-2026-11 / TPS_")
        assert window.recording_details()["electrolyser"] == "TPS-E001-2026-11"
        box.set("TPS-E002-2026-11"); window._electrolyser_chosen()
        assert model.cell_area.cm2 is None  # Never carried over from another build.
        box.set("TPS-E001-2026-11"); window._electrolyser_chosen()

        window._run_operation_action = lambda _description, action: action()
        window._toggle_recording()
        assert model.is_recording
        assert model.experiment_directory.parent == tmp_path / "TPS-E001-2026-11"
        window._update_display()
        assert str(box.cget("state")) == "disabled"
        model.stop_recording()
    finally:
        model.shutdown()


def test_edit_form_logs_what_changed(root, tmp_path) -> None:
    from rig_control.ui.operation.electrolyser_dialog import ElectrolyserDialog

    build(tmp_path, "TPS-E001-2026-11", membrane="N115")
    saved = []
    dialog = ElectrolyserDialog(root, tmp_path, operator="JDS", on_saved=saved.append,
                                existing=load_electrolyser(tmp_path / "TPS-E001-2026-11"))
    try:
        dialog._detail_entries["membrane"].delete(0, "end")
        dialog._detail_entries["membrane"].insert(0, "N117")
        dialog._change.insert(0, "membrane replaced")
        dialog._save()
    finally:
        dialog.close()

    history = load_electrolyser(tmp_path / "TPS-E001-2026-11").history
    assert [(entry["by"], entry["change"]) for entry in history] == [("JDS", "membrane replaced")]
    assert saved[0].details == {"membrane": "N117"}
