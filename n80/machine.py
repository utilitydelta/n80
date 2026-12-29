"""Every difference between macOS, Linux, and Windows. Nothing else may ask which machine it is on."""

import ctypes
import errno
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"

if WINDOWS:
    import msvcrt
else:
    import fcntl

GPU = "mps" if MAC else "cuda"
# Matched float32 on the CPU to five decimals on an M1 Pro, bfloat16 to three (eval/vector_check.py). NVIDIA cards before Ampere have no bfloat16.
DTYPE = "float16"
# Entries per GPU batch. A search waits for at most one. On an M1 Pro 4 was also the fastest of 4, 8, 16 and 32.
# More may well be faster on CUDA. Measure the memory of the densest batch against GPU_LIMIT before raising it.
BATCH = 4
IDLE_SECONDS = 5 * 60 if MAC else 15 * 60
# The Mac peaked at 3.3 GB over 2,400 mixed chunks (eval/memory_growth.py), and at 4.3 GB on the densest text that fits a batch.
FOOTPRINT_LIMIT = 4_500_000_000 if MAC else 6_000_000_000
GPU_LIMIT = 4_000_000_000
# Set for an n80d that systemd limits.
LIMITED = "N80_LIMITED"

# proc_pid_rusage(RUSAGE_INFO_V4): a 16-byte uuid, then 35 uint64 fields.
_RUSAGE_V4 = 4
_FOOTPRINT = 7
_LIFETIME_MAX_FOOTPRINT = 28


class _Rusage(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("fields", ctypes.c_uint64 * 35)]


class _ProcessMemoryCountersEx(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def footprint(pid: int) -> tuple[int, int]:
    """(current, peak) bytes the OS charges to a process.

    On the Mac this is the physical footprint, which counts Metal buffers. RSS leaves them out, so a
    limit on RSS would never see the model."""
    if MAC:
        usage = _Rusage()
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        if lib.proc_pid_rusage(pid, _RUSAGE_V4, ctypes.byref(usage)) != 0:
            raise OSError(ctypes.get_errno(), f"proc_pid_rusage({pid}) failed")
        return usage.fields[_FOOTPRINT], usage.fields[_LIFETIME_MAX_FOOTPRINT]
    if WINDOWS:
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.GetCurrentProcess() if pid == os.getpid() else kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
        if not handle:
            raise OSError(ctypes.get_last_error(), f"OpenProcess({pid}) failed")
        try:
            counters = _ProcessMemoryCountersEx()
            counters.cb = ctypes.sizeof(counters)
            if not kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                raise OSError(ctypes.get_last_error(), f"K32GetProcessMemoryInfo({pid}) failed")
            return int(counters.PrivateUsage), int(counters.PeakWorkingSetSize)
        finally:
            if pid != os.getpid():
                kernel32.CloseHandle(handle)
    with open(f"/proc/{pid}/status") as f:
        kib = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in f) if k in ("VmRSS", "VmHWM")}
    return kib["VmRSS"] * 1024, kib["VmHWM"] * 1024


def lock_file(file_obj, blocking: bool = True):
    """Acquire an exclusive lock on `file_obj`. Raises `BlockingIOError` when `blocking=False` and held."""
    if not WINDOWS:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(file_obj, flags)
        return
    pos = file_obj.tell()
    try:
        file_obj.seek(0)
        while True:
            try:
                msvcrt.locking(file_obj.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as e:
                if e.errno in (errno.EACCES, errno.EDEADLK):
                    if not blocking:
                        raise BlockingIOError(e.errno, str(e)) from e
                    time.sleep(0.05)
                    continue
                raise
    finally:
        file_obj.seek(pos)


def listen_tcp_endpoint(state: Path) -> tuple[socket.socket, str]:
    """Bind a loopback TCP socket and publish its port + random auth token in `state/n80d.endpoint`."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)
    port = listener.getsockname()[1]
    token = secrets.token_hex(32)
    endpoint = state / "n80d.endpoint"
    tmp = state / f"n80d.endpoint.{os.getpid()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"port": port, "token": token}))
        if not WINDOWS:
            tmp.chmod(0o600)
        tmp.replace(endpoint)
    except Exception:
        tmp.unlink(missing_ok=True)
        listener.close()
        raise
    return listener, token


def connect_tcp_endpoint(state: Path, timeout: float) -> tuple[socket.socket, str]:
    """Connect to the loopback TCP endpoint recorded in `state/n80d.endpoint`."""
    endpoint = state / "n80d.endpoint"
    try:
        data = json.loads(endpoint.read_text(encoding="utf-8"))
        port = data["port"]
        token = data["token"]
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError("invalid port")
        if not isinstance(token, str) or not token:
            raise ValueError("invalid token")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        raise FileNotFoundError(f"invalid endpoint file {endpoint}: {e}") from e
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(("127.0.0.1", port))
    except OSError:
        s.close()
        raise
    return s, token


def cleanup_tcp_endpoint(state: Path):
    (state / "n80d.endpoint").unlink(missing_ok=True)


def listen_endpoint(state: Path) -> tuple[socket.socket, str | None]:
    """Listen on AF_UNIX on POSIX or authenticated loopback TCP on Windows."""
    if WINDOWS:
        return listen_tcp_endpoint(state)
    path = state / "n80d.sock"
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(64)
    return listener, None


def connect_endpoint(state: Path, timeout: float) -> tuple[socket.socket, str | None]:
    """Connect to n80d on AF_UNIX (POSIX) or authenticated loopback TCP (Windows)."""
    if WINDOWS:
        return connect_tcp_endpoint(state, timeout)
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(str(state / "n80d.sock"))
    except OSError:
        s.close()
        raise
    return s, None


def cleanup_endpoint(state: Path):
    if WINDOWS:
        cleanup_tcp_endpoint(state)
    else:
        (state / "n80d.sock").unlink(missing_ok=True)


def _sandboxed() -> bool:
    return MAC and ctypes.CDLL("/usr/lib/libSystem.dylib").sandbox_check(os.getpid(), None, 0) != 0


# What n80d and the model download need from the caller's environment. No tokens: a command line is public.
_HANDED_OVER = {"PATH", "CUDA_VISIBLE_DEVICES", "HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE", "HF_ENDPOINT", "XDG_CACHE_HOME",
                "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}


def handed_over() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith("N80_") or k in _HANDED_OVER}


def launchd_socket(name: str) -> socket.socket | None:
    """The listening socket launchd holds for this process, or None if launchd did not start it."""
    if not MAC:
        return None
    lib, fds, count = ctypes.CDLL("/usr/lib/libSystem.dylib"), ctypes.POINTER(ctypes.c_int)(), ctypes.c_size_t()
    if lib.launch_activate_socket(name.encode(), ctypes.byref(fds), ctypes.byref(count)) or not count.value:
        return None
    return socket.socket(fileno=fds[0])


def apart(command: list[str]) -> list[str]:
    """The command, outside n80d's memory limit and within one of its own.

    c80 leaves a daemon running, with a language server for each project it finds. One repo needed 18 of them and 14 GB."""
    if WINDOWS or LIMITED not in os.environ:
        return command
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "MemoryMax=50%", "-p", "MemorySwapMax=0", "--", *command]


def launch(command: list[str], log: Path):
    """Start n80d so that it outlives the caller and owes it nothing."""
    log.touch(mode=0o600)
    if WINDOWS:
        # CREATE_NO_WINDOW is ignored when combined with DETACHED_PROCESS per Win32 docs.
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        with open(log, "ab") as out:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, close_fds=True,
                             creationflags=flags, cwd=Path(__file__).parent.parent)
        return
    if not MAC:
        # MemoryMax counts every process n80d starts, so what may grow is started through apart().
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--setenv={LIMITED}=1", "-p", f"MemoryMax={FOOTPRINT_LIMIT}", "-p", "MemorySwapMax=0",
                        "-p", "OOMScoreAdjust=500", "-p", f"StandardError=append:{log}",
                        "-p", f"WorkingDirectory={Path(__file__).parent.parent}",
                        *(f"--setenv={k}={v}" for k, v in handed_over().items()), *command], check=True)
        return
    # A child inherits its parent's sandbox for life. Started from a sandboxed agent, n80d would carry that
    # agent's limits into every other agent's search.
    if _sandboxed():
        raise PermissionError("n80d is not running and cannot be started from inside a sandbox. Run `n80 service install` in a normal terminal")
    with open(log, "ab") as out:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, cwd=Path(__file__).parent.parent)
