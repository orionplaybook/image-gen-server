"""How much memory is free on this Mac, and how much one process uses. No dependencies."""

from __future__ import annotations

import ctypes
import subprocess


def available_gb() -> float:
    """Memory a new process can have without pushing others into swap: free, inactive, speculative
    and purgeable pages. Returns infinity if macOS does not say, so a parsing problem never blocks
    the service."""
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5).stdout
        page = int(out.split("page size of ")[1].split()[0])
        pages = {}
        for line in out.splitlines()[1:]:
            name, _, value = line.partition(":")
            value = value.strip().rstrip(".")
            if value.isdigit():
                pages[name.strip()] = int(value)
        return sum(pages[k] for k in ("Pages free", "Pages inactive", "Pages speculative",
                                      "Pages purgeable")) * page / 1e9
    except (OSError, ValueError, IndexError, KeyError, subprocess.SubprocessError):
        return float("inf")


class _RusageV4(ctypes.Structure):
    # All of rusage_info_v4: macOS fills 296 bytes, whatever the size of the buffer it is given.
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(f"f{i}", ctypes.c_uint64) for i in range(35)]


def footprint_gb(pid: int) -> tuple[float, float]:
    """(now, peak) physical footprint of a process of ours, what Activity Monitor calls Memory,
    GPU buffers included. (0, 0) if it cannot be read."""
    info = _RusageV4()
    try:
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(pid, 4, ctypes.byref(info)) != 0:
            return 0.0, 0.0
    except OSError:
        return 0.0, 0.0
    # rusage_info_v4: ri_phys_footprint is the 8th counter, ri_lifetime_max_phys_footprint the 29th.
    return info.f7 / 1e9, info.f28 / 1e9
