"""Multi-process load stack: the real API and worker processes, fake models, real HTTP.

`scripts.load_test` runs everything in one process, which no deployment does.
This boots the deployed shape on one machine and measures it:

    python -m scripts.load_stack up --api-processes 4 --worker-processes 8 \\
        --worker-concurrency 32 --requests 300 --concurrency 300 --drivers 4

- Postgres: a disposable embedded server (`--max-connections`), or `--database-url`.
- PgBouncer in transaction mode when `pgbouncer` is on PATH (`--pooler auto`), as
  production runs; workers keep a direct connection for LISTEN, as in production.
- `--api-processes` API processes share one port (`scripts.serve --processes`).
- `--worker-processes` worker processes, each `--worker-concurrency` job threads,
  claim from the one queue (`SKIP LOCKED`), as replicas do.
- `--drivers` load-generator processes split the simulated students, so the
  generator never becomes the bottleneck it is measuring.

The models are the latency fakes from `scripts.load_test`: no weights, no live
provider, no spend. Each simulated student has a workspace of its own. Never add
this to the test suite; it prints its measurements and exits.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx

from app.config import load_settings
from scripts import load_test

_CONFIG_ENV = "LOAD_STACK_CONFIG"


# ---- shared by every process: settings, fakes and a cross-process sign-in ----

class SharedFakeAuth:
    """Fake sign-in whose token names its workspace, so every process accepts it.

    `FakeAuthProvider` keeps sessions in one process's memory; a token minted by a
    load driver must resolve in any API process. Loopback load runs only.
    """

    mode = "oidc"
    _prefix = "load."

    def __init__(self, redirect_uri: str) -> None:
        self.redirect_uri = redirect_uri
        self.session_ttl_seconds = 3600

    def issue(self, workspace_key: str, **_kwargs) -> str:
        return self._prefix + workspace_key

    def resolve(self, token, *, client_host=None):
        from app.auth.models import Principal

        if not token or not token.startswith(self._prefix) or len(token) > 200:
            return None
        workspace = token[len(self._prefix):]
        return Principal(workspace_key=workspace, issuer="https://load.example.test",
                         subject=workspace, display_name=workspace, email=None, mode="oidc",
                         role="student", user_id=uuid5(NAMESPACE_URL, f"load:{workspace}"),
                         status="active")

    def logout(self, token) -> None:
        return None

    async def begin_login(self):
        from app.auth.service import AuthRejected

        raise AuthRejected("the load stack has no interactive login")

    def state_matches(self, cookie_state, query_state) -> bool:
        return False


def _config() -> dict:
    return json.loads(os.environ[_CONFIG_ENV])


def _settings(cfg: dict):
    return replace(
        load_settings(), auth_mode="development", db_pool_max_size=cfg["pool_size"],
        http_threadpool_tokens=cfg["threadpool_tokens"],
        llm_max_concurrency=cfg["max_concurrency"], artifact_operation_max_calls=4,
        artifact_operation_token_budget=max(16_000, cfg["token_p95"] * 4),
        # The stack measures capacity, not a quota policy.
        quota_queries_per_minute=0, quota_queries_per_day=0, quota_tokens_per_day=0,
        quota_spend_usd_per_day=0.0, quota_max_active_jobs=0,
    )


def _fakes(cfg: dict, settings):
    config = load_test._lenient_config(settings)
    embedder = load_test.LatencyEmbedder(delay_seconds=cfg["embed_latency_ms"] / 1000)
    provider = load_test.GatedProvider(load_test.LatencyProvider(
        delay_seconds=cfg["provider_latency_ms"] / 1000,
        p50_seconds=cfg["provider_p50_ms"] / 1000, p95_seconds=cfg["provider_p95_ms"] / 1000,
        token_p50=cfg["token_p50"], token_p95=cfg["token_p95"],
        rate_limit_fraction=cfg["rate_limit_fraction"],
        rate_limit_retry_after=cfg["rate_limit_retry_after"],
        seed=20261108 + os.getpid(),
    ), cfg["max_concurrency"])
    # One fake provider stands in for every student's evaluated connection; the
    # stack measures application capacity, not profile routing.
    from app.api import query_service

    query_service._select_connection = lambda *args, **kwargs: None
    return config, embedder, provider


def fake_app():
    """uvicorn factory for each API process: the real app with the fake models."""
    from app.api import create_app

    cfg = _config()
    settings = _settings(cfg)
    config, embedder, provider = _fakes(cfg, settings)
    return create_app(settings=settings, config=config, embedder=embedder, provider=provider,
                      auth_provider=SharedFakeAuth(cfg["redirect_uri"]))


# ---- process roles ----

def _serve_api(args) -> None:
    import uvicorn

    uvicorn.run("scripts.load_stack:fake_app", factory=True, host="127.0.0.1", port=args.port,
                workers=args.processes if args.processes > 1 else None, log_level="warning")


def _run_worker(args) -> None:
    """One worker process: the production WorkerRunner and queue, fake models."""
    from app.conversations.worker import ConversationTurnExecutor
    from app.db.connection import connect, connector, direct_database_url
    from app.jobs.store import JobStore
    from app.jobs.worker import WorkerRunner, install_stop_signals, listen_for_jobs
    from app.runtime import build_connections

    cfg = _config()
    settings = _settings(cfg)
    config, embedder, provider = _fakes(cfg, settings)
    profiles, runtime = build_connections(settings)
    executor = ConversationTurnExecutor(
        settings=settings, config=config, embedder=embedder, provider=provider,
        connection_profiles=profiles, connection_runtime=runtime,
        connect=connector(settings, pool_name="conversation_execution"))
    store = JobStore(connector(settings))
    runner = WorkerRunner(store, args.worker_id, executor, lease_seconds=60, idle_seconds=0.2,
                          max_idle_seconds=2.0, concurrency=args.concurrency,
                          maintenance=lambda: store.recover_expired(limit=100),
                          maintenance_interval_seconds=5.0,
                          on_error=lambda wid, exc: print(f"worker {wid}: {exc!r}",
                                                          file=sys.stderr))
    restore = install_stop_signals(runner.request_stop)
    listen_dsn = direct_database_url(settings)
    threading.Thread(target=listen_for_jobs, args=(lambda: connect(listen_dsn), runner),
                     daemon=True).start()
    try:
        runner.run()
    finally:
        restore()


# ---- the orchestrator ----

def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_pgbouncer(root: Path, direct_dsn: str, pool_size: int, max_clients: int):
    """PgBouncer in transaction mode in front of the server, or None when absent."""
    from psycopg.conninfo import conninfo_to_dict

    # Distributions install it as a system daemon, outside a normal user's PATH.
    binary = shutil.which("pgbouncer", path=os.pathsep.join(
        [os.environ.get("PATH", ""), "/usr/sbin", "/usr/local/sbin"]))
    if binary is None:
        return None, None
    parts = conninfo_to_dict(direct_dsn)
    port = _free_port()
    user = parts.get("user", "postgres")
    database = parts.get("dbname", "postgres")
    ini = root / "pgbouncer.ini"
    auth = root / "userlist.txt"
    auth.write_text(f'"{user}" "{parts.get("password", "")}"\n', encoding="utf-8")
    ini.write_text("\n".join([
        "[databases]",
        f"{database} = host={parts.get('host', '127.0.0.1')} port={parts.get('port', 5432)} "
        f"dbname={database} user={user}"
        + (f" password={parts['password']}" if parts.get("password") else ""),
        "[pgbouncer]",
        "listen_addr = 127.0.0.1", f"listen_port = {port}",
        "auth_type = any", f"auth_file = {auth}",
        "pool_mode = transaction", f"default_pool_size = {pool_size}",
        f"max_client_conn = {max_clients}", "ignore_startup_parameters = extra_float_digits,options",
        f"logfile = {root / 'pgbouncer.log'}", f"pidfile = {root / 'pgbouncer.pid'}",
    ]) + "\n", encoding="utf-8")
    process = subprocess.Popen([binary, str(ini)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.STDOUT)
    time.sleep(1.0)
    if process.poll() is not None:
        raise SystemExit(f"pgbouncer failed to start; see {root / 'pgbouncer.log'}")
    pooled = f"postgresql://{user}@127.0.0.1:{port}/{database}"
    return process, pooled


def _wait_ready(base_url: str, auth: SharedFakeAuth, processes: list, timeout: float) -> None:
    from app.auth.service import COOKIE_NAME

    deadline = time.monotonic() + timeout
    headers = {"Cookie": f"{COOKIE_NAME}={auth.issue('load-warmup')}"}
    while time.monotonic() < deadline:
        if any(p.poll() is not None for p in processes):
            raise SystemExit("a stack process exited during startup")
        try:
            if httpx.get(f"{base_url}/api/collections", headers=headers, timeout=5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise SystemExit("the API did not become ready")


def _drive(job: dict) -> dict:
    """One load-generator process: its slice of the students, over real HTTP."""
    auth = SharedFakeAuth(job["redirect_uri"])
    if job["scenario"] == "conversation":
        statuses, latencies, first, elapsed, extra = asyncio.run(load_test._run_conversations(
            job["base_url"], job["collection"], job["requests"], job["concurrency"],
            job["timeout"], job["poll_seconds"], auth, start_index=job["start"]))
    else:
        statuses, latencies, elapsed, extra = asyncio.run(load_test._run_queries(
            job["base_url"], job["collection"], job["requests"], job["concurrency"],
            job["timeout"]))
        first = []
    return {"statuses": dict(statuses), "latencies": latencies, "first": first,
            "elapsed": elapsed, "extra": extra}


def _split(total: int, parts: int) -> list[int]:
    return [total // parts + (1 if index < total % parts else 0) for index in range(parts)]


def _sample_connections(dsn: str, stop: threading.Event, peak: Counter,
                        idle_queries: Counter) -> None:
    from app.db.connection import connect

    while not stop.wait(1.0):
        try:
            conn = connect(dsn)
            try:
                row = conn.execute(
                    "SELECT count(*) AS n, count(*) FILTER (WHERE state = 'idle in transaction')"
                    " AS idle_tx, count(*) FILTER (WHERE state = 'active') AS active"
                    " FROM pg_stat_activity WHERE backend_type = 'client backend'").fetchone()
                held = conn.execute(
                    r"SELECT left(regexp_replace(query, '\s+', ' ', 'g'), 90) AS query"
                    " FROM pg_stat_activity WHERE state = 'idle in transaction'"
                    " AND state_change < now() - interval '1 second'").fetchall()
            finally:
                conn.close()
            peak["server_connections"] = max(peak["server_connections"], int(row["n"]))
            # A transaction left open while a turn waits on a model pins a pooled
            # server connection; this shows how many were pinned at once.
            peak["idle_in_transaction"] = max(peak["idle_in_transaction"], int(row["idle_tx"]))
            for item in held:
                idle_queries[item["query"]] += 1
            peak["active"] = max(peak["active"], int(row["active"]))
        except Exception as exc:  # noqa: BLE001 - sampling is diagnostics only
            print(f"  (connection sample failed: {type(exc).__name__})", file=sys.stderr)


def _up(args) -> None:
    dsn, root, server = load_test._dsn_and_root(args)
    processes: list[subprocess.Popen] = []
    pooler = None
    try:
        cfg = {key: getattr(args, key) for key in (
            "pool_size", "max_concurrency", "embed_latency_ms", "provider_latency_ms",
            "provider_p50_ms", "provider_p95_ms", "token_p50", "token_p95",
            "rate_limit_fraction", "rate_limit_retry_after")}
        cfg["threadpool_tokens"] = max(64, args.threadpool_tokens)
        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        cfg["redirect_uri"] = f"{base_url}/api/auth/callback"
        settings = _settings(cfg)
        config = load_test._lenient_config(settings)
        embedder = load_test.LatencyEmbedder(delay_seconds=0)
        collection = args.collection or f"loadstack-{uuid4().hex[:8]}"
        from app.db.bootstrap import prepare_database
        from app.db.connection import connect

        bootstrap = connect(dsn)
        try:
            prepare_database(bootstrap, collection)
        finally:
            bootstrap.close()
        _, chunks = load_test._seed(
            dsn, collection, disposable=not args.database_url, documents=args.documents,
            chunks_per_document=args.chunks_per_document, embedder=embedder, config=config,
            model=settings.embedding_model_id, root=root)

        env = dict(os.environ, **{_CONFIG_ENV: json.dumps(cfg), "DATABASE_URL": dsn,
                                  "DATA_DIR": str(root), "PYTHONUNBUFFERED": "1"})
        if args.pooler != "off":
            clients = (args.api_processes * 2 + args.worker_processes * 3) * args.pool_size + 50
            pooler, pooled = _start_pgbouncer(root, dsn, args.pooler_pool_size, clients)
            if pooler is None and args.pooler == "on":
                raise SystemExit("--pooler on needs pgbouncer on PATH")
            if pooled:
                env.update(DATABASE_URL=pooled, DATABASE_DIRECT_URL=dsn)
        mode = "pgbouncer" if pooler else "direct"
        print(f"stack: api={args.api_processes} workers={args.worker_processes}x"
              f"{args.worker_concurrency} drivers={args.drivers} db={mode} "
              f"collection={collection} chunks={chunks}", flush=True)

        here = Path(__file__).resolve().parents[1]
        processes.append(subprocess.Popen(
            [sys.executable, "-m", "scripts.load_stack", "api", "--port", str(port),
             "--processes", str(args.api_processes)], cwd=here, env=env))
        for index in range(args.worker_processes):
            processes.append(subprocess.Popen(
                [sys.executable, "-m", "scripts.load_stack", "worker", "--worker-id",
                 f"stack-{index}", "--concurrency", str(args.worker_concurrency)],
                cwd=here, env=env))
        _wait_ready(base_url, SharedFakeAuth(cfg["redirect_uri"]), processes,
                    timeout=args.startup_seconds)

        stop = threading.Event()
        peak: Counter = Counter()
        idle_queries: Counter = Counter()
        sampler = threading.Thread(target=_sample_connections,
                                   args=(dsn, stop, peak, idle_queries),
                                   daemon=True)
        sampler.start()
        started = time.perf_counter()
        jobs, start = [], 0
        for requests, concurrency in zip(_split(args.requests, args.drivers),
                                         _split(args.concurrency, args.drivers), strict=True):
            if requests:
                jobs.append({"scenario": args.scenario, "base_url": base_url,
                             "redirect_uri": cfg["redirect_uri"], "collection": collection,
                             "requests": requests, "concurrency": max(1, concurrency),
                             "timeout": args.timeout_seconds,
                             "poll_seconds": args.poll_ms / 1000, "start": start})
                start += requests
        with multiprocessing.get_context("spawn").Pool(len(jobs)) as pool:
            results = pool.map(_drive, jobs)
        elapsed = time.perf_counter() - started
        stop.set()

        statuses: Counter = Counter()
        latencies, first, errors = [], [], []
        for result in results:
            statuses.update(result["statuses"])
            if " errors=" in result["extra"]:
                errors.append(result["extra"].split(" errors=", 1)[1])
            latencies += result["latencies"]
            first += result["first"]
        load_test._summary(
            f"{args.scenario} (multi-process, real HTTP)", statuses, latencies, elapsed,
            extra=f"concurrency={args.concurrency} across {len(jobs)} drivers")
        for line in errors:
            print(f"  driver errors: {line[:400]}")
        if first:
            print(f"  first progress ms: p50={load_test._percentile(first, 0.50) * 1000:.0f} "
                  f"p95={load_test._percentile(first, 0.95) * 1000:.0f} "
                  f"p99={load_test._percentile(first, 0.99) * 1000:.0f}")
        print(f"  throughput: {len(latencies) / elapsed:.2f} turns/s over {elapsed:.1f}s")
        conn = connect(dsn)
        try:
            jobs_row = conn.execute(
                "SELECT count(*) FILTER (WHERE status = 'failed') AS failed, "
                "count(*) FILTER (WHERE status IN ('queued', 'running')) AS open "
                "FROM jobs").fetchone()
            calls = conn.execute("SELECT count(*) AS n FROM model_calls").fetchone()["n"]
            max_conn = conn.execute("SHOW max_connections").fetchone()["max_connections"]
        finally:
            conn.close()
        print(f"  jobs: failed={jobs_row['failed']} still open={jobs_row['open']}")
        print(f"  model calls recorded: {calls}")
        print(f"  peak server connections: {peak['server_connections']} "
              f"(max_connections={max_conn}, {mode}); peak active {peak['active']}, "
              f"peak idle in transaction {peak['idle_in_transaction']}")
        for query, seen in idle_queries.most_common(5):
            print(f"  idle in transaction after: {query!r} (sampled {seen}x)")
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
        if pooler is not None:
            pooler.terminate()
        if server is not None:
            server.cleanup()
        if not args.keep_data:
            shutil.rmtree(root, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    roles = parser.add_subparsers(dest="role", required=True)
    api = roles.add_parser("api", help="(internal) the API processes")
    api.add_argument("--port", type=int, required=True)
    api.add_argument("--processes", type=int, default=1)
    worker = roles.add_parser("worker", help="(internal) one worker process")
    worker.add_argument("--worker-id", required=True)
    worker.add_argument("--concurrency", type=int, default=8)
    up = roles.add_parser("up", help="boot the stack, drive it, print the measurements")
    up.add_argument("--scenario", choices=("conversation", "query"), default="conversation")
    up.add_argument("--requests", type=int, default=100)
    up.add_argument("--concurrency", type=int, default=50)
    up.add_argument("--drivers", type=int, default=2)
    up.add_argument("--api-processes", type=int, default=2)
    up.add_argument("--worker-processes", type=int, default=2)
    up.add_argument("--worker-concurrency", type=int, default=16)
    up.add_argument("--threadpool-tokens", type=int, default=80)
    up.add_argument("--pool-size", type=int, default=20)
    up.add_argument("--pooler", choices=("auto", "on", "off"), default="auto")
    up.add_argument("--pooler-pool-size", type=int, default=60)
    up.add_argument("--max-connections", type=int, default=400)
    up.add_argument("--database-url", default=None)
    up.add_argument("--data-dir", default=None)
    up.add_argument("--collection", default=None)
    up.add_argument("--documents", type=int, default=40)
    up.add_argument("--chunks-per-document", type=int, default=25)
    up.add_argument("--provider-latency-ms", type=int, default=3000)
    up.add_argument("--provider-p50-ms", type=int, default=0)
    up.add_argument("--provider-p95-ms", type=int, default=0)
    up.add_argument("--token-p50", type=int, default=2048)
    up.add_argument("--token-p95", type=int, default=2048)
    up.add_argument("--rate-limit-fraction", type=float, default=0.0)
    up.add_argument("--rate-limit-retry-after", type=float, default=1.0)
    up.add_argument("--max-concurrency", type=int, default=40,
                    help="per-process provider call cap, as LLM_MAX_CONCURRENCY")
    up.add_argument("--embed-latency-ms", type=int, default=30)
    up.add_argument("--poll-ms", type=int, default=500)
    up.add_argument("--timeout-seconds", type=float, default=180.0)
    up.add_argument("--startup-seconds", type=float, default=120.0)
    up.add_argument("--keep-data", action="store_true")
    args = parser.parse_args()
    from app.util.fds import raise_open_file_limit

    raise_open_file_limit()  # thousands of client sockets; children inherit it
    if args.role == "api":
        _serve_api(args)
    elif args.role == "worker":
        _run_worker(args)
    else:
        if min(args.requests, args.concurrency, args.drivers, args.api_processes,
               args.worker_processes, args.worker_concurrency) < 1:
            parser.error("counts must be positive")
        if args.api_processes > 1 and sys.platform == "win32":
            parser.error("--api-processes above 1 needs Linux or macOS; use WSL or a Linux host")
        _up(args)


if __name__ == "__main__":
    main()
