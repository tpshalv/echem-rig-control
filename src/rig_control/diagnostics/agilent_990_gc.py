"""Agilent 990 Micro GC check: one read-only read of the whole register map.

Reads input registers only (function code 4); nothing on the GC changes and
no files are written. Prints the decoded values so they can be compared with
PROstation's report for the same run.

    python -m rig_control.diagnostics.agilent_990_gc --wmod GC_Modbus_v1.wmod [--host 192.168.100.100]
"""

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.codes import CodeNames
from rig_control.devices.agilent_990_gc.configuration import GcConfiguration
from rig_control.devices.agilent_990_gc.modbus import InputRegisterSource, ModbusTcpInputRegisters
from rig_control.devices.agilent_990_gc.register_map import RegisterMap, load_register_map
from rig_control.devices.agilent_990_gc.snapshot import GcSnapshot


@dataclass(frozen=True, slots=True)
class GcDiagnostic:
    register_map: RegisterMap
    snapshot: GcSnapshot

    def summary(self) -> str:
        names, snap, live = CodeNames(), self.snapshot, self.snapshot.live_fields()
        return (f"Map {self.register_map.name} ({self.register_map.count} registers, one read); "
                f"run {snap.run_number}, injected {snap.injection_time_gc} (GC clock); "
                f"state {names.name('instrument_state', live.get('instrument_state'))}, "
                f"sequence {names.name('sequence_state', live.get('sequence_state'))}; "
                f"cabinet {live.get('cabinet_temperature_c'):.1f} degC, "
                f"ambient {live.get('ambient_pressure_kpa'):.3f} kPa")

    def report(self) -> str:
        names, snap = CodeNames(), self.snapshot
        lines = [self.summary(), "", "Live:"]
        lines += [f"  {key} = {value}" for key, value in snap.live_fields().items()]
        sample_type = snap.get_int(codes.SAMPLE_TYPE)
        lines += ["", f"Last run: sample type {sample_type} ({names.name('sample_type', sample_type)}), "
                      f"sum {snap.get(codes.SUM_OF_CONCENTRATIONS)}, unknown peaks {snap.get(codes.UNKNOWN_PEAKS)}, "
                      f"calibration status {snap.get(codes.CALIBRATION_STATUS)}, "
                      f"level {snap.get(codes.CALIBRATION_LEVEL)}", "Peaks (channel, peak: amount, RT s, area, height):"]
        for peak in snap.peaks():
            lines.append(f"  ch{peak.channel} p{peak.peak_number}: " + (
                f"{peak.amount:.6g}, {peak.rt_s:.3f}, {peak.area:.6g}, {peak.height:.6g}" if peak.detected
                else "not detected"))
        lines += ["", f"Raw registers: {snap.raw_hex}"]
        return "\n".join(lines)


def read_gc(configuration: GcConfiguration, source: InputRegisterSource | None = None) -> GcDiagnostic:
    register_map = load_register_map(configuration.wmod_path)
    source = source or ModbusTcpInputRegisters(configuration.host, configuration.port, configuration.unit_id,
                                               configuration.timeout_seconds)
    source.open()
    try:
        registers = source.read_input_registers(register_map.start, register_map.count)
    finally:
        source.close()
    return GcDiagnostic(register_map, GcSnapshot.decode(register_map, registers, datetime.now(UTC)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wmod", required=True, help="PROstation .wmod register map export")
    parser.add_argument("--host", default="192.168.100.100")
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--timeout", type=float, default=3.0)
    args = parser.parse_args(argv)
    try:
        result = read_gc(GcConfiguration("gc", args.host, args.port, 1, args.timeout, args.wmod))
    except Exception as error:  # noqa: BLE001
        print(f"Check failed: {type(error).__name__}: {error}")
        return 1
    print(result.report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
