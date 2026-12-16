"""The GC's Modbus register map, read from PROstation's exported .wmod file.

A .wmod file is base64-encoded compact JSON. The map is never hard-coded:
the GC converts each parameter to the register type chosen in the map, so
decoding follows the map's ``reg_dtype``, not the parameter's own type.

Word order, verified on the real GC (both labelled "Normal" in PROstation):

- Float (2 registers): CDAB, low word first.
- Int32 (2 registers): ABCD, high word first.
- Int16 (1 register): signed, as is.

``realtype_reverse``/``longtype_reverse`` read false on the GC and do not
change the above; ``shift_registers`` is 0 and addresses are 0-based.
"""

import base64
import binascii
import hashlib
import json
import struct
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

#: Modbus allows at most 125 registers in one read; the map is read in one.
MAX_REGISTERS_PER_READ = 125
INPUT_REGISTER = 3


class RegisterType(IntEnum):
    INT16 = 1
    INT32 = 2
    FLOAT = 3

    @property
    def width(self) -> int:
        return 1 if self is RegisterType.INT16 else 2


@dataclass(frozen=True, slots=True)
class MapRow:
    address: int
    data_type: RegisterType
    parameter: int
    channel: int  # 0 mainboard, 1 and 2 the analytical channels
    peak_number: int  # Position in the channel's peak table; 0 = not a peak value

    @property
    def key(self) -> tuple[int, int, int]:
        return (self.parameter, self.channel, self.peak_number)


@dataclass(frozen=True, slots=True)
class RegisterMap:
    name: str
    sha256: str
    rows: tuple[MapRow, ...]
    start: int
    count: int

    @property
    def hash8(self) -> str:
        return self.sha256[:8]

    def describe(self) -> dict[str, object]:
        """JSON-ready copy of the map, for the data sidecar."""
        return {
            "name": self.name, "sha256": self.sha256, "start": self.start, "count": self.count,
            "rows": [
                {"reg_addr": row.address, "reg_dtype": int(row.data_type), "param": row.parameter,
                 "channel": row.channel, "peaknr": row.peak_number}
                for row in self.rows
            ],
        }


def load_register_map(path: str | Path) -> RegisterMap:
    path = Path(path)
    return parse_register_map(path.read_bytes(), fallback_name=path.stem)


def parse_register_map(raw: bytes, *, fallback_name: str = "unnamed map") -> RegisterMap:
    """Parse and check a .wmod file's bytes; the hash is of exactly these bytes.

    Older exports (map v1) carry no ``fn``; the file name stands in for it.
    """
    try:
        document = json.loads(base64.b64decode(raw.strip(), validate=True))
    except (binascii.Error, ValueError) as error:
        raise ValueError(f"Not a .wmod file (base64 JSON expected): {error}") from None
    if not isinstance(document, dict) or not isinstance(document.get("rows"), list):
        raise ValueError(".wmod file has no rows")
    if document.get("protocol_mode", "MODICON") != "MODICON":
        raise ValueError(f"Unsupported .wmod protocol_mode {document.get('protocol_mode')!r}")
    if document.get("shift_registers", 0) != 0:
        raise ValueError("Register shift is not supported: export the map with shift 0")
    rows = []
    for index, item in enumerate(document["rows"]):
        try:
            if item["reg_type"] != INPUT_REGISTER:
                raise ValueError(f"row {index} is not an input register (reg_type {item['reg_type']})")
            row = MapRow(int(item["reg_addr"]), RegisterType(item["reg_dtype"]), int(item["param"]),
                         int(item["channel"]), int(item["peaknr"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"Invalid .wmod row {index}: {error}") from None
        if row.address < 0:
            raise ValueError(f"Invalid .wmod row {index}: negative address")
        rows.append(row)
    if not rows:
        raise ValueError(".wmod file has no rows")
    if "total" in document and document["total"] != len(rows):
        raise ValueError(f".wmod file says {document['total']} rows but holds {len(rows)}")
    rows.sort(key=lambda row: row.address)
    keys: set[tuple[int, int, int]] = set()
    for previous, row in zip(rows, rows[1:]):
        if previous.address + previous.data_type.width > row.address:
            raise ValueError(f"Registers {previous.address} and {row.address} overlap")
    for row in rows:
        if row.key in keys:
            raise ValueError(f"Parameter {row.parameter} channel {row.channel} peak {row.peak_number} "
                             "is mapped twice")
        keys.add(row.key)
    start = rows[0].address
    count = rows[-1].address + rows[-1].data_type.width - start
    if count > MAX_REGISTERS_PER_READ:
        raise ValueError(f"The map spans {count} registers; one read allows {MAX_REGISTERS_PER_READ}")
    return RegisterMap(str(document.get("fn") or fallback_name), hashlib.sha256(raw).hexdigest(),
                       tuple(rows), start, count)


def decode_int16(word: int) -> int:
    return struct.unpack(">h", struct.pack(">H", word & 0xFFFF))[0]


def decode_int32_abcd(high: int, low: int) -> int:
    return struct.unpack(">i", struct.pack(">HH", high & 0xFFFF, low & 0xFFFF))[0]


def decode_float_cdab(low: int, high: int) -> float:
    """Float sent low word first: registers [CD, AB]."""
    return struct.unpack(">f", struct.pack(">HH", high & 0xFFFF, low & 0xFFFF))[0]


def encode_int16(value: int) -> list[int]:
    return [struct.unpack(">H", struct.pack(">h", value))[0]]


def encode_int32_abcd(value: int) -> list[int]:
    return list(struct.unpack(">HH", struct.pack(">i", value)))


def encode_float_cdab(value: float) -> list[int]:
    high, low = struct.unpack(">HH", struct.pack(">f", value))
    return [low, high]


def decode_row(row: MapRow, words: list[int] | tuple[int, ...]) -> float | int:
    if row.data_type is RegisterType.INT16:
        return decode_int16(words[0])
    if row.data_type is RegisterType.INT32:
        return decode_int32_abcd(words[0], words[1])
    return decode_float_cdab(words[0], words[1])


def encode_row(row: MapRow, value: float | int) -> list[int]:
    if row.data_type is RegisterType.INT16:
        return encode_int16(int(value))
    if row.data_type is RegisterType.INT32:
        return encode_int32_abcd(int(value))
    return encode_float_cdab(float(value))


def decode_block(register_map: RegisterMap, registers: list[int] | tuple[int, ...]
                 ) -> dict[tuple[int, int, int], float | int]:
    """Every mapped value from one read of the whole map, keyed by (param, channel, peak)."""
    if len(registers) != register_map.count:
        raise ValueError(f"Expected {register_map.count} registers, got {len(registers)}")
    values = {}
    for row in register_map.rows:
        offset = row.address - register_map.start
        values[row.key] = decode_row(row, registers[offset:offset + row.data_type.width])
    return values


def registers_hex(registers: list[int] | tuple[int, ...]) -> str:
    """The raw block as 4-digit hex words, for re-decoding later."""
    return " ".join(f"{word & 0xFFFF:04X}" for word in registers)
