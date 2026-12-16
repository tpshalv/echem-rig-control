"""A stand-in GC on Modbus TCP, for tests and for trying the app without the GC.

Serves input registers (function code 4) from a simulator. Every other
function code, writes included, is answered "illegal function" and counted
in ``refused_requests``, so tests can prove the driver never writes.
``unplug()`` drops every connection and refuses new ones until ``plug_in()``.

Run on its own (Ctrl+C stops it):

    python -m rig_control.devices.agilent_990_gc.mock_server --wmod GC_Modbus_v1.wmod --port 5020

then point the GC's connection at 127.0.0.1:5020.
"""

import argparse
import socket
import socketserver
import struct
import threading
from collections.abc import Callable

READ_INPUT_REGISTERS = 4
ILLEGAL_FUNCTION, ILLEGAL_ADDRESS = 1, 2


class _Handler(socketserver.BaseRequestHandler):
    server: "_Server"

    def handle(self) -> None:
        owner = self.server.owner
        connection: socket.socket = self.request
        with owner._lock:
            owner._connections.add(connection)
            owner.connections_accepted += 1
        try:
            while not owner._unplugged.is_set():
                header = _receive(connection, 7)
                if header is None:
                    return
                transaction, protocol, length, unit = struct.unpack(">HHHB", header)
                body = _receive(connection, length - 1)
                if body is None or protocol != 0 or not body:
                    return
                connection.sendall(owner._answer(transaction, unit, body))
        except OSError:
            return
        finally:
            with owner._lock:
                owner._connections.discard(connection)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    owner: "MockGcServer"

    def verify_request(self, request, client_address) -> bool:
        return not self.owner._unplugged.is_set()


class MockGcServer:
    def __init__(self, registers: Callable[[], list[int]], *, start_address: int = 0,
                 host: str = "127.0.0.1", port: int = 0) -> None:
        self._registers = registers
        self._start = start_address
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._unplugged = threading.Event()
        self._server = _Server((host, port), _Handler)
        self._server.owner = self
        self._thread: threading.Thread | None = None
        self.refused_requests: list[int] = []  # Function codes that were not reads
        self.reads = 0
        self.connections_accepted = 0

    @property
    def address(self) -> tuple[str, int]:
        return self._server.server_address[:2]

    def start(self) -> "MockGcServer":
        self._thread = threading.Thread(target=self._server.serve_forever, name="mock-gc-modbus", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.unplug()
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "MockGcServer":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()

    def unplug(self) -> None:
        """As if the cable were pulled: drop connections, refuse new ones."""
        self._unplugged.set()
        with self._lock:
            connections = list(self._connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()

    def plug_in(self) -> None:
        self._unplugged.clear()

    def _answer(self, transaction: int, unit: int, pdu: bytes) -> bytes:
        function = pdu[0]
        if function != READ_INPUT_REGISTERS or len(pdu) != 5:
            with self._lock:
                self.refused_requests.append(function)
            return _frame(transaction, unit, bytes((function | 0x80, ILLEGAL_FUNCTION)))
        address, count = struct.unpack(">HH", pdu[1:5])
        block = self._registers()
        offset = address - self._start
        if not 1 <= count <= 125 or offset < 0 or offset + count > len(block):
            return _frame(transaction, unit, bytes((function | 0x80, ILLEGAL_ADDRESS)))
        with self._lock:
            self.reads += 1
        words = block[offset:offset + count]
        return _frame(transaction, unit, bytes((function, 2 * count)) + struct.pack(f">{count}H", *words))


def _frame(transaction: int, unit: int, pdu: bytes) -> bytes:
    return struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit) + pdu


def _receive(connection: socket.socket, size: int) -> bytes | None:
    data = b""
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def main(argv: list[str] | None = None) -> int:
    from rig_control.devices.agilent_990_gc.register_map import load_register_map
    from rig_control.devices.agilent_990_gc.simulator import CyclingGcSimulator

    parser = argparse.ArgumentParser(description="Simulated Agilent 990 GC on Modbus TCP (read-only).")
    parser.add_argument("--wmod", required=True, help="PROstation .wmod register map")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5020)
    parser.add_argument("--run-time", type=float, default=60.0)
    parser.add_argument("--cycle", type=float, default=75.0)
    args = parser.parse_args(argv)
    register_map = load_register_map(args.wmod)
    simulator = CyclingGcSimulator(register_map, run_time_s=args.run_time, cycle_s=args.cycle)
    server = MockGcServer(simulator.registers, start_address=register_map.start, host=args.host, port=args.port)
    print(f"Simulated GC ({register_map.name}) on {args.host}:{server.address[1]}; Ctrl+C stops.")
    try:
        server._server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server._server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
