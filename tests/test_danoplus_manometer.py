from dataclasses import replace
from datetime import datetime

import pytest

from rig_control.device_factory import DeviceFactoryError, create_device_manager
from rig_control.devices.danoplus_manometer.configuration import (
    ManometerConfiguration, configuration_from_profile,
)
from rig_control.devices.danoplus_manometer.driver import DanoplusManometer
from rig_control.devices.danoplus_manometer.protocol import (
    PAYLOAD_SIZE, GaugeMode, GaugeSettings, ManometerProtocol, ManometerProtocolError,
    build_request, parse_live, parse_settings,
)
from rig_control.diagnostics.danoplus_manometer import read_manometer
from rig_control.data.incremental_export import export_units
from rig_control.display_units import DisplayUnits, Quantity, reading_quantity
from rig_control.models import DeviceStatus, Quality
from rig_control.rig_profile import ConnectionDefinition, DeviceCapability, DeviceRole, RigProfile
from rig_control.rig_profile_loading import load_rig_profile
from rig_control.transports.hid_report import HidapiReportTransport, HidReportTransport
from rig_control.ui.device_setup.model import DeviceSetupViewModel
from rig_control.ui.device_setup.types import AddManometerRequest


# Replies captured from a DANOPLUS gauge on 2026-12-03.
LIVE_KPA = bytes.fromhex("44 34 57 00 01 02 02 00 01 01 1a 0c 04 02 20 16")  # +0.01 kPa, differential.
SETTINGS_FACTORY = bytes.fromhex("44 33 57 00 00 00 05 00 0a ff 23 23 23 23 23 23")  # Auto-off 10 min.
WRITE_ACK = b"D3R" + b"#" * 13


def live(raw: int, unit: int = 1, decimals: int = 1, over: int = 0, mode: int = 0) -> bytes:
    return (b"D4W" + raw.to_bytes(2, "big", signed=True)
            + bytes([unit, decimals, over, mode, 1, 26, 12, 3, 10, 0, 0]))


class FakeGauge(HidReportTransport):
    """Answers like the real gauge; holds settings so writes are observable."""

    def __init__(self, settings: bytes = SETTINGS_FACTORY, live_reply: bytes = LIVE_KPA):
        self._open = False
        self.settings = bytearray(settings[3:10])
        self.live_reply = live_reply
        self.switched_on = True
        self.accept_writes = True
        self.writes: list[bytes] = []
        self.queue: list[bytes] = []

    @property
    def is_open(self):
        return self._open

    @property
    def payload_size(self):
        return PAYLOAD_SIZE

    def open(self):
        assert not self._open
        self._open = True

    def close(self):
        self._open = False

    def discard_pending(self):
        self.queue.clear()

    def write(self, payload):
        assert self._open and len(payload) == PAYLOAD_SIZE
        self.writes.append(payload)
        if not self.switched_on:
            return
        command = payload[:3]
        if command == b"C4R":
            self.queue.append(self.live_reply)
        elif command == b"C3R":
            self.queue.append(b"D3W" + bytes(self.settings) + b"#" * 6)
        elif command == b"C3W":
            if self.accept_writes:
                self.settings[:] = payload[3:10]
            self.queue.append(WRITE_ACK)

    def read(self, *, timeout_seconds):
        assert timeout_seconds > 0
        return self.queue.pop(0) if self.queue else b""

    def commands(self):
        return [w[:3] for w in self.writes]


def make_device(gauge=None, keep_awake=True):
    gauge = gauge or FakeGauge()
    device = DanoplusManometer(ManometerConfiguration("manometer", keep_awake=keep_awake),
                               ManometerProtocol(gauge, 0.05), read_retry_delay_seconds=0)
    return device, gauge


def profile(**role_changes):
    role = DeviceRole("manometer", "DANOPLUS", DeviceCapability.PRESSURE_SENSOR_DIFFERENTIAL,
                      "danoplus_manometer", connection_id="mano_usb")
    return RigProfile("test", "Test", (replace(role, **role_changes),), (
        ConnectionDefinition("mano_usb", "usb_hid", {"vendor_id": 0x4348, "product_id": 0x55FF}),
    ))


def test_captured_live_reply_decodes_as_the_vendor_software_does():
    reading = parse_live(LIVE_KPA)
    assert reading.value == pytest.approx(0.01)
    assert reading.unit.label == "kPa"
    assert reading.mode is GaugeMode.DIFFERENTIAL and not reading.over_range
    assert reading.gauge_clock == datetime(2026, 12, 4, 2, 32, 22)


def test_captured_settings_and_padded_requests():
    settings = parse_settings(SETTINGS_FACTORY)
    assert settings == GaugeSettings(0, 5, False, 10, 0xFF)
    assert settings.as_payload() == bytes.fromhex("00 00 00 05 00 0a ff")
    assert build_request(b"C4R") == b"C4R" + b"#" * 13


@pytest.mark.parametrize(("unit", "decimals", "raw", "recorded", "psi"), [
    (7, 3, 1234, (1.234, "psi"), 1.234),
    (1, 1, -123, (-12.3, "mbar"), -0.178397),
    (12, 0, 250, (250.0, "Pa"), 0.0362594),
    (9, 2, 2768, (27.68, "inH2O"), 0.999999),
    (0, 3, 15, (0.015, "bar"), 0.217557),
])
def test_recorded_in_gauge_unit_and_shown_in_psi_by_default(unit, decimals, raw, recorded, psi):
    device, gauge = make_device(FakeGauge(live_reply=live(raw, unit, decimals)))
    device.connect()
    measurement = device.read_measurement()
    assert measurement.value == pytest.approx(recorded[0]) and measurement.unit == recorded[1]
    shown, shown_unit = DisplayUnits().show_reading("pressure", measurement.value, measurement.unit)
    assert shown_unit == "psi" and shown == pytest.approx(psi, rel=1e-5)


def test_display_unit_choice_and_native():
    assert DisplayUnits(differential_pressure="mbar").show_reading("pressure", 1.0, "psi") == pytest.approx((68.947573, "mbar"))
    assert DisplayUnits(differential_pressure="native").show_reading("pressure", 1.0, "kPa") == (1.0, "kPa")
    # Absolute units on a channel named pressure are not differential.
    assert reading_quantity("pressure", "psia") is None
    assert reading_quantity("pressure", "inH2O") is Quantity.DIFFERENTIAL_PRESSURE
    with pytest.raises(ValueError):
        DisplayUnits(differential_pressure="psia")


def test_old_runs_keep_recorded_units_new_runs_fix_their_choice():
    old = export_units({"extra": {"export_units": '{"pressure": "psia", "flow": "SCCM", "current": "mA", "density": "mA/cm²"}'}})
    assert old.differential_pressure == "native"
    new = export_units({"extra": {"export_units": DisplayUnits(differential_pressure="kPa").as_dict()}})
    assert new.differential_pressure == "kPa"


def test_airflow_units_and_unknown_codes_are_refused():
    with pytest.raises(ManometerProtocolError, match="airflow"):
        parse_live(live(10, unit=13)).require_pressure()
    with pytest.raises(ManometerProtocolError, match="unit code"):
        parse_live(live(10, unit=15))
    with pytest.raises(ManometerProtocolError, match="mode"):
        parse_live(live(10, mode=9))
    with pytest.raises(ManometerProtocolError):
        parse_live(b"D3W" + bytes(13))


def test_connect_disables_auto_off_and_reads_back():
    device, gauge = make_device()
    device.connect()
    assert device.status is DeviceStatus.READY
    assert gauge.commands()[:4] == [b"C1W", b"C3R", b"C3W", b"C3R"]
    assert gauge.writes[0][3] == 1  # Link on.
    assert gauge.writes[2][3:10] == bytes.fromhex("00 00 00 05 00 00 ff")  # Only auto-off changed.
    assert device.settings.auto_off_minutes == 0
    assert device.settings_before_change.auto_off_minutes == 10


def test_settings_already_right_are_not_rewritten_and_keep_awake_off_writes_nothing():
    device, gauge = make_device(FakeGauge(settings=b"D3W" + bytes.fromhex("00 00 00 05 00 00 ff")))
    device.connect()
    assert b"C3W" not in gauge.commands()
    device, gauge = make_device(keep_awake=False)
    device.connect()
    assert b"C3W" not in gauge.commands()
    assert device.settings.auto_off_minutes == 10


def test_rejected_settings_write_fails_the_connection():
    gauge = FakeGauge(); gauge.accept_writes = False
    device, _ = make_device(gauge)
    with pytest.raises(RuntimeError, match="did not accept"):
        device.connect()
    assert device.status is DeviceStatus.FAULTED and not gauge.is_open


def test_no_delete_or_other_writes_are_ever_sent():
    device, gauge = make_device()
    device.connect()
    for _ in range(3):
        device.read_measurements()
    assert set(gauge.commands()) <= {b"C1W", b"C3R", b"C3W", b"C4R"}


def test_reading_quality_follows_mode_and_over_range():
    device, gauge = make_device()
    device.connect()
    (reading,) = device.read_measurements()
    assert (reading.channel, reading.measurement.unit, reading.measurement.quality) == ("pressure", "kPa", Quality.GOOD)
    assert reading.measurement.value == pytest.approx(0.01)
    gauge.live_reply = live(5000, over=1)
    assert device.read_measurement().quality is Quality.UNCERTAIN
    gauge.live_reply = live(42, mode=GaugeMode.MAX)
    assert device.read_measurement().quality is Quality.BAD


def test_switched_off_gauge_faults_for_passive_reconnect_and_recovers():
    device, gauge = make_device()
    device.connect()
    gauge.switched_on = False
    with pytest.raises(RuntimeError, match="switched on"):
        device.read_measurement()
    assert device.status is DeviceStatus.FAULTED and device.passive_reconnect
    device.disconnect()
    gauge.switched_on = True
    gauge.settings[5] = 10  # Came back with auto-off re-enabled.
    device.connect()
    assert device.status is DeviceStatus.READY
    assert device.settings.auto_off_minutes == 0


def test_stale_reply_is_discarded_before_the_next_request():
    device, gauge = make_device()
    device.connect()
    gauge.queue.append(live(999))
    assert device.read_measurement().value == pytest.approx(0.01)


def test_profile_configuration_and_factory():
    configuration = configuration_from_profile(profile(settings={"keep_awake": False}), "manometer")
    assert configuration == ManometerConfiguration("manometer", None, 1.0, False)
    manager = create_device_manager(profile())
    assert isinstance(manager.get("manometer"), DanoplusManometer)
    with pytest.raises(ValueError, match="pressure-sensor role"):
        configuration_from_profile(profile(capability=DeviceCapability.TEMPERATURE_SENSOR), "manometer")
    wrong_ids = replace(profile(), connections=(ConnectionDefinition("mano_usb", "usb_hid", {"vendor_id": 1}),))
    with pytest.raises(DeviceFactoryError, match="4348:55FF"):
        create_device_manager(wrong_ids)


def test_hidapi_transport_requires_one_unambiguous_gauge():
    class FakeHid:
        """Mimics hidapi: an untimed read on a blocking handle never returns."""
        def __init__(self): self.opened = None; self.sent = []; self.nonblocking = False
        def open_path(self, path): self.opened = path
        def set_nonblocking(self, enabled): self.nonblocking = enabled
        def close(self): pass
        def write(self, data): self.sent.append(data); return len(data)
        def read(self, size, timeout_ms=0):
            assert timeout_ms > 0 or self.nonblocking, "would block forever"
            return []

    hid = FakeHid()
    transport = HidapiReportTransport(0x4348, 0x55FF, 16, device_factory=lambda: hid,
                                      path_lister=lambda v, p: ("only",))
    transport.open()
    transport.write(b"C4R" + b"#" * 13)
    assert hid.opened == b"only" and hid.sent == [[0, *b"C4R", *b"#" * 13]]
    assert transport.read(timeout_seconds=0.01) == b""
    transport.discard_pending()
    for paths, message in (((), "No USB HID"), (("a", "b"), "set hid_path")):
        other = HidapiReportTransport(0x4348, 0x55FF, 16, device_factory=FakeHid, path_lister=lambda v, p, paths=paths: paths)
        with pytest.raises(OSError, match=message):
            other.open()


def test_diagnostic_reports_settings_change_and_reading():
    result = read_manometer(ManometerConfiguration("manometer", timeout_seconds=0.05), FakeGauge())
    text = result.summary()
    assert "0.01 kPa" in text and "not in psi" in text and "auto-off 10 min -> never" in text


def test_device_setup_adds_checked_manometer(tmp_path):
    base = replace(load_rig_profile("rig-profile.example.toml"), connections=(), device_roles=())
    seen = []

    def checker(configuration):
        seen.append(configuration)
        return read_manometer(configuration, FakeGauge())

    path = tmp_path / "rig-profile.toml"
    model = DeviceSetupViewModel(base, profile_path=path, manometer_checker=checker)
    result = model.add_manometer_and_check(AddManometerRequest("manometer", "DANOPLUS", "Leak check"))
    assert result.succeeded, result.technical_details
    saved = load_rig_profile(path)
    role = saved.get_role("manometer")
    assert role.capability is DeviceCapability.PRESSURE_SENSOR_DIFFERENTIAL
    assert role.settings["keep_awake"] is True
    assert saved.get_connection(role.connection_id).parameters["vendor_id"] == 0x4348
    assert seen[0].keep_awake is True
    second = model.add_manometer_and_check(AddManometerRequest("manometer2", "DANOPLUS 2", ""))
    assert not second.succeeded and "already configured" in second.technical_details
