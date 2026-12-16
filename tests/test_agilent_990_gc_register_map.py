import base64
import json
from pathlib import Path

import pytest

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.register_map import (
    RegisterType, decode_block, decode_float_cdab, decode_int16, decode_int32_abcd, encode_row,
    load_register_map, parse_register_map, registers_hex,
)

MAPS = Path(__file__).parent / "captures" / "agilent_990_gc"
V1, V2 = MAPS / "GC_Modbus_v1.wmod", MAPS / "GC_Modbus_v2.wmod"


@pytest.mark.parametrize(("raw", "expected"), [
    ([0, 16928], 40.0),  # Cabinet temperature
    ([32103, 17097], 100.745),  # Ambient pressure
    ([20352, 18499], 199998.0),  # Column pressure ch1, Pa
    ([13107, 16865], 28.15),  # Composite retention time
    ([23762, 17534], 1017.45),  # CO2 amount
    ([29204, 19610], 8.0974e7),  # CO2 height
])
def test_floats_are_cdab(raw, expected) -> None:
    assert decode_float_cdab(*raw) == pytest.approx(expected, rel=1e-5)


def test_int32_is_abcd_and_int16_is_signed() -> None:
    assert decode_int32_abcd(0, 96) == 96  # Run number
    assert decode_int32_abcd(1, 0) == 65536
    assert decode_int32_abcd(0xFFFF, 0xFFFF) == -1
    assert decode_int16(4) == 4  # Unknown peaks
    assert decode_int16(0xFFFF) == -1


def test_v1_map_is_67_rows_over_0_to_117_and_named_after_its_file() -> None:
    register_map = load_register_map(V1)
    assert len(register_map.rows) == 67
    assert (register_map.start, register_map.count) == (0, 118)
    assert register_map.name == "GC_Modbus_v1"  # v1 exports carry no "fn"
    assert len(register_map.sha256) == 64
    assert codes.RESULTS_AVAILABLE not in {row.parameter for row in register_map.rows}


def test_v2_map_adds_results_available_at_118() -> None:
    register_map = load_register_map(V2)
    assert len(register_map.rows) == 68
    assert (register_map.start, register_map.count) == (0, 119)
    assert register_map.name == "GC_Modbus_v2"
    last = register_map.rows[-1]
    assert (last.address, last.parameter, last.data_type) == (118, codes.RESULTS_AVAILABLE, RegisterType.INT16)


def test_map_types_follow_the_register_list() -> None:
    rows = {row.key: row for row in load_register_map(V1).rows}
    assert rows[(codes.RUN_NUMBER, 0, 0)].data_type is RegisterType.INT32
    assert rows[(codes.RUNNING_TIME, 0, 0)].data_type is RegisterType.INT32
    assert rows[(codes.CABINET_TEMPERATURE, 0, 0)].data_type is RegisterType.FLOAT
    assert rows[(codes.UNKNOWN_PEAKS, 0, 0)].data_type is RegisterType.INT16
    assert rows[(codes.PEAK_AMOUNT, 2, 2)].address == 70  # CO2 amount
    assert rows[(codes.PEAK_AMOUNT, 1, 1)].address == 22  # H2 amount


def test_whole_block_decodes_by_the_maps_types() -> None:
    register_map = load_register_map(V1)
    block = [0] * register_map.count
    block[0:2] = [0, 96]
    block[10:12] = [0, 16928]
    block[70:72] = [23762, 17534]
    block[105] = 4
    values = decode_block(register_map, block)
    assert values[(codes.RUN_NUMBER, 0, 0)] == 96
    assert values[(codes.CABINET_TEMPERATURE, 0, 0)] == pytest.approx(40.0)
    assert values[(codes.PEAK_AMOUNT, 2, 2)] == pytest.approx(1017.45, rel=1e-5)
    assert values[(codes.UNKNOWN_PEAKS, 0, 0)] == 4
    assert registers_hex(block[:2]) == "0000 0060"


def test_encoding_round_trips() -> None:
    register_map = load_register_map(V1)
    for row in register_map.rows:
        value = 1234.5 if row.data_type is RegisterType.FLOAT else -7
        words = encode_row(row, value)
        assert len(words) == row.data_type.width
        decoded = {RegisterType.FLOAT: decode_float_cdab, RegisterType.INT32: decode_int32_abcd}.get(
            row.data_type, decode_int16)(*words)
        assert decoded == pytest.approx(value)


def _wmod(rows, **top) -> bytes:
    return base64.b64encode(json.dumps({"protocol_mode": "MODICON", "shift_registers": 0, "rows": rows,
                                        **top}).encode())


def _row(address, dtype=1, param=1, channel=0, peak=0, reg_type=3):
    return {"reg_addr": address, "reg_type": reg_type, "reg_dtype": dtype, "param": param,
            "channel": channel, "peaknr": peak}


@pytest.mark.parametrize(("raw", "message"), [
    (b"not base64 at all!", "base64"),
    (_wmod([]), "no rows"),
    (_wmod([_row(0, dtype=3), _row(1, param=2)]), "overlap"),
    (_wmod([_row(0), _row(200, param=2)]), "one read allows"),
    (_wmod([_row(0, reg_type=4)]), "not an input register"),
    (_wmod([_row(0), _row(1)]), "mapped twice"),
    (_wmod([_row(0)], shift_registers=1), "shift"),
    (_wmod([_row(0)], total=2), "says 2 rows"),
])
def test_bad_maps_are_refused(raw, message) -> None:
    with pytest.raises(ValueError, match=message):
        parse_register_map(raw)


def test_hash_is_of_the_file_bytes() -> None:
    import hashlib
    assert load_register_map(V1).sha256 == hashlib.sha256(V1.read_bytes()).hexdigest()
