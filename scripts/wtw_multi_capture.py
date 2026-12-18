"""Capture what a WTW Multi 3620 IDS sends on its USB-B (virtual COM) port.

    python scripts/wtw_multi_capture.py COM7
    python scripts/wtw_multi_capture.py COM7 --baud 9600 --seconds 120

Run without arguments for guided capture. To build the portable Windows tool:
    python -m PyInstaller --onefile --paths src --specpath build --name wtw-capture scripts/wtw_multi_capture.py

The meter has no documented command set: it only sends. Per the operating
manual (ba77169e01, sections 11.6.1, 13.3, 13.5, 16.1) it transmits:

- the displayed values of all connected sensors on a short <PRT> press,
- the same at an interval after a long <PRT__> press,
- every dataset stored with <STO> or by automatic storage,
- a calibration record at the end of each calibration.

Serial settings are 1200-19200 baud (meter default 4800), 8 data bits, no
parity, RTS/CTS handshake. The manual gives 1 stop bit in 13.3 and 2 in
16.1; receiving with 1 copes with either. This script writes nothing to the
port. It records every byte with a host timestamp so the record format
(ASCII vs CSV, line endings, separators) can be read off exactly.

Requires, in a checkout: pip install -e .[hardware]
"""

import argparse
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import serial
from serial.tools import list_ports

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from rig_control.app_paths import device_dumps_directory


DEFAULT_BAUD_RATE = 4800


def _open_log():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    directories = [device_dumps_directory(), Path.cwd()]
    if getattr(sys, "frozen", False):
        directories.insert(0, Path(sys.executable).parent)
    for directory in directories:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"wtw-multi-capture-{stamp}.txt"
            return path.open("x", encoding="utf-8", newline="")
        except OSError:
            continue
    raise OSError("no writable directory for the capture file")


def _choose_port() -> str | None:
    print("WTW Multi 3620 IDS | USB-B capture")
    print("Connect the meter and close any other program using its port.")
    print("If unsure, unplug and reconnect the USB cable, refreshing each time.")
    while True:
        ports = {p.device.upper(): p for p in sorted(list_ports.comports())}
        print("\nAvailable serial ports")
        for name, port in ports.items():
            hint = "  (possible meter)" if (port.vid, port.pid) == (0x10C4, 0xEA60) else ""
            print(f"  {name}  {port.description}{hint}")
        print("No new port? Check Device Manager for a missing CP210x USB driver.")
        choice = input("Type the meter's COM port, Enter to refresh or Q to quit: ").strip().upper()
        if choice == "Q":
            return None
        if choice.isdigit():
            choice = "COM" + choice
        if choice in ports:
            return ports[choice].device
        if choice:
            print("Choose a port from the list.")


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("port", nargs="?", help="virtual COM port of the meter, e.g. COM7")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD_RATE)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument(
        "--no-rtscts",
        action="store_true",
        help="disable RTS/CTS handshake (try this if nothing arrives)",
    )
    options = parser.parse_args(arguments)

    guided = options.port is None
    if guided:
        options.port = _choose_port()
        if not options.port:
            return 0
        print("Check System / Interface on the meter. ASCII and CSV both work.")
        while True:
            baud = input(f"Meter baud rate [Enter for {options.baud}]: ").strip()
            if not baud:
                break
            if baud in ("1200", "2400", "4800", "9600", "19200"):
                options.baud = int(baud)
                break
            print("Choose 1200, 2400, 4800, 9600 or 19200.")
    try:
        return _capture(options)
    except OSError as error:
        print(f"Capture failed on {options.port}: {error}")
        return 1
    finally:
        if guided:
            input("Press Enter to close.")


def _capture(options: argparse.Namespace) -> int:
    connection = serial.Serial(
        port=options.port,
        baudrate=options.baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        rtscts=not options.no_rtscts,
        timeout=0.2,
    )
    raw = bytearray()
    with connection, _open_log() as log:
        output_path = log.name
        print(f"Listening on {options.port} at {options.baud} baud for {options.seconds:g} s.")
        print("With a reading displayed, press PRT briefly for one record.")
        print("Hold PRT to set up interval output. Ctrl+C ends the capture early.")
        print(f"Saving to {output_path}\n")
        deadline = time.monotonic() + options.seconds
        log.write(
            f"# port={options.port} baud={options.baud} "
            f"rtscts={not options.no_rtscts} started={datetime.now().isoformat()}\n"
        )
        try:
            while time.monotonic() < deadline:
                chunk = connection.read(4096)
                if not chunk:
                    continue
                raw.extend(chunk)
                line = f"{datetime.now().isoformat(timespec='milliseconds')} {chunk!r}"
                print(line)
                log.write(line + "\n")
                log.flush()
        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            log.write("\n# decoded (latin-1)\n")
            log.write(raw.decode("latin-1"))

    print(f"\n{len(raw)} bytes captured. Saved to {output_path}")
    if not raw:
        print("Nothing arrived. Check the baud rate and press PRT while a reading is displayed.")
        return 1
    print("Check the readings against the display and take the text file back with you.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
