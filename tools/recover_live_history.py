"""Save the live graph history from a running rig-control app, without stopping it.

Double-click the built ``recover-live-history.exe`` (or run this file with
Python 3.14) while the rig app is open. It finds the app, copies every
channel's in-memory graph history out of it, and saves CSV files in a
"Rig data recovery" folder on your Desktop.

It uses Python 3.14's sys.remote_exec to run a tiny read-only snapshot inside
the running app: no devices, setpoints or recordings are touched.

What is recoverable, per channel:
  * the last 8 hours: every reading, at full resolution ("raw");
  * before that, back to when monitoring started: a min/max-thinned copy of
    the whole run (~10,000 points) ("run").

Optional arguments: [PID] [output-folder].
"""

import ast
import json
import os
import subprocess
import sys
import time
from array import array
from datetime import UTC, datetime
from pathlib import Path

# Runs inside the rig app. Builtins and gc only: a packaged app may not
# bundle pickle or traceback. Output: one repr() header line, then raw bytes.
INJECTED = r'''
def _rig_snapshot(out_path, done_path):
    import gc
    try:
        meta, blobs = [], []
        for obj in gc.get_objects():
            cls = type(obj)
            if cls.__name__ != "_ChannelHistory" or not cls.__module__.endswith("operation.model"):
                continue
            parts = []
            for samples in (obj._raw, obj._run):
                parts += [samples.times.tobytes(), samples.values.tobytes(), bytes(samples.qualities)]
            meta.append({
                "identity": obj._identity,
                "qualities": list(obj._qualities),
                "first_time": obj._first_time,
                "lengths": [len(p) for p in parts],
            })
            blobs += parts
        with open(out_path, "wb") as handle:
            handle.write(repr(meta).encode("utf-8") + b"\n")
            for blob in blobs:
                handle.write(blob)
        with open(done_path, "w") as handle:
            handle.write("ok %d" % len(meta))
    except BaseException as error:
        with open(done_path, "w") as handle:
            handle.write("error %r" % (error,))

_rig_snapshot(OUT_PATH, DONE_PATH)
del _rig_snapshot
'''

RIG_EXE_PREFIX = "echem-rig-control"


def main() -> int:
    args = sys.argv[1:]
    print("Rig data recovery\n=================\n")
    if args and args[0].isdigit():
        candidates = [{"ProcessId": int(args.pop(0)), "Name": "given PID"}]
    else:
        candidates = find_rig_processes()
    if not candidates:
        print("Could not find the rig control program running on this PC.")
        print("It must still be open, on this computer, with monitoring on.")
        return 1

    out_root = Path(args[0]) if args else desktop() / "Rig data recovery"
    out_dir = out_root / datetime.now().strftime("%Y-%m-%d %H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    saved = 0
    denied = False
    for process in candidates:
        pid = process["ProcessId"]
        try:
            channels = snapshot(pid, out_dir)
        except PermissionError:
            denied = True
            continue
        except (RuntimeError, OSError) as error:
            # A venv launcher stub is not the real interpreter; skip quietly.
            if "PyRuntime" not in str(error):
                print(f"Process {pid} ({process.get('Name')}): {error}")
            continue
        if channels is None:
            continue
        print(f"Found the rig program (process {pid}): {len(channels)} channels.\n")
        saved += write_csvs(channels, out_dir, suffix="" if saved == 0 else f" ({pid})")

    if saved:
        print(f"\nDone. Your data is in:\n  {out_dir}")
        try:
            os.startfile(out_dir)
        except OSError:
            pass
        return 0
    if denied:
        print("Windows refused access. Right-click this program and choose")
        print("'Run as administrator', then try again.")
    else:
        print("Found the program but could not read its data (see messages above).")
    try:
        out_dir.rmdir()
    except OSError:
        pass
    return 1


def find_rig_processes() -> list[dict]:
    """Rig app processes: the packaged .exe, or Python running rig_control."""

    query = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", query],
        capture_output=True, text=True, creationflags=0x08000000,  # no window
    )
    processes = json.loads(result.stdout or "[]")
    if isinstance(processes, dict):
        processes = [processes]
    found = []
    for process in processes:
        name = (process.get("Name") or "").lower()
        command = (process.get("CommandLine") or "").lower()
        if process["ProcessId"] == os.getpid():
            continue
        if name.startswith(RIG_EXE_PREFIX) and name.endswith(".exe"):
            found.append(process)
        elif name.startswith("python") and ("rig_control" in command or RIG_EXE_PREFIX in command):
            found.append(process)
    return found


def snapshot(pid: int, out_dir: Path) -> list[dict] | None:
    data_path = out_dir / f".snapshot-{pid}.bin"
    done_path = out_dir / f".snapshot-{pid}.done"
    script_path = out_dir / f".snapshot-{pid}.py"
    script_path.write_text(
        f"OUT_PATH = {str(data_path)!r}\nDONE_PATH = {str(done_path)!r}\n" + INJECTED,
        encoding="utf-8",
    )
    try:
        print(f"Asking process {pid} for its graph data...")
        try:
            sys.remote_exec(pid, str(script_path))
        except RuntimeError as error:
            if "main thread" not in str(error):
                raise
            # A packaged (PyInstaller) app never marks its main thread, so
            # find that thread ourselves and leave the same request on it.
            request_exec_on_main_thread(pid, str(script_path))
        # Runs the next time the app's main thread runs Python (its graph refresh).
        deadline = time.monotonic() + 120
        while not done_path.exists():
            if time.monotonic() > deadline:
                print(f"  No reply from process {pid} after 2 minutes; skipping it.")
                return None
            time.sleep(0.5)
        time.sleep(0.5)
        status = done_path.read_text(encoding="utf-8")
        if not status.startswith("ok"):
            print(f"  Process {pid} could not take the snapshot: {status}")
            return None
        return read_snapshot(data_path)
    finally:
        for path in (data_path, done_path, script_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def request_exec_on_main_thread(pid: int, script_path: str) -> None:
    """Do what sys.remote_exec does, but on a thread we pick ourselves.

    sys.remote_exec only targets ``interp->threads.main``, which is set when
    python.exe runs ``__main__`` but never by an embedding launcher such as
    PyInstaller's. Everything else is identical: using the target's own
    _Py_DebugOffsets (CPython 3.14), write the script path into the chosen
    thread state's remote-debugger slot, flag the call pending, and set the
    eval-breaker bit so the interpreter runs it at its next safe point.
    """

    import ctypes
    import re
    import struct
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    kernel32.WriteProcessMemory.argtypes = kernel32.ReadProcessMemory.argtypes
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    psapi.EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    psapi.GetModuleBaseNameW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]

    access = 0x0010 | 0x0020 | 0x0008 | 0x0400  # VM_READ|VM_WRITE|VM_OPERATION|QUERY_INFORMATION
    handle = kernel32.OpenProcess(access, False, pid)
    if not handle:
        if ctypes.get_last_error() == 5:
            raise PermissionError(f"Access denied to process {pid}")
        raise OSError(f"Cannot open process {pid} (error {ctypes.get_last_error()})")

    def read(address: int, size: int) -> bytes:
        buffer = ctypes.create_string_buffer(size)
        done = ctypes.c_size_t()
        if not kernel32.ReadProcessMemory(handle, address, buffer, size, ctypes.byref(done)) or done.value != size:
            raise OSError(f"Cannot read process memory at {address:#x}")
        return buffer.raw

    def write(address: int, data: bytes) -> None:
        done = ctypes.c_size_t()
        if not kernel32.WriteProcessMemory(handle, address, data, len(data), ctypes.byref(done)) or done.value != len(data):
            raise OSError(f"Cannot write process memory at {address:#x}")

    def u64(address: int) -> int:
        return struct.unpack("<Q", read(address, 8))[0]

    try:
        # 1. Find the target's python3XX.dll and its PyRuntime section.
        modules = (ctypes.c_void_p * 1024)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModulesEx(handle, modules, ctypes.sizeof(modules), ctypes.byref(needed), 0x03):
            raise OSError("Cannot list the program's modules")
        base = None
        name = ctypes.create_unicode_buffer(260)
        for module in modules[: needed.value // ctypes.sizeof(ctypes.c_void_p)]:
            psapi.GetModuleBaseNameW(handle, module, name, 260)
            if re.fullmatch(r"python3\d+\.dll", name.value, re.IGNORECASE):
                base = module
                break
        if base is None:
            raise RuntimeError("The program does not have a Python DLL loaded")
        pe = base + struct.unpack("<I", read(base + 0x3C, 4))[0]
        sections, optional_size = struct.unpack("<H12xH", read(pe + 6, 16))
        runtime = None
        for index in range(sections):
            header = read(pe + 24 + optional_size + 40 * index, 40)
            if header[:8].startswith(b"PyRuntim"):  # PE names stop at 8 bytes.
                runtime = base + struct.unpack("<I", header[12:16])[0]
        if runtime is None:
            raise RuntimeError("No PyRuntime section in the program's Python DLL")

        # 2. Read its _Py_DebugOffsets (CPython 3.14 layout, uint64 fields after the cookie).
        raw = read(runtime, 8 + 8 * 94)
        if raw[:8] != b"xdebugpy":
            raise RuntimeError("Python debug information not found in the program")
        field = struct.unpack("<94Q", raw[8:])
        version, free_threaded = field[0], field[1]
        if version >> 16 != 0x030E or free_threaded:
            raise RuntimeError(f"The program runs Python {version >> 24}.{(version >> 16) & 0xFF}; this tool needs 3.14")
        interpreters_head, threads_head, threads_main = field[4], field[8], field[9]
        ts_next, ts_native_id = field[23], field[27]
        eval_breaker, remote_support, remote_enabled = field[88], field[89], field[90]
        pending_offset, path_offset, path_size = field[91], field[92], field[93]
        if path_size != 512:
            raise RuntimeError("Unexpected Python debug layout; not touching the program")

        # 3. Pick the main thread: the program's oldest OS thread.
        interp = u64(runtime + interpreters_head)
        if not interp:
            raise RuntimeError("The program has no Python interpreter running")
        if not struct.unpack("<i", read(interp + remote_enabled, 4))[0]:
            raise RuntimeError("Remote debugging is turned off in the program")
        threads = []
        tstate = u64(interp + threads_head)
        while tstate and len(threads) < 1000:
            # native_thread_id is an unsigned long: 4 bytes on Windows.
            native = struct.unpack("<I", read(tstate + ts_native_id, 4))[0]
            threads.append((tstate, native))
            tstate = u64(tstate + ts_next)
        if not threads:
            raise RuntimeError("The program has no Python threads")
        main_id = oldest_thread_id(pid)
        target = u64(interp + threads_main) or next(
            (t for t, native in threads if native == main_id), None
        )
        if target is None:
            raise RuntimeError("Could not identify the program's main Python thread")

        # 4. Leave the request exactly as sys.remote_exec would.
        support = target + remote_support
        if struct.unpack("<i", read(support + pending_offset, 4))[0]:
            raise RuntimeError("The program already has a pending debugger request")
        encoded = script_path.encode("utf-8") + b"\0"
        if len(encoded) > path_size:
            raise RuntimeError("Output folder path is too long")
        write(support + path_offset, encoded)
        write(support + pending_offset, struct.pack("<i", 1))
        breaker = u64(target + eval_breaker)
        write(target + eval_breaker, struct.pack("<Q", breaker | (1 << 5)))  # _PY_EVAL_PLEASE_STOP_BIT
    finally:
        kernel32.CloseHandle(handle)


def oldest_thread_id(pid: int) -> int | None:
    """The OS id of the process's first-created (main) thread."""

    import ctypes
    from ctypes import wintypes

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel32.Thread32Next.argtypes = kernel32.Thread32First.argtypes
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetThreadTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    snapshot = kernel32.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    oldest = None
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = kernel32.OpenThread(0x0800, False, entry.th32ThreadID)  # QUERY_LIMITED_INFORMATION
                if thread:
                    times = [wintypes.FILETIME() for _ in range(4)]
                    if kernel32.GetThreadTimes(thread, *map(ctypes.byref, times)):
                        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                        if oldest is None or created < oldest[0]:
                            oldest = (created, entry.th32ThreadID)
                    kernel32.CloseHandle(thread)
            more = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return oldest[1] if oldest else None


def read_snapshot(path: Path) -> list[dict]:
    with open(path, "rb") as handle:
        meta = ast.literal_eval(handle.readline().decode("utf-8"))
        for channel in meta:
            parts = [handle.read(length) for length in channel["lengths"]]
            channel["raw"] = decode(parts[0:3])
            channel["run"] = decode(parts[3:6])
    return meta


def decode(parts):
    times, values = array("d"), array("d")
    times.frombytes(parts[0])
    values.frombytes(parts[1])
    return list(zip(times, values, parts[2]))


def write_csvs(channels: list[dict], out_dir: Path, suffix: str) -> int:
    header = "time_local,time_utc,device,channel,unit,value,quality,resolution\n"
    combined_path = out_dir / f"all channels{suffix}.csv"
    written = 0
    with open(combined_path, "w", encoding="utf-8", newline="") as combined:
        combined.write(header)
        for channel in sorted(channels, key=lambda c: c["identity"] or ()):
            if channel["identity"] is None or not (channel["raw"] or channel["run"]):
                continue
            device, name, unit = channel["identity"]
            qualities = channel["qualities"]
            raw, run = channel["raw"], channel["run"]
            raw_start = raw[0][0] if raw else float("inf")
            # The thinned whole-run copy only covers time before full detail starts.
            series = [(*s, "run") for s in run if s[0] < raw_start]
            earlier = len(series)
            series += [(*s, "raw") for s in raw]
            lines = []
            for timestamp, value, quality, resolution in series:
                when = datetime.fromtimestamp(timestamp, UTC)
                lines.append(
                    f"{when.astimezone().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]},"
                    f"{when.isoformat()},{device},{name},{unit},{value!r},"
                    f"{qualities[quality]},{resolution}\n"
                )
            combined.writelines(lines)
            safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in f"{device} {name}")
            with open(out_dir / f"{safe}{suffix}.csv", "w", encoding="utf-8", newline="") as own:
                own.write(header)
                own.writelines(lines)
            written += 1
            span = f"{local(series[0][0])} to {local(series[-1][0])}"
            detail = f"full detail from {local(raw_start)}" if raw else "no full-detail part"
            print(f"  {device} / {name} [{unit}]: {span} ({detail}, {earlier} thinned points before)")
    return written


def local(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%d %b %H:%M")


def desktop() -> Path:
    """The real Desktop folder, including one redirected to OneDrive."""

    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buffer)
        if buffer.value:
            return Path(buffer.value)
    except Exception:
        pass
    return Path.home() / "Desktop"


if __name__ == "__main__":
    try:
        code = main()
    except Exception as error:
        print(f"\nSomething went wrong: {type(error).__name__}: {error}")
        code = 1
    try:
        input("\nPress Enter to close this window.")
    except (EOFError, OSError, RuntimeError):
        pass
    raise SystemExit(code)
