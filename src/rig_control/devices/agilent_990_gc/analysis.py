"""Faradaic efficiency and carbon balance for one confirmed GC run.

Pure arithmetic, no I/O: the rig side (``rig_control.flow.gc_inputs``) finds
the flow and current at the run's sample time and passes them in.

For each gas, with x its mole fraction from the GC's amount and unit::

    rate [umol/min] = x * P_ref * Q [mL/min] / (R * T_ref)          (Q at 25 C, 1 atm)
    FE [%]          = 100 * z * F * rate [mol/s] / I [A]

the same expressions, reference conditions and constants as echem-GC-batch,
so live and offline results compare directly. Q is the flow chosen in the
GC settings: normally the outlet (BPR or flow meter), else the inlet MFCs.

Carbon balance, against the CO2 fed by the inlet MFCs (not normalised)::

    each gas [% of CO2 in]  = 100 * rate / CO2-in rate
    carbon accounted [%]    = sum over carbon gases of carbon atoms * that
    single-pass conversion  = sum over carbon products (not CO2) of carbon atoms
                              * rate / CO2-in rate, per product and in total
    CO2 depletion [%]       = 100 - CO2 out as % of CO2 in (also counts CO2 lost
                              to carbonate or crossover, unlike the SPC)

A gas the GC did not detect counts as zero in totals and the balance, and
is listed. A value that cannot be calculated is None with a status saying
why, never zero.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from math import isfinite
import re
from typing import Any

FARADAY = 96485.33212
GAS_R = 8.314462618
REFERENCE_TEMPERATURE_K = 298.15
REFERENCE_PRESSURE_KPA = 101.325
#: umol of ideal gas in 1 mL at the reference conditions (40.87).
UMOL_PER_ML = REFERENCE_PRESSURE_KPA * 1000 * 1e-6 / (GAS_R * REFERENCE_TEMPERATURE_K) * 1e6
MINIMUM_CURRENT_A = 0.01
VERSION = 2

#: Known gases by normalised label: (electrons per molecule from CO2/H2O, carbon atoms).
#: Electrons None = not a reduction product (no FE).
SPECIES: dict[str, tuple[int | None, int]] = {
    "h2": (2, 0), "co": (2, 1), "ch4": (8, 1), "c2h4": (12, 2), "c2h6": (14, 2),
    "c3h6": (18, 3), "c3h8": (20, 3), "co2": (None, 1),
}

_FRACTION_UNITS = {
    "%": 1e-2, "mol%": 1e-2, "vol%": 1e-2, "%v/v": 1e-2, "%mol": 1e-2, "%vol": 1e-2, "percent": 1e-2,
    "ppm": 1e-6, "ppmv": 1e-6, "ppmmol": 1e-6, "molppm": 1e-6,
    "fraction": 1.0, "mol/mol": 1.0, "molfraction": 1.0,
}


def species_key(label: str) -> str:
    """'CO2' -> 'co2', 'C2H4 (ethylene)' -> 'c2h4': compare labels by formula."""
    first = re.split(r"[\s(]", label.strip(), maxsplit=1)[0].translate(str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789"))
    return re.sub(r"[^0-9a-z]", "", first.casefold())


def unit_factor(unit: str) -> float | None:
    """Multiplier from the GC's amount to a mole fraction, or None if unknown."""
    return _FRACTION_UNITS.get(re.sub(r"\s+", "", (unit or "").casefold()))


@dataclass(frozen=True, slots=True)
class AnalysisInputs:
    """Flow and current at a run's sample time, with where they came from."""

    flow_sccm: float | None = None
    flow_source: str = ""
    #: "outlet" or "inlet": what the flow measures.
    flow_kind: str = ""
    flow_status: str = ""
    current_a: float | None = None
    current_source: str = ""
    current_status: str = ""
    #: Sum of the CO2 inlet MFCs, and which ones.
    co2_inlet_sccm: float | None = None
    co2_inlet_ids: tuple[str, ...] = ()
    co2_inlet_status: str = ""
    #: Sum of every inlet MFC, for outlet versus inlet flow.
    inlet_total_sccm: float | None = None
    #: The measured outlet flow, if any, whatever the FE flow is.
    outlet_sccm: float | None = None
    outlet_id: str = ""
    window_start: str | None = None
    window_end: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)
    qc_flags: tuple[str, ...] = field(default_factory=tuple)

    def describe(self) -> dict[str, Any]:
        return {
            "flow_sccm": self.flow_sccm, "flow_source": self.flow_source, "flow_kind": self.flow_kind,
            "flow_status": self.flow_status or None,
            "current_a": self.current_a, "current_source": self.current_source,
            "current_status": self.current_status or None,
            "co2_inlet_sccm": self.co2_inlet_sccm, "co2_inlet_ids": list(self.co2_inlet_ids),
            "co2_inlet_status": self.co2_inlet_status or None, "inlet_total_sccm": self.inlet_total_sccm,
            "outlet_sccm": self.outlet_sccm, "outlet_id": self.outlet_id or None,
            "window_start": self.window_start, "window_end": self.window_end,
            "notes": list(self.notes), "qc_flags": list(self.qc_flags),
        }


def _usable(value: float | None) -> bool:
    return value is not None and isfinite(value)


def concentration(peak: dict[str, Any]) -> tuple[float | None, str]:
    """Validated amount in the method's units. Water is an uncalibrated peak."""
    unit = peak.get("amount_units") or ""
    factor = unit_factor(unit)
    if species_key(peak.get("label", "")) == "h2o":
        return None, "Water peak is uncalibrated"
    if factor is None:
        return None, ("Amount unit not set in GC settings" if not unit else
                      f"Amount unit {unit!r} not recognised (use %, ppm or fraction)")
    if not peak.get("detected"):
        return 0.0, "No peak detected"
    amount = peak.get("amount")
    if not _usable(amount):
        return None, "No amount reported"
    if not 0 <= amount * factor <= 1:
        return None, "Concentration outside 0–100 mol%, check the amount unit"
    return amount, ("Detected; retention time outside window" if peak.get("rt_in_window") is False
                    else "Detected")


def concentration_ppm(peak: dict[str, Any]) -> float | None:
    """One concentration unit for display, export and repeat statistics."""
    amount, _ = concentration(peak)
    if amount is None:
        return None
    return amount * (unit_factor(peak["amount_units"]) * 1e6)


def co_h2_split(analysis: dict[str, Any]) -> tuple[float, float] | None:
    """CO and H2 percentages of their combined molar concentration."""
    gases = {species_key(label): gas for label, gas in (analysis.get("gases") or {}).items()}
    if not {"co", "h2"} <= gases.keys():
        return None
    co, h2 = (gases[key].get("mole_fraction") for key in ("co", "h2"))
    if co is None or h2 is None or co + h2 <= 0:
        return None
    return 100 * co / (co + h2), 100 * h2 / (co + h2)


def _gases(peaks: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The first enabled slot of each label."""
    found: dict[str, dict[str, Any]] = {}
    for peak in peaks:
        if peak.get("enabled") and peak["label"] not in found:
            found[peak["label"]] = peak
    return found


def analyse(peaks: Iterable[dict[str, Any]], inputs: AnalysisInputs, *,
            fe_gases: Iterable[str] = ("H2", "CO")) -> dict[str, Any]:
    """FE per gas, total FE and carbon balance for one run's ``peak_rows()``."""
    gases = _gases(peaks)
    fe_gases = tuple(fe_gases)
    fe_keys = {species_key(g) for g in fe_gases}
    flow_ok = _usable(inputs.flow_sccm) and inputs.flow_sccm >= 0
    current = abs(inputs.current_a) if _usable(inputs.current_a) else None
    molar_flow = inputs.flow_sccm * UMOL_PER_ML if flow_ok else None
    results: dict[str, dict[str, Any]] = {}
    for label, peak in gases.items():
        key = species_key(label)
        electrons, carbons = SPECIES.get(key, (None, 0))
        counted = key in fe_keys
        entry: dict[str, Any] = {
            "amount": peak.get("amount"), "amount_unit": peak.get("amount_units") or None,
            "detected": bool(peak.get("detected")), "mole_fraction": None, "rate_umol_min": None,
            "electrons": electrons, "carbon_atoms": carbons if key in SPECIES else None,
            "fe_percent": None, "counted_in_total_fe": counted, "status": "", "fe_status": "",
        }
        amount, status = concentration(peak)
        entry["status"] = status if entry["detected"] else "No peak detected"
        if amount is not None:
            entry["mole_fraction"] = amount * unit_factor(entry["amount_unit"])
            if molar_flow is not None:
                entry["rate_umol_min"] = entry["mole_fraction"] * molar_flow
        entry["fe_status"] = _fe(entry, electrons, current, inputs)
        results[label] = entry

    total, total_status = _total_fe(results, fe_keys, fe_gases)
    return {
        "version": VERSION,
        "reference": {"temperature_k": REFERENCE_TEMPERATURE_K, "pressure_kpa": REFERENCE_PRESSURE_KPA,
                      "basis": "standard flow (SCCM) at 25 C and 1 atm, as the meters report"},
        "inputs": inputs.describe(),
        "molar_flow_umol_min": molar_flow,
        "gases": results,
        "fe_gases": list(fe_gases),
        "total_fe_percent": total, "total_fe_status": total_status,
        "carbon_balance": _carbon_balance(results, inputs),
    }


def _fe(entry: dict[str, Any], electrons: int | None, current: float | None, inputs: AnalysisInputs) -> str:
    if electrons is None:
        return "Not a reduction product" if entry["carbon_atoms"] is not None else "Unknown gas (no electron count)"
    if not entry["detected"]:
        entry["fe_percent"] = 0.0
        return "No peak detected"
    if entry["mole_fraction"] is None:
        return f"Concentration unavailable: {entry['status']}"
    if entry["rate_umol_min"] is None:
        return f"Flow unavailable: {inputs.flow_status or 'no flow reading'}"
    if current is None:
        return f"Current unavailable: {inputs.current_status or 'no current reading'}"
    if current < MINIMUM_CURRENT_A:
        return f"Current below {MINIMUM_CURRENT_A * 1000:g} mA"
    entry["fe_percent"] = electrons * FARADAY * (entry["rate_umol_min"] * 1e-6 / 60) / current * 100
    status = f"Calculated at sample time from {inputs.flow_kind} flow"
    if entry["fe_percent"] > 100:
        status = "Above 100%; check flow, current, units and transit delay"
    return status


def _total_fe(results: dict[str, dict[str, Any]], fe_keys: set[str],
              fe_gases: Iterable[str]) -> tuple[float | None, str]:
    """Sum over FE gases, undetected = 0; None if any of them cannot be calculated."""
    present = {species_key(label): entry for label, entry in results.items()}
    missing = [g for g in fe_gases if species_key(g) not in present]
    if missing:
        return None, f"Not in the GC's enabled peaks: {', '.join(missing)}"
    total, undetected = 0.0, []
    for key in fe_keys:
        entry = present[key]
        if not entry["detected"]:
            undetected.append(key)
            continue
        if entry["fe_percent"] is None:
            return None, f"FE unavailable for at least one gas: {entry['fe_status']}"
        total += entry["fe_percent"]
    if not fe_keys:
        return None, "No FE gases selected"
    return total, ("Calculated" if not undetected else
                   f"Calculated; not detected, counted as 0: {', '.join(sorted(undetected)).upper()}")


def _carbon_balance(results: dict[str, dict[str, Any]], inputs: AnalysisInputs) -> dict[str, Any]:
    """Carbon balance and single-pass conversion against the CO2 fed by the inlet MFCs."""
    co2_in = inputs.co2_inlet_sccm * UMOL_PER_ML if _usable(inputs.co2_inlet_sccm) else None
    balance: dict[str, Any] = {
        "co2_in_sccm": inputs.co2_inlet_sccm, "co2_in_umol_min": co2_in,
        "inlet_ids": list(inputs.co2_inlet_ids),
        "inlet_total_sccm": inputs.inlet_total_sccm, "outlet_sccm": inputs.outlet_sccm,
        "outlet_to_inlet_flow_percent": (100 * inputs.outlet_sccm / inputs.inlet_total_sccm
                                         if _usable(inputs.outlet_sccm) and _usable(inputs.inlet_total_sccm)
                                         and inputs.inlet_total_sccm > 0 else None),
        "gases": {}, "not_detected": [], "carbon_accounted_percent": None,
        # Kept inside the raw analysis object for backwards-compatible offline
        # consumers. It is intentionally omitted from channels, summaries and
        # workbook exports.
        "carbon_unaccounted_percent": None,
        "single_pass_conversion_percent": None, "spc_status": "",
        "co2_depletion_percent": None, "status": "",
    }
    if co2_in is None or co2_in <= 0:
        problem = f"CO2 inlet flow unavailable: {inputs.co2_inlet_status or 'no CO2 inlet flow'}"
        balance["status"] = balance["spc_status"] = problem
        return balance
    accounted, blocked, spc, spc_blocked, products = 0.0, [], 0.0, [], []
    co2_out = None
    for label, entry in results.items():
        key = species_key(label)
        if key not in SPECIES:
            continue
        carbons = SPECIES[key][1]
        product = carbons > 0 and key != "co2"
        item = {"rate_umol_min": entry["rate_umol_min"], "carbon_atoms": carbons,
                "percent_of_co2_in": None, "carbon_percent_of_co2_in": None,
                # Share of the CO2 fed that left as this product, by carbon.
                "spc_percent": None}
        if not entry["detected"]:
            balance["not_detected"].append(label)
            item.update(percent_of_co2_in=0.0, carbon_percent_of_co2_in=0.0 if carbons else None,
                        spc_percent=0.0 if product else None)
        elif entry["rate_umol_min"] is None:
            reason = f"{label}: {entry['status'] if entry['mole_fraction'] is None else 'no flow'}"
            if carbons:
                blocked.append(reason)
            if product:
                spc_blocked.append(reason)
        else:
            item["percent_of_co2_in"] = 100 * entry["rate_umol_min"] / co2_in
            if carbons:
                item["carbon_percent_of_co2_in"] = carbons * item["percent_of_co2_in"]
                accounted += item["carbon_percent_of_co2_in"]
            if product:
                item["spc_percent"] = item["carbon_percent_of_co2_in"]
                spc += item["spc_percent"]
            if key == "co2":
                co2_out = item["percent_of_co2_in"]
        if product:
            products.append(label)
        balance["gases"][label] = item

    # Single-pass conversion: carbon in the reduction products / CO2 fed.
    if spc_blocked:
        balance["spc_status"] = "Incomplete: " + "; ".join(spc_blocked)
    elif not products:
        balance["spc_status"] = "No carbon product among the GC's enabled peaks"
    else:
        balance["single_pass_conversion_percent"] = spc
        undetected = [g for g in products if g in balance["not_detected"]]
        balance["spc_status"] = (f"Carbon in {', '.join(products)} / CO2 in"
                                 + (f"; not detected, counted as 0: {', '.join(undetected)}" if undetected else ""))
    if co2_out is not None:
        # Includes CO2 lost to carbonate or crossover, unlike the product-based SPC.
        balance["co2_depletion_percent"] = 100 - co2_out
    if not any(species_key(label) == "co2" for label in balance["gases"]):
        blocked.append("no CO2 peak in the GC's enabled peaks")
    if blocked:
        balance["status"] = "Incomplete: " + "; ".join(blocked)
        return balance
    balance["carbon_accounted_percent"] = accounted
    balance["carbon_unaccounted_percent"] = 100 - accounted
    notes = ["Carbon accounted is the measured carbon-out / CO2-in balance"]
    if inputs.flow_kind == "inlet":
        notes.append("outlet flow not measured: inlet flow used for outlet rates")
    if balance["not_detected"]:
        notes.append(f"not detected, counted as 0: {', '.join(balance['not_detected'])}")
    balance["status"] = "; ".join(notes)
    return balance
