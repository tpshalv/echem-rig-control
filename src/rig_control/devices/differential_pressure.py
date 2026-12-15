"""Units of a pressure difference, as differential gauges report them.

Kept apart from absolute pressure (``pressure_controller.absolute_unit_factor``):
a difference has no gauge/absolute ambiguity, so bare ``psi`` and ``mbar`` are
exactly right here and ``psia``/``bara`` are deliberately not accepted.
"""

#: Pascals per unit. Water columns use the conventional 4 degC density
#: (1 inH2O = 249.0889 Pa); mercury columns use 0 degC.
_PASCALS = {
    "pa": 1.0,
    "hpa": 100.0,
    "kpa": 1000.0,
    "mbar": 100.0,
    "bar": 100_000.0,
    "psi": 6894.757293168,
    "ozf/in2": 6894.757293168 / 16,
    "kgf/cm2": 98_066.5,
    "mmhg": 133.322387415,
    "inhg": 3386.38864,
    "cmh2o": 98.0665,
    "inh2o": 249.0889,
    "fth2o": 249.0889 * 12,
}


def differential_unit_factor(unit: str) -> float:
    """How many pascals one ``unit`` of pressure difference is."""
    try:
        return _PASCALS[unit.strip().casefold().replace("²", "2").replace("₂", "2")]
    except KeyError:
        raise ValueError(f"Unsupported differential pressure unit {unit!r}") from None


def is_differential_unit(unit: str) -> bool:
    try:
        differential_unit_factor(unit)
    except ValueError:
        return False
    return True
