"""Every difference between the Mac and the Linux box. Nothing else may ask which machine it is on."""

import ctypes
import os
import socket
import subprocess
import sys
from pathlib import Path

MAC = sys.platform == "darwin"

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
    with open(f"/proc/{pid}/status") as f:
        kib = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in f) if k in ("VmRSS", "VmHWM")}
    return kib["VmRSS"] * 1024, kib["VmHWM"] * 1024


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
    if LIMITED not in os.environ:
        return command
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "MemoryMax=50%", "-p", "MemorySwapMax=0", "--", *command]


def launch(command: list[str], log: Path):
    """Start n80d so that it outlives the caller and owes it nothing."""
    log.touch(mode=0o600)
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
