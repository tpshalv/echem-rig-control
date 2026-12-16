"""Read-only access to the GC's input registers over Modbus TCP.

The GC is started and stopped in PROstation, never from here. This module
can only read input registers (function code 4): it has no write method,
so nothing above it can send a Modbus write by mistake.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable


class InputRegisterSource(ABC):
    """Somewhere input registers can be read from: the GC or a simulator."""

    @abstractmethod
    def open(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @property
    @abstractmethod
    def is_open(self) -> bool: ...

    @abstractmethod
    def read_input_registers(self, address: int, count: int) -> list[int]: ...

    def describe(self) -> str:
        return type(self).__name__


class ModbusTcpInputRegisters(InputRegisterSource):
    """One persistent pymodbus TCP connection, used by one worker at a time."""

    def __init__(self, host: str, port: int = 502, unit_id: int = 1, timeout_seconds: float = 3.0, *,
                 client_factory: Callable | None = None) -> None:
        self._host, self._port, self._unit_id = host, port, unit_id
        self._timeout = timeout_seconds
        self._client_factory = client_factory
        self._client = None

    def describe(self) -> str:
        return f"Modbus TCP {self._host}:{self._port} unit {self._unit_id}"

    @property
    def is_open(self) -> bool:
        return self._client is not None and bool(getattr(self._client, "connected", False))

    def open(self) -> None:
        self.close()
        factory = self._client_factory
        if factory is None:
            try:
                from pymodbus.client import ModbusTcpClient
            except ImportError as error:
                raise RuntimeError("pymodbus is not installed: pip install -e .[hardware]") from error
            factory = ModbusTcpClient
        # retries=0: the driver decides when to try again, so a dead link fails fast.
        client = factory(self._host, port=self._port, timeout=self._timeout, retries=0)
        if not client.connect():
            client.close()
            raise ConnectionError(f"No Modbus TCP connection to {self._host}:{self._port}")
        self._client = client

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing a dead socket must not raise
                pass

    def read_input_registers(self, address: int, count: int) -> list[int]:
        if self._client is None:
            raise ConnectionError("Modbus TCP connection is not open")
        # pymodbus 3.10+ names the unit "device_id" (older releases: "slave").
        response = self._client.read_input_registers(address, count=count, device_id=self._unit_id)
        if response.isError():
            raise IOError(f"GC refused the read of {count} input registers at {address}: {response}")
        registers = list(response.registers)
        if len(registers) != count:
            raise IOError(f"GC returned {len(registers)} registers, expected {count}")
        return registers
