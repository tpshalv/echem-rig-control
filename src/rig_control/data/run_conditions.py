"""Main planned operating conditions recorded with an experiment."""

FIELDS = (
    ("current_density", "Current density", "mA/cm²"),
    ("wet_co2_flow", "Wet CO₂ flow", "sccm"),
    ("dry_co2_flow", "Dry CO₂ flow", "sccm"),
    ("co2_flow", "CO₂ flow", "sccm"),
    ("back_pressure", "Back pressure", "bar(a)"),
    ("cell_temperature", "Cell temperature", "°C or RT"),
    ("inlet_humidity", "Inlet humidity", "%RH"),
    ("anolyte", "Anolyte", "composition"),
    ("anolyte_temperature", "Anolyte temperature", "°C or RT"),
    ("anolyte_flow", "Anolyte flow", "mL/min"),
)
TYPES = ("Stability test", "Parameter sweep", "Fixed conditions", "Other")
METADATA_KEY = "run_conditions_json"
GENERAL_METADATA_KEY = "run_general_json"
PRECONDITION_METADATA_KEY = "run_preconditions_json"


def display_value(key: str, value: str, unit: str) -> str:
    """Human-readable value for the Excel overview."""
    if not value:
        return ""
    if key == "anolyte":
        return value
    if key in {"cell_temperature", "anolyte_temperature"}:
        return value if value.casefold() == "rt" else f"{value} °C"
    return f"{value} {unit}"
