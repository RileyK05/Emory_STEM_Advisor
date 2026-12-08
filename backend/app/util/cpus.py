"""How many CPUs this process may actually use.

In a container, `os.cpu_count()` reports the host's cores, not the container's
share: a 2-vCPU Container App on a 16-core node sees 16, and a thread pool sized
from that oversubscribes the CPU it really has. The cgroup CPU quota is the
container's share; the scheduler affinity mask is the process's.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

_CGROUP = Path("/sys/fs/cgroup")


def _cgroup_quota(root: Path) -> float | None:
    """CPUs granted by a cgroup v2 `cpu.max` or v1 CFS quota, or None if unlimited."""
    try:
        quota, period = (root / "cpu.max").read_text().split()[:2]
        if quota != "max" and int(period) > 0:
            return int(quota) / int(period)
        return None
    except (OSError, ValueError):
        pass
    try:
        quota = int((root / "cpu" / "cpu.cfs_quota_us").read_text())
        period = int((root / "cpu" / "cpu.cfs_period_us").read_text())
        return quota / period if quota > 0 and period > 0 else None
    except (OSError, ValueError):
        return None


def available_cpus(cgroup_root: Path = _CGROUP) -> int:
    """Whole CPUs this process can use: the least of affinity, cgroup quota and cores."""
    try:
        counted = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        counted = os.cpu_count() or 1
    quota = _cgroup_quota(cgroup_root)
    if quota is not None:
        counted = min(counted, max(1, math.ceil(quota)))
    return max(1, counted)


def share_of_cpus(parts: int, cgroup_root: Path = _CGROUP) -> int:
    """CPUs for one of `parts` equal consumers (processes or threads), at least one."""
    return max(1, available_cpus(cgroup_root) // max(1, parts))
