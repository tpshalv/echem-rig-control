"""Small MCP2221(A) I2C client and SHT45 protocol.

Command layouts follow Microchip DS20005565E and Sensirion SHT4x v6.6.
"""

from time import monotonic, sleep

from rig_control.transports.hid_report import HidReportTransport


USB_VENDOR_ID = 0x04D8
USB_PRODUCT_ID = 0x00DD
I2C_ADDRESS = 0x44
REPORT_SIZE = 64


def crc8(data: bytes) -> int:
    result = 0xFF
    for byte in data:
        result ^= byte
        for _ in range(8):
            result = ((result << 1) ^ (0x31 if result & 0x80 else 0)) & 0xFF
    return result


class Mcp2221I2c:
    def __init__(self, transport: HidReportTransport, timeout_seconds: float = 1.0):
        self.transport = transport
        self.timeout_seconds = timeout_seconds

    def _exchange(self, command: bytes) -> bytes:
        self.transport.write(command.ljust(REPORT_SIZE, b"\0"))
        reply = self.transport.read(timeout_seconds=self.timeout_seconds)
        if len(reply) != REPORT_SIZE or reply[0] != command[0]:
            raise OSError(f"Invalid MCP2221 reply to 0x{command[0]:02X}")
        return reply

    def start(self) -> None:
        # 100 kHz, supported by the sensor and tolerant of breakout wiring.
        reply = self._exchange(bytes((0x10, 0, 0, 0x20, 118)))
        if reply[1] or reply[3] != 0x20:
            raise OSError("Could not set MCP2221 I2C speed")

    def _wait_idle(self, *, require_ack: bool = False) -> None:
        deadline = monotonic() + self.timeout_seconds
        while monotonic() < deadline:
            status = self._exchange(b"\x10")
            if status[1]:
                raise OSError("MCP2221 status failed")
            if status[8] == 0:
                if require_ack and status[20] & 0x40:
                    raise OSError("I2C sensor did not acknowledge")
                return
            sleep(0.002)
        raise TimeoutError("MCP2221 I2C transfer timed out")

    def write(self, data: bytes) -> None:
        if not 1 <= len(data) <= 60:
            raise ValueError("I2C write length must be 1..60")
        self._wait_idle()
        reply = self._exchange(bytes((0x90, len(data), 0, I2C_ADDRESS << 1)) + data)
        if reply[1]:
            raise OSError(f"MCP2221 I2C write rejected: {reply[1]}")
        self._wait_idle(require_ack=True)

    def read(self, length: int) -> bytes:
        if not 1 <= length <= 60:
            raise ValueError("I2C read length must be 1..60")
        self._wait_idle()
        reply = self._exchange(bytes((0x91, length, 0, (I2C_ADDRESS << 1) | 1)))
        if reply[1]:
            raise OSError(f"MCP2221 I2C read rejected: {reply[1]}")
        deadline = monotonic() + self.timeout_seconds
        data = bytearray()
        while monotonic() < deadline and len(data) < length:
            reply = self._exchange(b"\x40")
            if reply[1] == 0x41 or reply[3] == 127:
                raise OSError("MCP2221 I2C read failed")
            if reply[1] or reply[3] > 60:
                raise OSError("Invalid MCP2221 I2C data response")
            data.extend(reply[4:4 + reply[3]])
            if len(data) < length:
                sleep(0.002)
        if len(data) != length:
            raise TimeoutError("Incomplete SHT45 I2C reading")
        return bytes(data)


class Sht45Protocol:
    def __init__(self, bus: Mcp2221I2c):
        self.bus = bus

    @staticmethod
    def _words(data: bytes) -> tuple[int, int]:
        if len(data) != 6 or crc8(data[:2]) != data[2] or crc8(data[3:5]) != data[5]:
            raise ValueError("SHT45 response has invalid length or CRC")
        return int.from_bytes(data[:2], "big"), int.from_bytes(data[3:5], "big")

    def serial_number(self) -> str:
        self.bus.write(b"\x89")
        sleep(0.002)
        first, second = self._words(self.bus.read(6))
        return f"{first:04X}{second:04X}"

    def heat_pulse(self) -> None:
        """200 mW nominal for 100 ms. The heated sample is never process data."""
        self.bus.write(b"\x32")
        # Allow 110 ms maximum heating time plus the high precision conversion.
        sleep(0.130)
        self._words(self.bus.read(6))

    def measure(self) -> tuple[float, float]:
        self.bus.write(b"\xFD")
        sleep(0.010)
        raw_temperature, raw_humidity = self._words(self.bus.read(6))
        return -45 + 175 * raw_temperature / 65535, -6 + 125 * raw_humidity / 65535
