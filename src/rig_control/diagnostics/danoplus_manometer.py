"""DANOPLUS manometer check: raw reports, gauge settings and one live reading.

With keep_awake (the default) the check sets auto power-off to "never" and the
gauge's internal logger off, exactly as connecting from the rig does. Pass
--leave-settings to read without writing anything.
"""

import argparse
from collections.abc import Callable
from dataclasses import dataclass

from rig_control.devices.danoplus_manometer.configuration import ManometerConfiguration
from rig_control.devices.danoplus_manometer.driver import DanoplusManometer
from rig_control.devices.danoplus_manometer.protocol import (
    PAYLOAD_SIZE, PRODUCT_ID, VENDOR_ID, GaugeSettings, LiveReading, ManometerProtocol,
)
from rig_control.models import Measurement
from rig_control.transports.hid_report import HidapiReportTransport, HidReportTransport


@dataclass(frozen=True, slots=True)
class ManometerDiagnostic:
    settings: GaugeSettings
    settings_before_change: GaugeSettings | None
    reading: LiveReading
    measurement: Measurement

    def summary(self) -> str:
        changed = ""
        if self.settings_before_change is not None:
            before = self.settings_before_change
            changed = (f"; changed auto-off {before.auto_off_minutes} min -> never, "
                       f"internal logging {'on' if before.internal_logging else 'off'} -> off")
        auto_off = self.settings.auto_off_minutes
        advice = "" if self.reading.unit.label == "psi" else (
            "; the display is not in psi: set it with the gauge's UNIT button for finest psi resolution")
        return (f"{self.measurement.value:g} {self.measurement.unit} "
                f"({self.reading.mode.name.lower()} mode, quality {self.measurement.quality}){advice}; "
                f"auto-off {'never' if auto_off == 0 else f'{auto_off} min'}, "
                f"internal logging {'on' if self.settings.internal_logging else 'off'}, "
                f"{self.settings.records} stored records{changed}")


def create_transport(configuration: ManometerConfiguration) -> HidReportTransport:
    return HidapiReportTransport(VENDOR_ID, PRODUCT_ID, PAYLOAD_SIZE, path=configuration.hid_path)


def read_manometer(configuration: ManometerConfiguration,
                   transport: HidReportTransport | None = None,
                   *, trace: Callable[[str, bytes], None] | None = None) -> ManometerDiagnostic:
    protocol = ManometerProtocol(transport or create_transport(configuration),
                                 configuration.timeout_seconds, trace=trace)
    device = DanoplusManometer(configuration, protocol)
    try:
        device.connect()
        assert device.settings is not None
        reading = protocol.read_live()
        measurement = device.read_measurement()
        return ManometerDiagnostic(device.settings, device.settings_before_change, reading, measurement)
    finally:
        device.disconnect()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", default=None, help="HID path, only needed with two gauges attached")
    parser.add_argument("--timeout", type=float, default=1.0)
    parser.add_argument("--leave-settings", action="store_true",
                        help="do not change auto-off or internal logging")
    args = parser.parse_args(argv)
    try:
        result = read_manometer(
            ManometerConfiguration("manometer", args.path, args.timeout, not args.leave_settings),
            trace=lambda direction, data: print(f"{direction}: {data.hex(' ').upper()}", flush=True),
        )
        print(result.summary())
        print("Compare the value with the gauge display.")
        return 0
    except Exception as error:
        print(f"Check failed: {type(error).__name__}: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
