import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rig_control.devices.agilent_990_gc.build import create_gc
from rig_control.devices.agilent_990_gc.configuration import (
    GcConfiguration, GcSettings, PeakSlot, load_settings, settings_to_toml, write_default_settings,
)
from rig_control.devices.agilent_990_gc.driver import CONNECTED, DISCONNECTED, STALE, Agilent990Gc
from rig_control.devices.agilent_990_gc.mock_server import MockGcServer
from rig_control.devices.agilent_990_gc.modbus import ModbusTcpInputRegisters
from rig_control.devices.agilent_990_gc.register_map import load_register_map
from rig_control.devices.agilent_990_gc.simulator import NOMINAL_PEAKS, GcSimulator, SimulatedInputRegisters
from rig_control.devices.agilent_990_gc.store import GcDataStore, read_latest_records
from rig_control.models import DeviceStatus
from rig_control.rig_profile import (
    ConnectionDefinition, DeviceBackend, DeviceCapability, DeviceRole, RigProfile,
)

WMOD = Path(__file__).parent / "captures" / "agilent_990_gc" / "GC_Modbus_v1.wmod"
MAP = load_register_map(WMOD)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
        self.seconds = 1000.0

    def tick(self, seconds: float = 2.0) -> None:
        self.now += timedelta(seconds=seconds)
        self.seconds += seconds


def make_gc(source, tmp_path, clock, events=None, settings=None, recording=None) -> Agilent990Gc:
    gc = Agilent990Gc(GcConfiguration("gc", wmod_path=str(WMOD)), source,
                      event_sink=(lambda event, _details: events.append(event)) if events is not None else None,
                      settings_loader=lambda: settings or GcSettings(), clock=lambda: clock.now,
                      seconds=lambda: clock.seconds, gc_timezone=UTC)
    gc.attach_store(GcDataStore("gc", tmp_path / "archive", recording or (lambda: None)))
    return gc


def poll(gc, clock, times=1):
    result = None
    for _ in range(times):
        result = gc.read_measurements()
        clock.tick()
    return result


def test_reads_the_whole_map_in_one_request_over_tcp_and_never_writes(tmp_path) -> None:
    pytest.importorskip("pymodbus")
    simulator = GcSimulator(MAP)
    simulator.post_run_number(95, datetime(2026, 12, 15, 9, 55))
    simulator.post_results(NOMINAL_PEAKS)
    clock = Clock()
    with MockGcServer(simulator.registers) as server:
        host, port = server.address
        gc = make_gc(ModbusTcpInputRegisters(host, port, timeout_seconds=1.0), tmp_path, clock)
        gc.connect()
        assert gc.status is DeviceStatus.READY
        readings = {r.channel: r.measurement for r in poll(gc, clock, 3)}
        gc.disconnect()
    assert server.reads == 4  # connect + 3 polls, one request each
    assert server.refused_requests == []  # Nothing but function code 4 was sent
    assert readings["cabinet_temperature"].value == pytest.approx(40.0)
    assert readings["ch1_column_pressure"].unit == "Pa"
    records = read_latest_records(tmp_path / "archive" / "gc" / "gc-runs_2026-12.jsonl")
    assert [r["status"] for r in records] == ["present_at_startup"]
    assert records[0]["run_number"] == 95


def test_mock_server_refuses_writes() -> None:
    import socket
    import struct
    with MockGcServer(GcSimulator(MAP).registers) as server:
        with socket.create_connection(server.address, timeout=2) as connection:
            # Write single register (function 6) to address 0.
            connection.sendall(struct.pack(">HHHBBHH", 1, 0, 6, 1, 6, 0, 1))
            reply = connection.recv(64)
    assert reply[7:9] == bytes((0x86, 1))  # Illegal function
    assert server.refused_requests == [6]


def test_unplugging_and_replugging_recovers_without_giving_up(tmp_path) -> None:
    pytest.importorskip("pymodbus")
    simulator = GcSimulator(MAP)
    clock, events = Clock(), []
    with MockGcServer(simulator.registers) as server:
        host, port = server.address
        gc = make_gc(ModbusTcpInputRegisters(host, port, timeout_seconds=0.5), tmp_path, clock, events)
        gc.connect()
        poll(gc, clock)
        server.unplug()
        for _ in range(8):  # Long outage: several backoff steps
            with pytest.raises(ConnectionError):
                gc.read_measurements()
            clock.tick(30)
        assert gc.status is DeviceStatus.DEGRADED
        assert gc.status_snapshot().connection == DISCONNECTED
        server.plug_in()
        clock.tick(60)
        poll(gc, clock)
        assert gc.status is DeviceStatus.READY
        assert gc.status_snapshot().connection == CONNECTED
        gc.disconnect()
    messages = [e.message for e in events]
    assert sum("connection lost" in m for m in messages) == 1
    assert any(m.startswith("GC connection restored after") for m in messages)


def test_gc_off_at_startup_is_retried_from_the_polls(tmp_path) -> None:
    simulator = GcSimulator(MAP)
    source = SimulatedInputRegisters(simulator.registers, MAP)
    source.unplugged = True
    clock, events = Clock(), []
    gc = make_gc(source, tmp_path, clock, events)
    with pytest.raises(RuntimeError, match="Retrying while monitoring"):
        gc.connect()
    source.unplugged = False
    clock.tick(5)
    poll(gc, clock)
    assert gc.status is DeviceStatus.READY
    assert "GC connected." in [e.message for e in events]


def test_a_run_is_saved_once_confirmed_with_results_channels(tmp_path) -> None:
    simulator = GcSimulator(MAP)
    simulator.post_run_number(95, datetime(2026, 12, 15, 9, 55))
    simulator.post_results(NOMINAL_PEAKS)
    clock = Clock()
    run_folder = tmp_path / "run"
    recording = {"on": False}
    gc = make_gc(SimulatedInputRegisters(simulator.registers, MAP), tmp_path, clock,
                 settings=GcSettings(slots=(PeakSlot(1, 1, "H2", amount_unit="ppm"),
                                            PeakSlot(1, 2, "CO", amount_unit="ppm"))),
                 recording=lambda: run_folder if recording["on"] else None)
    gc.connect()
    recording["on"] = True
    simulator.post_run_number(96, datetime(2026, 12, 15, 10, 0))
    poll(gc, clock)
    peaks = dict(NOMINAL_PEAKS)
    peaks[(1, 2)] = None
    simulator.post_results(peaks)
    channels = [{r.channel: r.measurement for r in poll(gc, clock)} for _ in range(4)]
    with_results = [c for c in channels if "run_number" in c]
    assert len(with_results) == 1  # Results reach the shared journal once per run
    results = with_results[0]
    assert results["run_number"].value == 96
    assert results["h2_amount"].value == pytest.approx(1500.0)
    assert results["co_detected"].value == 0 and results["co_amount"].value == 0
    assert results["co_height"].value == results["co_area"].value == 0 and "co_rt" not in results
    assert "ch1_spare_4_amount" not in results  # Disabled slots are left out
    run_records = read_latest_records(run_folder / "gc" / "gc-runs.jsonl", include_transient=True)
    assert [r["status"] for r in run_records] == ["transient", "confirmed"]
    csv_lines = (run_folder / "gc" / "gc-runs.csv").read_text(encoding="utf-8").splitlines()
    assert len(csv_lines) == 3 and "ch1_p1_amount" in csv_lines[0]
    sidecars = list((run_folder / "gc" / "gc-metadata").glob("*.json"))
    assert len(sidecars) == 1
    metadata = json.loads(sidecars[0].read_text(encoding="utf-8"))
    assert metadata["map"]["name"] == "GC_Modbus_v1" and len(metadata["map"]["rows"]) == 67
    assert metadata["units"]["column_pressure_pa"] == "Pa"
    archive = read_latest_records(tmp_path / "archive" / "gc" / "gc-runs_2026-12.jsonl")
    assert [r["status"] for r in archive] == ["present_at_startup", "confirmed"]


def test_status_goes_stale_when_reads_stop(tmp_path) -> None:
    clock = Clock()
    gc = make_gc(SimulatedInputRegisters(GcSimulator(MAP).registers, MAP), tmp_path, clock)
    gc.connect()
    assert gc.status_snapshot().connection == CONNECTED
    clock.tick(10)
    assert gc.status_snapshot().connection == STALE


def test_settings_changes_apply_without_reconnecting(tmp_path) -> None:
    clock, events = Clock(), []
    simulator = GcSimulator(MAP)
    gc = make_gc(SimulatedInputRegisters(simulator.registers, MAP), tmp_path, clock, events)
    gc.connect()
    slots = tuple(PeakSlot(s.channel, s.peak_number, "Hydrogen" if s.label == "H2" else s.label, s.enabled,
                           "ppm", s.rt_min_s, s.rt_max_s) for s in gc.settings.slots)
    gc.apply_settings(GcSettings(slots=slots, transit_delay_s=30, version="v2"))
    simulator.post_run_number(96, datetime(2026, 12, 15, 10, 0))
    simulator.post_results(NOMINAL_PEAKS)
    results = {}
    for _ in range(5):
        results.update({r.channel: r.measurement for r in poll(gc, clock)})
    assert results["hydrogen_amount"].unit == "ppm"
    assert any("settings changed" in e.message for e in events)
    assert gc.status_snapshot().latest_confirmed["transit_delay_s"] == 30


def test_settings_file_round_trips(tmp_path) -> None:
    path = tmp_path / "gc.toml"
    write_default_settings(path)
    settings = load_settings(path)
    assert settings.slot(1, 1).label == "H2" and settings.slot(1, 1).rt_max_s == 52
    assert not settings.slot(2, 4).enabled
    changed = GcSettings(slots=settings.slots, transit_delay_s=12.5, method_run_time_s=60,
                         code_names={"calibration_status": {2: 'out of "date"'}})
    path.write_text(settings_to_toml(changed), encoding="utf-8")
    loaded = load_settings(path)
    assert loaded.transit_delay_s == 12.5 and loaded.method_run_time_s == 60
    assert loaded.code_names == {"calibration_status": {2: 'out of "date"'}}
    assert loaded.version != settings.version  # Hash of the file


def test_bad_settings_are_refused() -> None:
    with pytest.raises(ValueError, match="both"):
        PeakSlot(1, 1, "H2", rt_min_s=1.0)
    with pytest.raises(ValueError, match="different labels"):
        GcSettings(slots=(PeakSlot(1, 1, "H2"), PeakSlot(1, 2, "h2")))
    with pytest.raises(ValueError, match="wmod"):
        GcConfiguration("gc")


def test_simulated_role_builds_and_cycles(tmp_path) -> None:
    profile = RigProfile(
        profile_id="test", friendly_name="Test", connections=(),
        device_roles=(DeviceRole("gc", "Micro GC", DeviceCapability.GAS_CHROMATOGRAPH, "agilent_990_gc",
                                 backend=DeviceBackend.SIMULATED,
                                 settings={"wmod_path": str(WMOD), "settings_path": str(tmp_path / "gc.toml")}),),
    )
    gc = create_gc(profile, "gc")
    gc.connect()
    assert {r.channel for r in gc.read_measurements()} >= {"instrument_state", "running_time"}
    gc.disconnect()
    assert (tmp_path / "gc.toml").exists()  # Defaults written for the Settings page to edit


def test_real_role_needs_a_modbus_tcp_connection(tmp_path) -> None:
    role = DeviceRole("gc", "Micro GC", DeviceCapability.GAS_CHROMATOGRAPH, "agilent_990_gc",
                      connection_id="gc_link", settings={"wmod_path": str(WMOD)})
    good = RigProfile(profile_id="t", friendly_name="T", device_roles=(role,), connections=(
        ConnectionDefinition("gc_link", "modbus_tcp", {"host": "192.168.100.100", "port": 502}),))
    assert create_gc(good, "gc").configuration.host == "192.168.100.100"
    bad = RigProfile(profile_id="t", friendly_name="T", device_roles=(role,), connections=(
        ConnectionDefinition("gc_link", "serial_text", {"port": "COM3"}),))
    with pytest.raises(ValueError, match="modbus_tcp"):
        create_gc(bad, "gc")
