"""Named-query loader. Every SQL statement lives in a .sql file, not Python.

A block starts with a line ``-- name: <name>`` and runs to the next such line.
Placeholders use psycopg's ``%(name)s`` style. A literal percent sign in SQL
must be written ``%%``, including inside comments.
"""

import re
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path

_QUERIES_DIR = Path(__file__).parent / "queries"
_NAME_RE = re.compile(r"^\s*--\s*name:\s*(\S+)\s*$")


class QueryLoadError(RuntimeError):
    """A malformed query file or a duplicate block name."""


def _parse(text: str, source: str) -> dict[str, str]:
    blocks: dict[str, str] = {}
    name: str | None = None
    lines: list[str] = []

    def flush() -> None:
        if name is None:
            return
        if name in blocks:
            raise QueryLoadError(f"duplicate query name {name!r} in {source}")
        blocks[name] = "\n".join(lines).strip()

    for line in text.splitlines():
        match = _NAME_RE.match(line)
        if match:
            flush()
            name = match.group(1)
            lines = []
            continue
        if name is None:
            stripped = line.strip()
            if stripped and not stripped.startswith("--"):
                raise QueryLoadError(
                    f"SQL before the first '-- name:' block in {source}: {stripped!r}"
                )
            continue
        lines.append(line)
    flush()
    return blocks


def sql_files(directory: Path) -> list[Path]:
    """The ``*.sql`` files in ``directory``, sorted; an unreadable directory raises.

    ``Path.glob`` swallows ``OSError``: a process out of file descriptors sees
    an empty directory, and a cached empty query set then fails every lookup
    for the life of the process. ``iterdir`` raises instead.
    """
    return sorted(path for path in directory.iterdir() if path.suffix == ".sql")


def load_queries(directory: Path = _QUERIES_DIR) -> dict[str, str]:
    """Load every ``*.sql`` block in ``directory`` (sorted for determinism)."""
    blocks: dict[str, str] = {}
    if not directory.is_dir():
        return blocks
    for path in sql_files(directory):
        for name, sql in _parse(path.read_text(encoding="utf-8"), path.name).items():
            if name in blocks:
                raise QueryLoadError(f"duplicate query name {name!r} in {path.name}")
            blocks[name] = sql
    return blocks


@lru_cache(maxsize=1)
def _load() -> dict[str, str]:
    # An exception is not cached, so a failed load is retried on the next lookup.
    blocks = load_queries()
    if not blocks:
        raise QueryLoadError(f"no named queries found in {_QUERIES_DIR}")
    return blocks


def preload() -> None:
    """Load the queries now, so a broken install fails at startup, not mid-request."""
    _load()


def get(name: str) -> str:
    try:
        return _load()[name]
    except KeyError:
        raise KeyError(f"unknown query name: {name!r}") from None


def execute_many(conn, name: str, rows: Iterable[Mapping]) -> None:
    """Run one named statement for every row as a single pipelined batch.

    Writers that produce many rows (an Atlas import writes tens of thousands)
    use this instead of one round trip per row. Nothing is sent for no rows.
    """
    batch = list(rows)
    if batch:
        with conn.cursor() as cursor:
            cursor.executemany(get(name), batch)
