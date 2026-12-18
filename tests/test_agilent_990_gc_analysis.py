import csv
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from rig_control.data.records import MeasurementRecord
from rig_control.devices.agilent_990_gc.analysis import (
    FARADAY, UMOL_PER_ML, AnalysisInputs, analyse, species_key, unit_factor,
)
from rig_control.devices.agilent_990_gc.configuration import (
    GcConfiguration, GcSettings, PeakSlot, load_settings, settings_to_toml,
)
from rig_control.devices.agilent_990_gc.driver import Agilent990Gc
from rig_control.devices.agilent_990_gc.register_map import load_register_map
from rig_control.devices.agilent_990_gc.simulator import NOMINAL_PEAKS, GcSimulator, SimulatedInputRegisters
from rig_control.devices.agilent_990_gc.store import GcDataStore, read_latest_records
from rig_control.devices.agilent_990_gc.summary import SCHEMA, build_summary
from rig_control.devices.power_supply import PowerSupply
from rig_control.flow.gc_inputs import GcAnalysisInputs
from rig_control.models import Measurement
from rig_control.polling import PollingBatch
from rig_control.rig_profile import DeviceCapability, DeviceRole, RigProfile

WMOD = Path(__file__).parent / "captures" / "agilent_990_gc" / "GC_Modbus_v1.wmod"
MAP = load_register_map(WMOD)
T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


def peak(label, amount, unit="%", detected=True, rt_in_window=None):
    return {"label": label, "enabled": True, "amount": amount if detected else None, "amount_units": unit,
            "detected": detected, "rt_in_window": rt_in_window}


def inputs(**overrides):
    values = dict(flow_sccm=50.0, flow_source="bpr", flow_kind="outlet", current_a=0.5, current_source="psu",
                  co2_inlet_sccm=40.0, co2_inlet_ids=("mfc",), inlet_total_sccm=40.0, outlet_sccm=50.0,
                  outlet_id="bpr")
    return AnalysisInputs(**{**values, **overrides})


def test_fe_and_carbon_balance_match_hand_calculation() -> None:
    result = analyse([peak("H2", 10.0), peak("CO", 5.0), peak("CO2", 60.0), peak("Composite (air)", 1.0)],
                     inputs())
    h2 = result["gases"]["H2"]
    rate = 0.10 * 50.0 * 101325e-6 / (8.314462618 * 298.15) * 1e6
    assert h2["rate_umol_min"] == pytest.approx(rate)
    assert h2["fe_percent"] == pytest.approx(2 * FARADAY * rate * 1e-6 / 60 / 0.5 * 100)
    assert h2["fe_percent"] == pytest.approx(131.46, abs=0.01)
    co = result["gases"]["CO"]
    assert result["total_fe_percent"] == pytest.approx(h2["fe_percent"] + co["fe_percent"])
    balance = result["carbon_balance"]
    assert balance["gases"]["CO2"]["percent_of_co2_in"] == pytest.approx(75.0)
    assert balance["gases"]["CO"]["percent_of_co2_in"] == pytest.approx(6.25)
    assert balance["gases"]["H2"]["percent_of_co2_in"] == pytest.approx(12.5)
    assert balance["gases"]["H2"]["carbon_percent_of_co2_in"] is None
    assert balance["carbon_accounted_percent"] == pytest.approx(81.25)
    assert balance["carbon_unaccounted_percent"] == pytest.approx(18.75)  # Not normalised
    assert balance["outlet_to_inlet_flow_percent"] == pytest.approx(125.0)
    assert "Composite (air)" not in balance["gases"]
    assert result["gases"]["Composite (air)"]["fe_status"] == "Unknown gas (no electron count)"


def test_single_pass_conversion_counts_carbon_products_against_co2_in() -> None:
    result = analyse([peak("H2", 10.0), peak("CO", 5.0), peak("CH4", 1.0), peak("C2H4", 0.5),
                      peak("CO2", 60.0)], inputs())
    balance = result["carbon_balance"]
    # Per product, by carbon: CO 2.5/40, CH4 0.5/40, C2H4 2 x 0.25/40 sccm.
    assert balance["gases"]["CO"]["spc_percent"] == pytest.approx(6.25)
    assert balance["gases"]["CH4"]["spc_percent"] == pytest.approx(1.25)
    assert balance["gases"]["C2H4"]["spc_percent"] == pytest.approx(1.25)
    assert balance["gases"]["CO2"]["spc_percent"] is None and balance["gases"]["H2"]["spc_percent"] is None
    assert balance["single_pass_conversion_percent"] == pytest.approx(8.75)
    assert balance["co2_depletion_percent"] == pytest.approx(25.0)
    assert balance["spc_status"] == "Carbon in CO, CH4, C2H4 / CO2 in"
    # SPC needs no CO2 peak; depletion does.
    no_co2 = analyse([peak("CO", 5.0), peak("CO2", None, detected=False)], inputs())["carbon_balance"]
    assert no_co2["single_pass_conversion_percent"] == pytest.approx(6.25)
    undetected = analyse([peak("CO", None, detected=False), peak("CO2", 60.0)], inputs())["carbon_balance"]
    assert undetected["single_pass_conversion_percent"] == 0.0 and "counted as 0: CO" in undetected["spc_status"]
    unit = analyse([peak("CO", 5.0, unit=""), peak("CO2", 60.0)], inputs())["carbon_balance"]
    assert unit["single_pass_conversion_percent"] is None and unit["spc_status"].startswith("Incomplete: CO")


def test_undetected_gas_counts_as_zero_and_is_listed() -> None:
    result = analyse([peak("H2", 10.0), peak("CO", None, detected=False), peak("CO2", 60.0)], inputs())
    assert result["gases"]["CO"]["fe_percent"] == 0
    assert result["total_fe_percent"] == pytest.approx(result["gases"]["H2"]["fe_percent"])
    assert "counted as 0: CO" in result["total_fe_status"]
    assert result["carbon_balance"]["not_detected"] == ["CO"]
    assert result["carbon_balance"]["carbon_unaccounted_percent"] == pytest.approx(25.0)


def test_missing_unit_flow_or_current_leaves_values_blank_with_reasons() -> None:
    no_unit = analyse([peak("H2", 10.0, unit=""), peak("CO", 5.0), peak("CO2", 60.0)], inputs())
    assert no_unit["gases"]["H2"]["fe_percent"] is None
    assert no_unit["gases"]["H2"]["status"] == "Amount unit not set in GC settings"
    assert no_unit["total_fe_percent"] is None
    no_flow = analyse([peak("H2", 10.0), peak("CO2", 60.0)],
                      inputs(flow_sccm=None, flow_status="no bpr reading near the sample time"))
    assert no_flow["gases"]["H2"]["fe_status"].startswith("Flow unavailable: no bpr reading")
    assert no_flow["carbon_balance"]["carbon_accounted_percent"] is None
    off = analyse([peak("H2", 10.0), peak("CO", 1.0)], inputs(current_a=0.001))
    assert off["gases"]["H2"]["fe_status"] == "Current below 10 mA"
    no_co2_in = analyse([peak("H2", 10.0), peak("CO2", 60.0)], inputs(co2_inlet_sccm=None))
    assert no_co2_in["carbon_balance"]["status"].startswith("CO2 inlet flow unavailable")


def test_units_and_labels() -> None:
    assert unit_factor("ppm") == 1e-6 and unit_factor("mol %") == 0.01 and unit_factor("ug") is None
    assert species_key("C2H4 (ethylene)") == "c2h4" and species_key("co2") == "co2"
    ppm = analyse([peak("H2", 1500.0, "ppm"), peak("CO", 800.0, "ppm")], inputs())
    assert ppm["gases"]["H2"]["mole_fraction"] == pytest.approx(0.0015)
    assert UMOL_PER_ML == pytest.approx(40.874, abs=1e-3)


def test_analysis_settings_round_trip(tmp_path) -> None:
    settings = GcSettings(flow_source="mfm", flow_fallback="none", current_source="psu", averaging_window_s=12,
                          fe_gases=("H2", "CO", "CH4"), co2_inlet_ids=("mfc_wet", "mfc_dry"))
    path = tmp_path / "gc.toml"
    path.write_text(settings_to_toml(settings), encoding="utf-8")
    loaded = load_settings(path)
    assert (loaded.flow_source, loaded.flow_fallback, loaded.current_source, loaded.averaging_window_s,
            loaded.fe_gases, loaded.co2_inlet_ids) == ("mfm", "none", "psu", 12.0, ("H2", "CO", "CH4"),
                                                       ("mfc_wet", "mfc_dry"))
    with pytest.raises(ValueError):
        GcSettings(averaging_window_s=0)
    with pytest.raises(ValueError):
        GcSettings(flow_fallback="auto")


class FakeSupply(PowerSupply):
    def __init__(self):
        pass


FakeSupply.__abstractmethods__ = frozenset()  # Only its type matters here


def rig(*roles):
    profile = RigProfile("rig", "Rig", tuple(DeviceRole(key, key, capability, "simulated") for key, capability in roles))
    devices = {key: (FakeSupply() if capability is DeviceCapability.DC_POWER_SUPPLY else object())
               for key, capability in roles}
    manager = SimpleNamespace(device_ids=tuple(devices), get=devices.__getitem__)
    return GcAnalysisInputs(manager, profile)


def batch(at, **values):
    records = []
    for key, value in values.items():
        device, channel = key.split("__")
        unit = "A" if channel == "current" else "SCCM"
        records.append(MeasurementRecord(device, channel, Measurement(value, unit, at)))
    return PollingBatch(at, at, tuple(records), (), ())


ROLES = (("mfc", DeviceCapability.MASS_FLOW_CONTROLLER), ("bpr", DeviceCapability.BACK_PRESSURE_CONTROLLER),
         ("mfm", DeviceCapability.MASS_FLOW_METER), ("psu", DeviceCapability.DC_POWER_SUPPLY))


def test_inputs_average_before_the_sample_time_and_fall_back_to_the_inlet() -> None:
    history = rig(*ROLES)
    for second in range(0, 120, 2):
        values = {"mfc__mass_flow": 40.0, "psu__current": -0.5 if second < 60 else -1.0}
        if second < 40:
            values["bpr__mass_flow"] = 45.0 + second / 10
        history.observe(batch(T0 + timedelta(seconds=second), **values))
    settings = GcSettings(averaging_window_s=10)
    early = history.inputs(settings, T0 + timedelta(seconds=20))
    assert early.flow_source == "bpr" and early.flow_kind == "outlet"
    assert early.flow_sccm == pytest.approx(46.5)  # Mean of 10-20 s readings
    assert early.current_a == pytest.approx(0.5) and early.current_source == "psu"
    assert early.co2_inlet_sccm == pytest.approx(40.0) and early.outlet_sccm == pytest.approx(early.flow_sccm)
    late = history.inputs(settings, T0 + timedelta(seconds=100))
    assert late.flow_source == "inlet" and late.flow_kind == "inlet" and late.flow_sccm == pytest.approx(40.0)
    assert "used fallback 'inlet'" in late.notes[0]
    assert late.current_a == pytest.approx(1.0)
    strict = history.inputs(GcSettings(averaging_window_s=10, flow_source="bpr", flow_fallback="none"),
                            T0 + timedelta(seconds=100))
    assert strict.flow_sccm is None and "no bpr reading near the sample time" in strict.flow_status
    meter = history.inputs(GcSettings(flow_source="mfm"), T0 + timedelta(seconds=20))
    assert meter.flow_source == "inlet"  # The meter never reported: inlet fallback
    assert history.inputs(settings, None).flow_status == "the run has no sample time"


def gc_with_analysis(tmp_path, run_folder, history):
    settings = GcSettings(slots=tuple(
        PeakSlot(c, p, label, enabled, "ppm") for (c, p, label, enabled) in (
            (1, 1, "H2", True), (1, 2, "CO", True), (1, 3, "CH4", True), (1, 4, "Ch1 spare 4", False),
            (1, 5, "Ch1 spare 5", False), (2, 1, "Composite (air)", True), (2, 2, "CO2", True),
            (2, 3, "H2O", True), (2, 4, "Ch2 spare 4", False), (2, 5, "Ch2 spare 5", False))))
    clock = SimpleNamespace(now=T0 + timedelta(minutes=5), seconds=1000.0)
    simulator = GcSimulator(MAP)
    simulator.post_run_number(95, datetime(2026, 12, 15, 10, 0))
    simulator.post_results(NOMINAL_PEAKS)
    gc = Agilent990Gc(GcConfiguration("gc", wmod_path=str(WMOD)), SimulatedInputRegisters(simulator.registers, MAP),
                      settings_loader=lambda: settings, clock=lambda: clock.now, seconds=lambda: clock.seconds,
                      gc_timezone=UTC)
    gc.attach_store(GcDataStore("gc", tmp_path / "archive", lambda: run_folder))
    gc.attach_analysis(history.analyse)
    return gc, simulator, clock


def test_confirmed_runs_get_fe_channels_analysis_csv_and_a_viewer_summary(tmp_path) -> None:
    history = rig(*ROLES)
    for second in range(0, 900, 2):
        history.observe(batch(T0 + timedelta(seconds=second), mfc__mass_flow=40.0, bpr__mass_flow=42.0,
                              psu__current=0.2 if second < 400 else 0.4))
    run_folder = tmp_path / "TS_2026-12-15_10h00_test"
    gc, simulator, clock = gc_with_analysis(tmp_path, run_folder, history)
    gc.connect()
    channels = {}
    for run, minute in ((96, 3), (97, 6), (98, 9)):
        simulator.post_run_number(run, datetime(2026, 12, 15, 10, minute))
        simulator.post_results(NOMINAL_PEAKS)
        for _ in range(4):
            clock.now += timedelta(seconds=2)
            clock.seconds += 2
            for reading in gc.read_measurements():
                channels[reading.channel] = reading.measurement
        clock.now += timedelta(minutes=3)
    gc.disconnect()
    assert channels["h2_fe"].unit == "%" and channels["h2_fe"].value > 0
    assert "total_fe" in channels and "carbon_accounted" in channels and "co2_percent_of_co2_in" in channels
    assert channels["spc"].value == pytest.approx(channels["co_spc"].value + channels["ch4_spc"].value)
    assert "co2_depletion" in channels
    records = read_latest_records(run_folder / "gc" / "gc-runs.jsonl")
    confirmed = [r for r in records if r["status"] == "confirmed"]
    assert [r["run_number"] for r in confirmed] == [96, 97, 98]
    analysis = confirmed[0]["analysis"]
    assert analysis["inputs"]["flow_source"] == "bpr" and analysis["inputs"]["flow_sccm"] == pytest.approx(42.0)
    expected = 2 * FARADAY * 1500e-6 * 42.0 * UMOL_PER_ML * 1e-6 / 60 / 0.2 * 100
    assert analysis["gases"]["H2"]["fe_percent"] == pytest.approx(expected)
    with (run_folder / "gc" / "gc-analysis.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["run_number"] for row in rows] == ["95", "96", "97", "98"]
    assert float(rows[1]["H2_fe_percent"]) == pytest.approx(expected)
    assert float(rows[1]["single_pass_conversion_percent"]) > 0 and rows[1]["CO_spc_percent"]
    assert (tmp_path / "archive" / "gc" / "gc-analysis_2026-12.csv").exists()

    assert not list((run_folder / "gc").glob("*.gcsummary"))
    assert gc.finalize_summary() == ()
    summary = json.loads((run_folder / "gc" / f"{run_folder.name}.gcsummary").read_text(encoding="utf-8"))
    assert (summary["schema"], summary["version"]) == ("echem-gc-batch.summary", 1) and SCHEMA == summary["schema"]
    assert summary["spc_gases"] == ["CO", "CH4"]
    assert summary["gc_metadata"]["map"]["name"] == "GC_Modbus_v1"
    assert summary["gc_metadata"]["settings"]["analysis"]["fe_gases"] == ["H2", "CO"]
    assert summary["definitions"]["single_pass_conversion_percent"]
    assert summary["batch_title"] == run_folder.name
    assert summary["fe_gases"] == ["H2", "CO"]
    included = summary["injections"]
    assert [i["run_number"] for i in included] == [96, 97, 98]  # Not the run present at startup
    assert all(i["included"] for i in included) and [i["repeat"] for i in included] == [1, 2, 1]
    assert included[0]["gases"]["H2"]["status"] == ""  # Read as good quality by the viewer
    assert included[0]["gases"]["CO"]["status"] == ""
    first = included[0]
    datetime.strptime(first["acquired"], "%d/%m/%Y %H:%M:%S")  # The viewer's format
    assert first["outlet_flow_ml_min"] == pytest.approx(42.0) and first["total_current_ma"] == pytest.approx(200)
    assert first["gases"]["H2"]["fe_percent"] == pytest.approx(expected)
    assert first["gases"]["H2"]["retention_min"] == pytest.approx(49.0 / 60)
    assert first["gases"]["H2"]["concentration_unit"] == "ppm"
    assert first["carbon_balance"]["carbon_accounted_percent"] is not None
    assert "carbon_unaccounted_percent" not in json.dumps(summary)
    assert first["gases"]["H2O"]["concentration"] is None
    assert first["gases"]["H2O"]["height_uv"] > 0
    assert "h2o_amount" not in channels
    assert first["single_pass_conversion_percent"] == pytest.approx(
        first["gases"]["CO"]["spc_percent"] + first["gases"]["CH4"]["spc_percent"])
    assert first["co2_depletion_percent"] is not None and first["gc_state"]["conditions"]
    assert first["flow_source"] == "bpr" and first["run_number"] == 96 and first["raw_registers_hex"]
    assert first["gases"]["H2"]["retention_s"] == pytest.approx(49.0) and first["elapsed_h"] == 0
    balance = summary["balance_summaries"]
    assert [b["injections"] for b in balance] == [2, 1] and balance[0]["single_pass_conversion_percent_n"] == 2
    # Runs 96 and 97 share 200 mA; run 98 is at 400 mA, a new group.
    assert [i["group"] for i in included] == ["Group 1 (200 mA, 40.0 sccm CO2)"] * 2 + [
        "Group 2 (400 mA, 40.0 sccm CO2)"]
    totals = [r for r in summary["repeat_summaries"] if r["gas"] == "Total FE"]
    assert [r["fe_percent_n"] for r in totals] == [2, 1]


def test_summary_of_records_without_analysis_still_opens() -> None:
    record = {"record_id": "a", "status": "confirmed", "run_number": 5,
              "injection_time_pc": "2026-12-15T10:00:00+00:00", "sample_time_pc": "2026-12-15T10:00:00+00:00",
              "peaks": [{"label": "H2", "enabled": True, "detected": True, "amount": 1.0, "amount_units": "%",
                         "rt_s": 48.0, "area": 10.0, "height": 2.0, "rt_in_window": True}]}
    document = build_summary([record], title="t")
    gas = document["injections"][0]["gases"]["H2"]
    assert gas["fe_percent"] is None and gas["fe_status"] == "FE not calculated"
    assert document["injections"][0]["total_fe_percent"] is None
    json.dumps(document, allow_nan=False)


def test_normalised_split_without_flow_or_current_and_zero_hydrogen():
    from rig_control.devices.agilent_990_gc.driver import analysis_channels

    def channels(h2):
        result = analyse([peak("CO", 0.1), h2], inputs(flow_sccm=None, current_a=None))
        return {key: value for key, value, _ in analysis_channels(result)}

    result = channels(peak("H₂", 3000.0, "ppm"))
    assert result["co_normalized"] == pytest.approx(25)
    assert result["h2_normalized"] == pytest.approx(75)
    assert result["co_h2_ratio"] == pytest.approx(1 / 3)
    assert "co_fe" not in result and "h2_fe" not in result
    for absent in (peak("H2", 0), peak("H2", None, detected=False)):
        result = channels(absent)
        assert result["co_normalized"] == 100 and result["h2_normalized"] == 0
        assert "co_h2_ratio" not in result
    assert "co_normalized" not in channels(peak("H2", 30, ""))


@pytest.mark.parametrize("amount,unit", [(950000, "%"), (-1, "ppm"), (1.01, "fraction")])
def test_invalid_amounts_are_blocked_before_rate_and_carbon_balance(amount, unit):
    result = analyse([peak("CO2", amount, unit), peak("CO", amount, unit)], inputs())
    for gas in result["gases"].values():
        assert gas["mole_fraction"] is gas["rate_umol_min"] is gas["fe_percent"] is None
        assert "outside" in gas["status"]
    balance = result["carbon_balance"]
    assert balance["carbon_accounted_percent"] is balance["co2_depletion_percent"] is None
    assert balance["single_pass_conversion_percent"] is None


def test_simulated_mixed_units_match_ppm_and_stay_in_physical_range():
    from rig_control.devices.agilent_990_gc.simulator import CyclingGcSimulator
    settings = GcSettings(slots=(PeakSlot(1, 3, "CH4", amount_unit="%"),
                                 PeakSlot(2, 2, "CO2", amount_unit="%")))
    sim = CyclingGcSimulator(MAP, settings=lambda: settings)
    ppm = CyclingGcSimulator(MAP)
    for index in range(200):
        values = sim._peaks(index)
        expected = ppm._peaks(index)
        for slot in ((1, 3), (2, 2)):
            assert values[slot][0] * 10000 == pytest.approx(expected[slot][0])
        assert 93 < values[2, 2][0] < 97
        assert sum(item[0] for item in expected.values()) < 1_000_000
        result = analyse([peak("CO2", values[2, 2][0]), peak("CH4", values[1, 3][0]),
                          peak("CO", values[1, 2][0], "ppm")], inputs(flow_sccm=40))
        assert 93 < result["carbon_balance"]["carbon_accounted_percent"] < 97
        assert 0.06 < result["carbon_balance"]["single_pass_conversion_percent"] < 0.1


def test_on_demand_summary_requires_a_recording_and_confirmed_injection(tmp_path):
    assert GcDataStore("gc", None).write_summary() == ["No active recording"]
    store = GcDataStore("gc", None, lambda: tmp_path)
    assert "No confirmed" in store.write_summary()[0]
    assert store.write_summary(tmp_path / "gc") == []
    assert not list(tmp_path.rglob("*.gcsummary"))


def test_demo_registers_and_summary_use_the_same_concentrations():
    from rig_control.devices.agilent_990_gc import codes
    from rig_control.devices.agilent_990_gc.simulator import CyclingGcSimulator
    from rig_control.devices.agilent_990_gc.snapshot import GcSnapshot
    from rig_control.devices.agilent_990_gc.tracker import RunTracker

    settings = GcSettings(slots=(PeakSlot(1, 1, "H2", amount_unit="ppm"),
                                 PeakSlot(1, 2, "CO", amount_unit="fraction"),
                                 PeakSlot(1, 3, "CH4", amount_unit="%"),
                                 PeakSlot(2, 2, "CO2", amount_unit="%"),
                                 PeakSlot(2, 3, "H2O", amount_unit="ppm")))
    now = T0.timestamp()
    sim = CyclingGcSimulator(MAP, run_time_s=8, cycle_s=12, clock=lambda: now, settings=lambda: settings)
    tracker = RunTracker(settings)
    for second in range(13):
        now = T0.timestamp() + second
        snap = GcSnapshot.decode(MAP, sim.registers(), datetime.fromtimestamp(now, tz=UTC))
        tracker.feed(snap)
    record = tracker.latest_confirmed
    record.analysis = analyse(record.peak_rows(), inputs())
    summary = build_summary([record.to_dict()], title="demo")
    results = summary["injections"][0]["gases"]
    assert results["H2O"]["concentration"] is None
    assert 30 < results["CH4"]["concentration"] < 50
    assert 750 < results["CO"]["concentration"] < 850
    assert 930000 < results["CO2"]["concentration"] < 970000
    total = sum(g["concentration"] or 0 for g in results.values())
    assert total == pytest.approx(snap.get(codes.SUM_OF_CONCENTRATIONS))
