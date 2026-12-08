"""CPU counts come from the container's quota, not the host's cores."""

import pytest

from app.util import cpus


@pytest.mark.parametrize(("files", "host", "expected"), [
    ({"cpu.max": "200000 100000"}, 16, 2),       # cgroup v2: a 2-vCPU container
    ({"cpu.max": "150000 100000"}, 16, 2),       # 1.5 CPUs rounds up to 2
    ({"cpu.max": "50000 100000"}, 16, 1),        # a fraction is still one CPU
    ({"cpu.max": "max 100000"}, 16, 16),         # no quota: the host's cores
    ({"cpu.max": "800000 100000"}, 4, 4),        # a quota above the cores is capped
    ({"cpu/cpu.cfs_quota_us": "300000", "cpu/cpu.cfs_period_us": "100000"}, 16, 3),  # v1
    ({"cpu/cpu.cfs_quota_us": "-1", "cpu/cpu.cfs_period_us": "100000"}, 8, 8),       # v1 unlimited
    ({}, 6, 6),                                  # not in a cgroup at all
])
def test_available_cpus_honours_the_container_quota(tmp_path, monkeypatch, files, host,
                                                     expected):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(cpus.os, "sched_getaffinity", lambda _pid: set(range(host)),
                        raising=False)
    assert cpus.available_cpus(tmp_path) == expected


@pytest.mark.parametrize(("quota", "parts", "expected"), [
    ("400000 100000", 2, 2),
    ("400000 100000", 24, 1),   # never zero threads
    ("max 100000", 3, 5),       # 16 host cores across 3 processes
])
def test_share_of_cpus_splits_without_reaching_zero(tmp_path, monkeypatch, quota, parts,
                                                    expected):
    (tmp_path / "cpu.max").write_text(quota)
    monkeypatch.setattr(cpus.os, "sched_getaffinity", lambda _pid: set(range(16)),
                        raising=False)
    assert cpus.share_of_cpus(parts, tmp_path) == expected
