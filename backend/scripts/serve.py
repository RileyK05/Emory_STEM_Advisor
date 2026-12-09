"""Run the HTTP API.

Usage (from backend/):
    python -m scripts.serve [--host 127.0.0.1] [--port 8000] [--processes N]

Requires `DATABASE_URL` (or the embedded dev database). Providers are loaded
lazily on first request, so startup is fast.

`--processes` (or `API_PROCESSES`) runs that many API processes on one port, so
a replica with several CPUs uses all of them: the kernel spreads incoming
connections across the processes. Each process has its own pools and its own
embedding model, so memory and the connection budget grow with the count.
"""

import argparse
import os
import sys

import uvicorn

from app.config import configure_runtime_database, load_settings
from app.db.bootstrap import prepare_database
from app.db.budget import API_POOL_ROLES, check_connection_budget
from app.db.connection import open_connection, resolved_database_url
from app.util.cpus import share_of_cpus
from app.util.fds import raise_open_file_limit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument("--processes", type=int,
                        default=int(os.environ.get("API_PROCESSES", "1") or 1),
                        help="API processes sharing the port (1-64; default API_PROCESSES or 1)")
    args = parser.parse_args()
    if not 1 <= args.processes <= 64:
        parser.error("--processes must be between 1 and 64")
    if args.reload and args.processes > 1:
        parser.error("--reload runs one process; drop --processes")
    if args.processes > 1 and sys.platform == "win32":
        # uvicorn's processes cannot share one listening socket on Windows; they hang.
        parser.error("--processes above 1 needs Linux or macOS (production runs Linux)")
    settings = load_settings()
    raise_open_file_limit()  # the API processes inherit it
    if args.processes > 1 and settings.embedding_threads == 0:
        # Every process loads its own embedding model; split the CPUs between them.
        os.environ["EMBEDDING_THREADS"] = str(share_of_cpus(args.processes))
    with open_connection(settings) as conn:
        check_connection_budget(conn, settings, roles=API_POOL_ROLES, processes=args.processes)
        prepare_database(conn, settings.default_collection)
        configure_runtime_database(resolved_database_url(settings, conn))
        uvicorn.run(
            "app.api:app", factory=True, host=args.host, port=args.port, reload=args.reload,
            workers=args.processes if args.processes > 1 else None,
        )


if __name__ == "__main__":
    main()
