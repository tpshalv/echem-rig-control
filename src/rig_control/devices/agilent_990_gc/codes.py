"""What the GC's Modbus parameter IDs mean, and names for their codes.

Raw codes are always stored; these tables only translate them for display.
An unknown code shows as "code N". The GC settings file can add or replace
names (``[codes.<table>]``), so a newly seen code can be named without a
software change.
"""

from collections.abc import Mapping

# Mainboard (channel 0) parameters.
RUN_NUMBER = 2202  # Increments at the end of each run
INJECTION_YEAR, INJECTION_MONTH, INJECTION_DAY = 2223, 2224, 2225
INJECTION_HOUR, INJECTION_MINUTE, INJECTION_SECOND = 2226, 2227, 2228
SAMPLE_TYPE = 2203  # Of the last completed run
INSTRUMENT_STATE = 102
SEQUENCE_STATE = 138
RUNNING_TIME = 161  # Seconds into the current run; 0 between runs
CABINET_TEMPERATURE = 103  # degC
AMBIENT_PRESSURE = 104  # kPa
SUM_OF_CONCENTRATIONS = 2217
UNKNOWN_PEAKS = 2229
ERROR_NUMBER = 132
CALIBRATION_STATUS = 2291
CALIBRATION_LEVEL = 2204
ERROR_FLAG = 154
OVERALL_ALARM = 2211
CALIBRATION_ALARM = 1331
RESULTS_AVAILABLE = 2200  # Map v2 only; resets itself after 60 s

# Per analytical channel (1, 2).
COLUMN_TEMPERATURE = 300  # degC
INJECTOR_TEMPERATURE = 302  # degC
COLUMN_PRESSURE = 304  # Pa (not kPa)

# Per peak-table position.
PEAK_AMOUNT = 1377
PEAK_RETENTION_TIME = 1378  # s
PEAK_AREA = 1375
PEAK_HEIGHT = 1376
PEAK_PARAMETERS = {PEAK_AMOUNT: "amount", PEAK_RETENTION_TIME: "rt_s", PEAK_AREA: "area", PEAK_HEIGHT: "height"}

INJECTION_TIME = (INJECTION_YEAR, INJECTION_MONTH, INJECTION_DAY,
                  INJECTION_HOUR, INJECTION_MINUTE, INJECTION_SECOND)

#: Fields that describe the last completed run: any change starts a new record.
RESULT_PARAMETERS = frozenset({RUN_NUMBER, *INJECTION_TIME, SAMPLE_TYPE, *PEAK_PARAMETERS,
                               SUM_OF_CONCENTRATIONS, UNKNOWN_PEAKS, CALIBRATION_STATUS,
                               CALIBRATION_LEVEL})

#: Names used in records, keyed by parameter (channel and peak added separately).
FIELD_NAMES = {
    RUN_NUMBER: "run_number", SAMPLE_TYPE: "sample_type", INSTRUMENT_STATE: "instrument_state",
    SEQUENCE_STATE: "sequence_state", RUNNING_TIME: "running_time_s",
    CABINET_TEMPERATURE: "cabinet_temperature_c", AMBIENT_PRESSURE: "ambient_pressure_kpa",
    SUM_OF_CONCENTRATIONS: "sum_of_concentrations", UNKNOWN_PEAKS: "unknown_peaks",
    ERROR_NUMBER: "error_number", CALIBRATION_STATUS: "calibration_status",
    CALIBRATION_LEVEL: "calibration_level", ERROR_FLAG: "error_flag", OVERALL_ALARM: "overall_alarm",
    CALIBRATION_ALARM: "calibration_alarm", RESULTS_AVAILABLE: "results_available",
    COLUMN_TEMPERATURE: "column_temperature_c", INJECTOR_TEMPERATURE: "injector_temperature_c",
    COLUMN_PRESSURE: "column_pressure_pa",
    INJECTION_YEAR: "injection_year", INJECTION_MONTH: "injection_month", INJECTION_DAY: "injection_day",
    INJECTION_HOUR: "injection_hour", INJECTION_MINUTE: "injection_minute",
    INJECTION_SECOND: "injection_second",
}

INSTRUMENT_STATES = {
    0: "initialising", 1: "flushing", 2: "running", 3: "stabilising", 4: "ready",
    5: "critical/fatal error", 6: "advisory fault", 7: "broken", 8: "not ready",
    9: "waiting for external ready", 10: "cleaning",
}
#: Instrument states that are reported as error events.
FAULT_STATES = frozenset({5, 6, 7})
RUNNING_STATE = 2

SEQUENCE_STATES = {
    0: "idle", 1: "manual run", 2: "automation", 3: "calibration block",
    4: "verification block", 5: "equilibrating stream",
}
AUTOMATION = 2

SAMPLE_TYPES = {0: "analysis", 1: "calibration", 2: "blank", 3: "verification"}
CALIBRATION_SAMPLE_TYPES = frozenset({1, 3})

#: Only 1 = OK has been seen on the GC; other codes are unverified.
CALIBRATION_STATUSES = {1: "OK"}

#: Manual: 0 none, 1-8 the level. 9 has been seen and is unexplained.
CALIBRATION_LEVELS = {0: "none", **{level: f"level {level}" for level in range(1, 9)}}

DEFAULT_TABLES: dict[str, dict[int, str]] = {
    "instrument_state": INSTRUMENT_STATES,
    "sequence_state": SEQUENCE_STATES,
    "sample_type": SAMPLE_TYPES,
    "calibration_status": CALIBRATION_STATUSES,
    "calibration_level": CALIBRATION_LEVELS,
}


class CodeNames:
    """The default tables, with any names from the settings file on top."""

    def __init__(self, overrides: Mapping[str, Mapping[int, str]] | None = None) -> None:
        self._tables = {name: dict(table) for name, table in DEFAULT_TABLES.items()}
        for name, table in (overrides or {}).items():
            self._tables.setdefault(name, {}).update(table)

    def name(self, table: str, code: int | None) -> str:
        if code is None:
            return "unknown"
        return self._tables.get(table, {}).get(int(code), f"code {int(code)}")

    def as_dict(self) -> dict[str, dict[str, str]]:
        return {name: {str(code): text for code, text in table.items()} for name, table in self._tables.items()}
