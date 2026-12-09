"""Run the persistent run queue.

Artifact jobs and saved conversation turns share one queue and one model runtime.
`--concurrency` runs several claim/execute threads in one process; each thread
owns its connections and leases, while the model and embedder seams are shared.

`--processes` (or `WORKER_PROCESSES`) runs that many worker processes under one
supervisor, so a replica with several CPUs uses all of them. Jobs are claimed
with `FOR UPDATE SKIP LOCKED`, so processes and replicas never take the same
job. The supervisor serves the health port, forwards stop signals so each child
drains, and exits when a child dies so the platform restarts the replica.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import replace
from threading import Event, Thread

from app.auth.factory import build_auth_service
from app.auth.housekeeping import PURGE_INTERVAL_SECONDS, purge_expired_auth
from app.auth.service import AuthConfigurationError
from app.config import configure_runtime_database, load_settings
from app.conversations.recovery import reconcile_pending_requests
from app.db.bootstrap import prepare_database
from app.db.budget import WORKER_POOL_ROLES, check_connection_budget
from app.db.connection import (
    connect,
    connector,
    direct_database_url,
    open_connection,
    resolved_database_url,
)
from app.generation.artifacts import build_worker_handlers
from app.jobs.dispatch import KindDispatchingExecutor
from app.jobs.runtime import RunExecutor
from app.jobs.store import JobStore
from app.jobs.worker import (
    WorkerHealthServer,
    WorkerRunner,
    install_stop_signals,
    listen_for_jobs,
    run_once,
)
from app.ops.readiness import ReadinessProbe
from app.util.cpus import share_of_cpus
from app.util.fds import raise_open_file_limit


def _drain_source_invalidations(connect, worker_id: str) -> None:
    """Consume leased source-invalidation rows without stopping the job loop."""
    conn = None
    try:
        conn = connect()
        from app.admin.invalidation import consume_source_invalidations

        consume_source_invalidations(conn, worker_id)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - invalidation must not stop job claims
        print(f"invalidation consumer failed: {type(exc).__name__}", file=sys.stderr)
    finally:
        if conn is not None:
            conn.close()


def _prune_quotas_if_due(connect_fn, next_prune: float) -> float:
    if time.monotonic() < next_prune:
        return next_prune
    try:
        from app.privacy.service import PrivacyService
        from app.quotas.service import QuotaService

        with connect_fn() as conn:
            QuotaService.prune_expired(conn)
            PrivacyService.prune_expired_exports(conn)
    except Exception as exc:  # noqa: BLE001 - maintenance must not stop claims
        print(f"quota/privacy prune failed: {type(exc).__name__}", file=sys.stderr)
    return time.monotonic() + 3600


def _reconcile_conversations(connect_fn) -> None:
    """Settle turns whose bound job is already terminal or missing."""
    try:
        with connect_fn() as conn:
            settled = reconcile_pending_requests(conn)
        if settled:
            sample = ", ".join(item["requestId"] for item in settled[:10])
            print(f"settled {len(settled)} stale conversation request(s): {sample}",
                  file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - housekeeping must not stop claims
        print(f"conversation reconciliation failed: {type(exc).__name__}", file=sys.stderr)


def _purge_auth_if_due(connect_fn, next_purge: float) -> float:
    """Run the auth housekeeping when due; a failure is retried at the next interval."""
    if time.monotonic() < next_purge:
        return next_purge
    try:
        conn = connect_fn()
        try:
            purge_expired_auth(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - housekeeping must never stop the job loop
        print(f"auth housekeeping failed ({type(exc).__name__}); retrying next interval",
              file=sys.stderr)
    return time.monotonic() + PURGE_INTERVAL_SECONDS


def _child_argv(args, index: int) -> list[str]:
    """One supervised worker process: the same options, one process, no health port."""
    argv = [sys.executable, "-m", "scripts.worker", "--processes", "1",
            "--processes-in-replica", str(args.processes),
            "--worker-id", f"{args.worker_id}-{index}", "--health-port", "0",
            "--lease-seconds", str(args.lease_seconds), "--idle-seconds", str(args.idle_seconds),
            "--max-idle-seconds", str(args.max_idle_seconds),
            "--concurrency", str(args.concurrency)]
    if args.drain_seconds is not None:
        argv += ["--drain-seconds", str(args.drain_seconds)]
    return argv


def _supervise(args, settings, health_port: int) -> int:
    """Run `args.processes` workers; return the exit code for the replica."""
    with open_connection(settings) as startup_conn:
        check_connection_budget(startup_conn, settings, roles=WORKER_POOL_ROLES,
                                processes=args.processes)
        prepare_database(startup_conn, settings.default_collection)
        dsn = resolved_database_url(settings, startup_conn)
        configure_runtime_database(dsn)
        settings = replace(settings, database_url=dsn)
        env = dict(os.environ)
        if settings.embedding_threads == 0:
            env["EMBEDDING_THREADS"] = str(share_of_cpus(args.processes * args.concurrency))
        children = [subprocess.Popen(_child_argv(args, index), env=env)
                    for index in range(args.processes)]
        stopping = Event()
        restore_signals = install_stop_signals(stopping.set)
        try:
            auth_service = build_auth_service(settings, connector(settings))
        except AuthConfigurationError:
            auth_service = None
        probe = ReadinessProbe(timeout_seconds=settings.readiness_timeout_seconds)
        health_context = (
            WorkerHealthServer(
                "0.0.0.0", health_port,
                accepting=lambda: not stopping.is_set()
                and all(child.poll() is None for child in children),
                stopping=stopping.is_set,
                readiness_check=lambda: probe.check(
                    dsn=direct_database_url(settings), auth_service=auth_service,
                    auth_mode=settings.auth_mode),
            )
            if health_port > 0 else nullcontext()
        )
        code = 0
        try:
            with health_context:
                while not stopping.wait(1.0):
                    dead = [child for child in children if child.poll() is not None]
                    if dead:
                        print(f"worker process {dead[0].pid} exited with {dead[0].returncode}; "
                              "stopping the replica", file=sys.stderr)
                        code = 1
                        break
        finally:
            restore_signals()
            for child in children:
                if child.poll() is None:
                    child.terminate()  # SIGTERM: each child drains its in-flight jobs
            grace = (args.drain_seconds if args.drain_seconds is not None
                     else args.lease_seconds) + 30
            deadline = time.monotonic() + grace
            for child in children:
                try:
                    child.wait(timeout=max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    child.kill()
        return code


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-id", default=f"{socket.gethostname()}-{os.getpid()}")
    parser.add_argument("--lease-seconds", type=int, default=60)
    parser.add_argument("--idle-seconds", type=float, default=1.0)
    parser.add_argument("--max-idle-seconds", type=float, default=15.0,
                        help="idle polling backs off to this; a queued job wakes workers at once")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="claim/execute threads in this process (1-32)")
    parser.add_argument("--health-port", type=int, default=None,
                        help="HTTP health/readiness port (defaults to WORKER_HEALTH_PORT; 0 disables)")
    parser.add_argument("--drain-seconds", type=float, default=None,
                        help="on SIGTERM, wait this long for in-flight jobs before requeueing "
                             "them (defaults to --lease-seconds); keep it under the "
                             "platform's termination grace period")
    parser.add_argument("--once", action="store_true", help="claim at most one job, then exit")
    parser.add_argument("--processes", type=int,
                        default=int(os.environ.get("WORKER_PROCESSES", "1") or 1),
                        help="worker processes in this replica (1-32; default WORKER_PROCESSES "
                             "or 1), each with --concurrency threads")
    parser.add_argument("--processes-in-replica", type=int, default=None,
                        help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.lease_seconds <= 3600 or not 0.05 <= args.idle_seconds <= 60:
        parser.error("worker timing settings are outside supported bounds")
    if args.drain_seconds is not None and not 0 <= args.drain_seconds <= 3600:
        parser.error("--drain-seconds must be between 0 and 3600")
    if not 1 <= args.concurrency <= 32:
        parser.error("--concurrency must be between 1 and 32")
    if not 1 <= args.processes <= 32:
        parser.error("--processes must be between 1 and 32")
    if args.once and args.processes > 1:
        parser.error("--once claims one job in one process; drop --processes")

    settings = load_settings()
    raise_open_file_limit()  # child processes inherit it
    health_port = settings.worker_health_port if args.health_port is None else args.health_port
    if not 0 <= health_port <= 65535:
        parser.error("--health-port must be between 0 (disabled) and 65535")
    if args.processes > 1:
        raise SystemExit(_supervise(args, settings, health_port))
    replica_processes = args.processes_in_replica or 1
    if settings.embedding_threads == 0 and args.concurrency > 1:
        # Job threads share one embedding model; split the container's CPUs (not
        # the host's) between them and any sibling processes.
        settings = replace(settings, embedding_threads=share_of_cpus(
            args.concurrency * replica_processes))

    # Keep the connection context open for the whole worker lifetime: when
    # DATABASE_URL is unset this holds the embedded pgserver running. Exiting
    # the block would stop the server the loop still needs.
    with open_connection(settings) as startup_conn:
        check_connection_budget(startup_conn, settings, roles=WORKER_POOL_ROLES,
                                processes=replica_processes)
        prepare_database(startup_conn, settings.default_collection)
        dsn = resolved_database_url(settings, startup_conn)
        configure_runtime_database(dsn)
        settings = replace(settings, database_url=dsn)
        handlers = build_worker_handlers(settings)
        artifact_executor = RunExecutor(
            handlers.artifacts,
            data_dir=settings.data_dir,
            max_storage_bytes=settings.workspace_storage_max_bytes,
        )
        executor = KindDispatchingExecutor(
            conversation=handlers.conversation, artifacts=artifact_executor)
        connect_fn = connector(settings)
        store = JobStore(connect_fn)

        if args.once:
            _drain_source_invalidations(connect_fn, args.worker_id)
            store.recover_expired(limit=100)  # a crashed run's job is claimable now
            _reconcile_conversations(connect_fn)
            run_once(store, args.worker_id, executor, lease_seconds=args.lease_seconds)
            _reconcile_conversations(connect_fn)
            return

        next_purge = 0.0
        next_quota_prune = 0.0

        def maintenance() -> None:
            nonlocal next_purge, next_quota_prune
            next_purge = _purge_auth_if_due(connect_fn, next_purge)
            _drain_source_invalidations(connect_fn, args.worker_id)
            next_quota_prune = _prune_quotas_if_due(connect_fn, next_quota_prune)
            try:
                store.recover_expired(limit=100)
            except Exception as exc:  # noqa: BLE001 - maintenance must not stop claims
                print(f"lease recovery failed: {type(exc).__name__}", file=sys.stderr)
            _reconcile_conversations(connect_fn)

        def on_error(thread_worker_id: str, exc: Exception) -> None:
            print(f"worker {thread_worker_id} failed: {type(exc).__name__}", file=sys.stderr)

        runner = WorkerRunner(
            store,
            args.worker_id,
            executor,
            lease_seconds=args.lease_seconds,
            idle_seconds=args.idle_seconds,
            max_idle_seconds=args.max_idle_seconds,
            drain_seconds=args.drain_seconds,
            concurrency=args.concurrency,
            maintenance=maintenance,
            maintenance_interval_seconds=5.0,
            on_error=on_error,
        )
        try:
            auth_service = build_auth_service(settings, connect_fn)
        except AuthConfigurationError:
            auth_service = None
        probe = ReadinessProbe(timeout_seconds=settings.readiness_timeout_seconds)
        health_context = (
            WorkerHealthServer(
                "0.0.0.0",
                health_port,
                accepting=lambda: runner.accepting,
                stopping=lambda: runner.stopping,
                readiness_check=lambda: probe.check(
                    dsn=direct_database_url(settings),
                    auth_service=auth_service,
                    auth_mode=settings.auth_mode,
                ),
            )
            if health_port > 0
            else nullcontext()
        )
        restore_signals = install_stop_signals(runner.request_stop)
        # A plain, direct connection of its own: it stays in LISTEN, which a
        # transaction pooler cannot carry.
        listen_dsn = direct_database_url(settings)
        Thread(target=listen_for_jobs, args=(lambda: connect(listen_dsn), runner),
               daemon=True, name="advisor-job-listener").start()
        try:
            with health_context:
                runner.run()
        finally:
            restore_signals()


if __name__ == "__main__":
    main()
