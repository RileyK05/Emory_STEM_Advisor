"""Let a server process hold as many open sockets as its hard limit allows.

Every client connection, pooled database connection and open file costs one
descriptor. Containers often start processes with a soft limit of 1024 under a
much higher hard limit, so an API process serving more than about a thousand
clients at once fails with "too many open files" well before it runs out of
CPU. Raising the soft limit to the hard one needs no privilege.
"""

from __future__ import annotations

_CEILING = 1_048_576


def raise_open_file_limit() -> int | None:
    """Raise this process's soft descriptor limit to its hard limit; return the result.

    Children started afterwards inherit it. Returns None where the platform has
    no such limit (Windows).
    """
    try:
        import resource
    except ImportError:
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = _CEILING if hard == resource.RLIM_INFINITY else hard
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError):
            return soft
        return target
    return soft
