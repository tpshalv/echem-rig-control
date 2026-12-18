"""GC results as a ``.gcsummary`` file for the echem viewer.

Schema ``echem-gc-batch.summary`` version 1: the GC batch processor's layout,
so a viewer reading those files reads these. Every key of that layout is
filled the same way; everything else the rig knows about a run is added as
further keys (marked "rig" below), so nothing needs the raw records to plot:

Per injection (one per confirmed GC run)
    Layout: file, acquired, elapsed_h, instrument, source_format, group,
    repeat, condition, included, outlet_flow_ml_min, total_current_ma,
    total_fe_percent, gases.
    Rig: run number and record ID; every timestamp (GC clock, PC clock,
    sample time) and the clock offset; the flow and current used, where from
    and over which window; total FE status; single-pass conversion (SPC),
    CO2 depletion and the full carbon balance; the GC's state at the run
    (calibration, alarms, temperatures and pressures); map, settings and
    analysis versions; the raw registers.

Per gas
    Layout: fe_percent, counted_in_total_fe, area_uv_min, height_uv,
    retention_min, area_unit, concentration (ppm),
    concentration_unit, rate_umol_min, integration, status, fe_status.
    Rig: peak slot, retention time in s and its window, detected, mole
    fraction, electrons, carbon atoms, % of CO2 in, SPC.

Groups
    A group is a stretch of consecutive runs at the same current and CO2
    inlet flow (within 2%). ``repeat_summaries`` has mean/SD per gas as in the
    layout, plus % of CO2 in and SPC; ``balance_summaries`` (rig) has
    mean/SD of total FE, SPC, CO2 depletion, carbon balance, flows and current.

Notes
    - Area and height keep the layout's ``_uv`` key names but are in the GC's
      units, as ``units`` and each gas's ``area_unit`` say.
    - ``acquired`` is the injection time on the PC clock, in local time and the
      layout's format; ``sample_time`` is when that gas left the cell.
    - ``outlet_flow_ml_min`` is the flow used for FE; ``flow_kind`` says
      whether it was the outlet or the inlet fallback.
    - Only confirmed runs are listed: results already on the GC when the app
      started belong to an earlier run.
    - An ordinary detected peak has an empty ``status`` (good quality);
      anything to check keeps its text.

Written into ``<run>/gc/<run name>.gcsummary`` when recording stops or on
demand, and for any ``gc-runs*.jsonl`` with
``python -m rig_control.devices.agilent_990_gc.summary <file>``.
"""

import argparse
import json
import os
import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rig_control.devices.agilent_990_gc.analysis import (
    FARADAY, GAS_R, REFERENCE_PRESSURE_KPA, REFERENCE_TEMPERATURE_K, UMOL_PER_ML, concentration_ppm, species_key,
)
from rig_control.devices.agilent_990_gc.tracker import CONFIRMED

SCHEMA = "echem-gc-batch.summary"
VERSION = 1
EXTENSION = ".gcsummary"
TOTAL_FE = "Total FE"
INSTRUMENT = "Agilent 990 Micro GC"
SOURCE_FORMAT = "Agilent 990 Modbus TCP (live, echem-rig-control)"
#: Relative change in current or CO2 flow that starts a new group.
GROUP_TOLERANCE = 0.02
_ACQUIRED_FORMAT = "%d/%m/%Y %H:%M:%S"
_AREA_UNIT = "GC area units"
_GAS_STATS = ("fe_percent", "area_uv_min", "concentration", "rate_umol_min", "percent_of_co2_in", "spc_percent")
_BALANCE_STATS = ("total_fe_percent", "single_pass_conversion_percent", "co2_depletion_percent",
                  "carbon_accounted_percent", "outlet_to_inlet_flow_percent",
                  "outlet_flow_ml_min", "co2_inlet_sccm", "total_current_ma")
DEFINITIONS = {
    "rate_umol_min": "mole fraction * P_ref * flow / (R * T_ref), flow in standard mL/min at 25 C, 1 atm",
    "fe_percent": "100 * electrons * F * rate[mol/s] / current[A]",
    "total_fe_percent": "sum of fe_percent over fe_gases; undetected counts as 0; null if any cannot be calculated",
    "percent_of_co2_in": "100 * rate / CO2 inlet rate (CO2 inlet = sum of the CO2 inlet MFCs)",
    "spc_percent": "single-pass conversion to one product: 100 * carbon atoms * rate / CO2 inlet rate",
    "single_pass_conversion_percent": "sum of spc_percent over the carbon products (not CO2); undetected = 0",
    "co2_depletion_percent": "100 - CO2 out as % of CO2 in; also counts CO2 lost to carbonate or crossover",
    "carbon_accounted_percent": "sum over carbon gases, CO2 included, of carbon atoms * percent_of_co2_in",
    "outlet_to_inlet_flow_percent": "100 * outlet flow / total inlet flow (all MFCs)",
    "constants": {"faraday_c_per_mol": FARADAY, "gas_constant_j_per_mol_k": GAS_R,
                  "umol_per_standard_ml": UMOL_PER_ML},
}


def _application_version() -> str:
    try:
        from importlib.metadata import version
        return version("echem-rig-control")
    except Exception:  # noqa: BLE001
        return ""


def _local(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    return stamp.astimezone() if stamp.tzinfo else stamp


def _acquired(record: dict[str, Any]) -> datetime | None:
    # The GC's own clock is read as local time when the PC time is unknown.
    return _local(record.get("injection_time_pc")) or _local(record.get("injection_time_gc"))


def _same(a: float | None, b: float | None, floor: float) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= max(floor, GROUP_TOLERANCE * max(abs(a), abs(b)))


def _condition_text(current_a: float | None, co2_sccm: float | None) -> str:
    parts = []
    if current_a is not None:
        parts.append(f"{current_a * 1000:.0f} mA")
    if co2_sccm is not None:
        parts.append(f"{co2_sccm:.1f} sccm CO2")
    return ", ".join(parts)


def _gas_entry(peak: dict[str, Any] | None, gas: dict[str, Any] | None,
               balance: dict[str, Any] | None) -> dict[str, Any]:
    peak, gas, balance = peak or {}, gas or {}, balance or {}
    detected = bool(peak.get("detected"))
    rt = peak.get("rt_s")
    amount = concentration_ppm(peak)
    status = gas.get("status") or ("Detected" if detected else "No peak detected")
    return {
        "fe_percent": gas.get("fe_percent"),
        "counted_in_total_fe": bool(gas.get("counted_in_total_fe")),
        "area_uv_min": peak.get("area") if detected else None,
        "height_uv": peak.get("height") if detected else None,
        "retention_min": rt / 60 if detected and rt is not None else None,
        "area_unit": _AREA_UNIT,
        "concentration": amount,
        "concentration_unit": "ppm" if amount is not None else None,
        "rate_umol_min": gas.get("rate_umol_min") if amount is not None else None,
        "integration": "Agilent 990 (PROstation method)",
        # Empty = nothing to flag: read as good quality.
        "status": "" if status == "Detected" else status,
        "fe_status": gas.get("fe_status") or "FE not calculated",
        # Rig:
        "slot": peak.get("slot"), "channel": peak.get("channel"), "peak": peak.get("peak"),
        "detected": detected,
        "retention_s": rt if detected else None,
        "rt_window_s": peak.get("rt_window_s"), "rt_in_window": peak.get("rt_in_window"),
        "mole_fraction": gas.get("mole_fraction") if amount is not None else None,
        "electrons": gas.get("electrons"), "carbon_atoms": gas.get("carbon_atoms"),
        "percent_of_co2_in": balance.get("percent_of_co2_in"),
        "carbon_percent_of_co2_in": balance.get("carbon_percent_of_co2_in"),
        "spc_percent": balance.get("spc_percent"),
    }


def _gc_state(record: dict[str, Any]) -> dict[str, Any]:
    state = {key: record.get(key) for key in (
        "sample_type", "sample_type_name", "calibration_status", "calibration_status_name",
        "calibration_level", "calibration_level_name", "sum_of_concentrations", "unknown_peaks",
        "error_number", "error_flag", "overall_alarm", "calibration_alarm")}
    state["conditions"] = record.get("conditions")
    return state


def build_summary(records: list[dict[str, Any]], *, title: str, device_id: str = "",
                  run_started_at: str | None = None,
                  gc_metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """The summary document for GC run records (``read_latest_records`` output)."""
    records = [r for r in records if r.get("status") == CONFIRMED and _acquired(r) is not None]
    records.sort(key=lambda r: _acquired(r).timestamp())
    start = _local(run_started_at) or (_acquired(records[0]) if records else None)
    instrument = INSTRUMENT + (f" ({device_id})" if device_id else "")
    gases: list[str] = []
    fe_gases: list[str] = []
    spc_gases: list[str] = []
    injections = []
    group_number, group_key, repeat = 0, None, 0
    for record in records:
        analysis = record.get("analysis") or {}
        inputs = analysis.get("inputs") or {}
        balance = dict(analysis.get("carbon_balance") or {})
        balance.pop("carbon_unaccounted_percent", None)
        balance_gases = balance.get("gases") or {}
        peaks = {p["label"]: p for p in record.get("peaks", ()) if p.get("enabled")}
        for label in peaks:
            if label not in gases:
                gases.append(label)
        for label in analysis.get("fe_gases", ()):
            if label not in fe_gases:
                fe_gases.append(label)
        for label, item in balance_gases.items():
            if item.get("carbon_atoms") and species_key(label) != "co2" and label not in spc_gases:
                spc_gases.append(label)
        current, co2 = inputs.get("current_a"), inputs.get("co2_inlet_sccm")
        if group_key is None or not (_same(current, group_key[0], 1e-3) and _same(co2, group_key[1], 0.5)):
            group_number, group_key, repeat = group_number + 1, (current, co2), 0
        repeat += 1
        condition = _condition_text(*group_key)
        acquired = _acquired(record)
        sample = _local(record.get("sample_time_pc"))
        injections.append({
            "file": f"{device_id + ' ' if device_id else ''}run {record.get('run_number')}",
            "acquired": acquired.strftime(_ACQUIRED_FORMAT),
            "elapsed_h": (acquired.timestamp() - start.timestamp()) / 3600 if start else None,
            "instrument": instrument, "instrument_record": None, "source_format": SOURCE_FORMAT,
            "group": f"Group {group_number}" + (f" ({condition})" if condition else ""),
            "repeat": repeat,
            "condition": condition,
            "included": True,
            "outlet_flow_ml_min": inputs.get("flow_sccm"),
            "total_current_ma": None if current is None else current * 1000,
            "total_fe_percent": analysis.get("total_fe_percent"),
            "gases": {label: _gas_entry(peaks.get(label), (analysis.get("gases") or {}).get(label),
                                        balance_gases.get(label)) for label in peaks},
            # Rig: run identity and timing
            "record_id": record.get("record_id"), "run_number": record.get("run_number"),
            "status": record.get("status"),
            "sample_time": sample.strftime(_ACQUIRED_FORMAT) if sample else None,
            "sample_elapsed_h": (sample.timestamp() - start.timestamp()) / 3600 if sample and start else None,
            "injection_time_gc": record.get("injection_time_gc"),
            "injection_time_pc": record.get("injection_time_pc"), "sample_time_pc": record.get("sample_time_pc"),
            "received_time_pc": record.get("received_time_pc"), "confirmed_time_pc": record.get("confirmed_time_pc"),
            "gc_pc_clock_offset_s": record.get("gc_pc_clock_offset_s"),
            "clock_offset_source": record.get("clock_offset_source"),
            "transit_delay_s": record.get("transit_delay_s"),
            # Rig: what FE and the balance were calculated from
            "flow_source": inputs.get("flow_source") or None, "flow_kind": inputs.get("flow_kind") or None,
            "flow_status": inputs.get("flow_status"),
            "current_source": inputs.get("current_source") or None, "current_status": inputs.get("current_status"),
            "co2_inlet_sccm": co2, "co2_inlet_ids": inputs.get("co2_inlet_ids"),
            "inlet_total_sccm": inputs.get("inlet_total_sccm"),
            "outlet_sccm": inputs.get("outlet_sccm"), "outlet_id": inputs.get("outlet_id"),
            "averaging_window": ([inputs.get("window_start"), inputs.get("window_end")]
                                 if inputs.get("window_start") else None),
            "input_notes": inputs.get("notes") or [],
            "qc_flags": inputs.get("qc_flags") or [],
            "molar_flow_umol_min": analysis.get("molar_flow_umol_min"),
            # Rig: results beyond FE
            "total_fe_status": analysis.get("total_fe_status") or analysis.get("error"),
            "single_pass_conversion_percent": balance.get("single_pass_conversion_percent"),
            "spc_status": balance.get("spc_status") or None,
            "co2_depletion_percent": balance.get("co2_depletion_percent"),
            "carbon_accounted_percent": balance.get("carbon_accounted_percent"),
            "outlet_to_inlet_flow_percent": balance.get("outlet_to_inlet_flow_percent"),
            "carbon_balance": balance or None,
            # Rig: the GC at this run, and provenance
            "gc_state": _gc_state(record),
            "map_name": record.get("map_name"), "map_sha256": record.get("map_sha256"),
            "settings_version": record.get("settings_version"),
            "analysis_version": analysis.get("version"), "analysis_error": analysis.get("error"),
            "raw_registers_hex": record.get("raw_registers_hex"),
        })
    return {
        "schema": SCHEMA, "version": VERSION,
        "description": ("GC results recorded live by echem-rig-control from an Agilent 990 Micro GC (read over "
                        "Modbus): faradaic efficiency (FE), amounts, production rates, single-pass conversion "
                        "(SPC), carbon balance and peak data per run, plus group mean/SD. Null means "
                        "unavailable; see the matching status field. Raw records are in gc-runs.jsonl."),
        "batch_title": title,
        "application_version": _application_version(),
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "project_file": None,
        "calibration": {"name": "PROstation method (amounts reported by the GC)", "id": None,
                        "instrument": instrument, "response_unit": None},
        "instruments": [instrument],
        "flow_reference": {"basis": "Standard flow (SCCM) as reported by the flow meters",
                           "temperature_k": REFERENCE_TEMPERATURE_K, "pressure_kpa": REFERENCE_PRESSURE_KPA},
        "gases": gases,
        "fe_gases": fe_gases,
        "total_fe_label": TOTAL_FE,
        "units": {"fe": "%", "area": _AREA_UNIT, "height": "GC height units", "retention": "min",
                  "elapsed": "h", "rate": "umol/min", "flow": "mL/min", "current": "mA",
                  # Rig:
                  "percent_of_co2_in": "%", "spc": "%", "co2_depletion": "%", "carbon_balance": "%",
                  "retention_s": "s", "transit_delay": "s", "conditions": "as named (degC, kPa, Pa, s)"},
        "injections": injections,
        "repeat_summaries": _repeat_summaries(injections),
        # Rig:
        "spc_gases": spc_gases,
        "balance_summaries": _balance_summaries(injections),
        "definitions": DEFINITIONS,
        "source": {"program": "echem-rig-control", "mode": "live", "instrument": instrument,
                   "device_id": device_id or None,
                   "connection": "Modbus TCP, input registers only (read only)",
                   "records_file": "gc-runs.jsonl", "analysis_file": "gc-analysis.csv",
                   "run_id": title, "run_started_at": run_started_at},
        "settings_versions": sorted({r.get("settings_version") for r in records if r.get("settings_version")}),
        "gc_metadata": gc_metadata or None,
    }


def _stats(values: list[float], prefix: str) -> dict[str, Any]:
    return {f"{prefix}_n": len(values),
            f"{prefix}_mean": statistics.fmean(values) if values else None,
            f"{prefix}_sd": statistics.stdev(values) if len(values) > 1 else None}


def _repeat_summaries(injections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    units: dict[str, str | None] = {}
    for injection in injections:
        for gas, entry in injection["gases"].items():
            grouped.setdefault((injection["group"], injection["condition"], gas), []).append(entry)
            if entry["concentration_unit"]:
                units[gas] = entry["concentration_unit"]
        grouped.setdefault((injection["group"], injection["condition"], TOTAL_FE), []).append(
            {"fe_percent": injection["total_fe_percent"]})
    results = []
    for (group, condition, gas), entries in grouped.items():
        result = {"group": group, "condition": condition, "gas": gas,
                  "concentration_unit": None if gas == TOTAL_FE else units.get(gas),
                  "injections": len(entries), "extrapolated_injections": 0}
        for name in _GAS_STATS:
            result.update(_stats([e[name] for e in entries if e.get(name) is not None], name))
        results.append(result)
    return results


def _balance_summaries(injections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for injection in injections:
        grouped.setdefault((injection["group"], injection["condition"]), []).append(injection)
    results = []
    for (group, condition), members in grouped.items():
        result = {"group": group, "condition": condition, "injections": len(members),
                  "first_acquired": members[0]["acquired"], "last_acquired": members[-1]["acquired"],
                  "run_numbers": [m["run_number"] for m in members]}
        for name in _BALANCE_STATS:
            result.update(_stats([m[name] for m in members if m.get(name) is not None], name))
        results.append(result)
    return results


def write_summary(path: str | Path, document: dict[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".writing")
    try:
        temporary.write_text(json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                             encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def run_started_at(run_folder: Path) -> str | None:
    """The recording's start time from its metadata.json, if readable."""
    try:
        return json.loads((Path(run_folder) / "metadata.json").read_text(encoding="utf-8")).get("started_at")
    except (OSError, ValueError, AttributeError):
        return None


def main(argv: list[str] | None = None) -> int:
    from rig_control.devices.agilent_990_gc.store import read_latest_records

    parser = argparse.ArgumentParser(description="Write a .gcsummary for the echem viewer from GC run records.")
    parser.add_argument("records", type=Path, help="gc-runs.jsonl (a run's gc folder or the monthly archive)")
    parser.add_argument("-o", "--output", type=Path, help="default: beside the records, same name")
    parser.add_argument("--title", default="", help="default: the records file's name")
    parser.add_argument("--device-id", default="")
    args = parser.parse_args(argv)
    records = read_latest_records(args.records)
    metadata = None
    if records and records[-1].get("metadata_file"):
        try:
            metadata = json.loads((args.records.parent / "gc-metadata" / records[-1]["metadata_file"]).read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            pass
    output = args.output or args.records.with_suffix(EXTENSION)
    write_summary(output, build_summary(records, title=args.title or args.records.stem, device_id=args.device_id,
                                        run_started_at=run_started_at(args.records.parent.parent),
                                        gc_metadata=metadata))
    print(f"{len(records)} run(s) -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
