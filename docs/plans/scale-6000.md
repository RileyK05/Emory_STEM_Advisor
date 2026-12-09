# Scale to 6,000 concurrent turns

First written 2026-11-08 from the P5.5 load run on the development host; updated
2026-12-09 with the multi-process runs on a rented 64-core Linux host, which pass
Tier 1 and complete Tier 2. Both harnesses drive the real API, Postgres schema and
job workers with fake model seams, so the numbers isolate application and
database limits rather than provider latency.

## Targets

| Tier | Load | Gate |
| --- | --- | --- |
| 1 | 300 concurrent turns | p95 first token < 5 s; p95 full answer < 60 s; zero failures apart from the honest rate-limited outcome during the injected 429 burst |
| 2 | 6,000 concurrent turns | Record p50/p95; zero lost turns; no exhausted DB connection; queue drains |

## Measured on a 64-core host (2026-12-09)

Host: a rented Vast.ai machine, AMD EPYC 7B12, 64 cores, 126 GB, Postgres 16 from
`pgserver` behind PgBouncer in transaction mode, synthetic data only. Code: main at
`6c75430` plus the two fixes below. Shared shape (from `backend/`):

```bash
SHAPE="--documents 40 --chunks-per-document 25 --provider-p50-ms 3140 --provider-p95-ms 4700 \
  --token-p50 8925 --token-p95 12800 --rate-limit-fraction 0.1 --rate-limit-retry-after 1 \
  --pooler on --pooler-pool-size 100 --pool-size 40 --max-concurrency 40 --max-connections 400"
python -m scripts.load_stack up --requests 300 --concurrency 300 --drivers 4 \
  --api-processes 4 --worker-processes 10 --worker-concurrency 32 --poll-ms 500 $SHAPE
python -m scripts.load_stack up --requests 6000 --concurrency 6000 --drivers 12 \
  --api-processes 8 --worker-processes 16 --worker-concurrency 32 --poll-ms 2000 \
  --timeout-seconds 3600 --startup-seconds 300 $SHAPE
```

All turns arrive at once (a closed loop with concurrency equal to the request
count), which is harsher than real traffic. "First progress" is the first research
stage event a student sees; it stands in for first token.

| Tier | Completed | Failed jobs | p50 / p95 first progress | p50 / p95 full answer | Peak server connections |
| --- | --- | --- | --- | --- | --- |
| 1: 300 turns | **300 / 300** | 0 | 3.7 s / **4.4 s** | 18.3 s / **26.1 s** | 111 of 400 |
| 2: 6,000 turns | **5,969 / 6,000** | 0 | 114 s / 203 s | 132 s / 217 s | 117 of 400 |

**Tier 1 passes:** p95 first progress 4.4 s (< 5 s), p95 full answer 26.1 s (< 60 s),
no failures, and every turn hit by the injected 429 burst retried and finished.
1,273 model calls were recorded (4.2 per turn).

**Tier 2 completes:** no job failed or was left open (the queue drained), no
request got a 503, and the database never came near its connection limit. The 31
missing turns are client transport errors (24 `ReadError`, 7
`RemoteProtocolError`): the load driver's connection dropped, mostly uvicorn's
keep-alive race; their jobs were not lost. 25,218 model calls were recorded.
Throughput was 25.6 turns/s over 234 s, which is the worker-slot ceiling
(16 processes x 32 slots / about 20 s per turn), so the long first-progress times
are queueing for a worker slot, not a stall: more worker replicas shorten them
linearly. Peak "idle in transaction" connections (98 and 100 of PgBouncer's 100)
were all younger than a second: worker threads waiting for the GIL between
statements, not open transactions left behind.

### What the first rented run found

The first attempt on the same kind of host failed almost every turn. Two bugs, both
now fixed and covered by tests:

1. **An out-of-descriptors process cached an empty query set.** Containers start
   processes with a soft limit of 1,024 open files (hard limit 1,048,576), and an
   API process serving 1,500 clients ran out. `Path.glob` swallows `OSError`, so
   the named-query loader saw an empty directory and `lru_cache` kept that for the
   life of the process: every later request failed with "unknown query name".
   The loader now lists with `iterdir` (which raises), refuses an empty set
   without caching it, and loads at app startup; `serve`, `worker` and
   `load_stack` raise the soft limit to the hard one (`app/util/fds.py`).
2. **A burst larger than the threadpool deadlocked the pool.** A sync dependency
   borrows its connection on a threadpool thread and the sync route needs another
   thread. Once every thread waited inside a borrow, the requests holding
   connections could not run to return them, and everything failed with 503 at
   the pool timeout (117 of 2,400 turns completed in a WSL repro). Request
   database work now takes a per-process slot on the event loop first
   (`app/db/request_slot.py`), so a waiting request holds no thread and at most
   `min(DB_POOL_MAX_SIZE, HTTP_THREADPOOL_TOKENS)` requests compete for threads.
   Production defaults (pool 20, 40 threads) were exposed to it above about 40
   concurrent database requests per API process.

## Measured Tier 1 on the development host (2026-11-08, superseded)

Command (from `backend/`):

```bash
python -m scripts.load_test --scenario conversation --requests 300 --concurrency 300 \
  --workers 300 --documents 40 --chunks-per-document 25 \
  --provider-p50-ms 3140 --provider-p95-ms 4700 \
  --token-p50 8925 --token-p95 12800 \
  --rate-limit-fraction 0.1 --rate-limit-retry-after 1 \
  --max-concurrency 300 --pool-size 30
```

The latency and token medians/percentiles are P2.1's per-call split (its per-turn
p50/p95 divided by its calls-per-turn p50/p95), so the one-call legacy load path
carries the same token and time shape as the measured research turns. Each turn
gets its own fake-auth workspace.

| Run | Completed | Failed | p95 first token | p95 full answer | Pool waits |
| --- | --- | --- | --- | --- | --- |
| best clean-host run | 284 | 4 failed + 12 pending | 42.7 s | 62.4 s | conversation pool 30/30, 10 errors |
| earlier 300-worker run | 299 | 1 | 43.9 s | 64.3 s | 0 errors |
| 60-worker pilot | 60 | 0 | 12.4 s | 15.7 s | 0 errors |

**Tier 1 did not pass on this host** (the 64-core run above does). The first token misses by about 8x and the
full answer misses the 60 s gate. The binding limit is the per-role DB pool: 30
conversation connections cannot start 300 turns and finish their setup/retrieval
work within five seconds, so turns queue before the provider is called. Raising
`--pool-size` to 100 with a disposable `max_connections=500` did not help on this
8-core host (179 completed, 121 pool timeouts, p95 first token 54.5 s), and the
other runs were affected by a concurrent local workload. A larger host or
multiple API/worker replicas is needed before this gate can be re-run.

The failed turns are job failures after the 429 injection; their worker detail is
the honest rate-limited path, but the harness only records the generic terminal
failure, so the exact count is not used as a pass.

## Connection budget

`DB_POOL_MAX_SIZE` is per role per process. The API uses two roles (`default`,
`tool_execution`); a conversation worker uses three (`default`,
`conversation_execution`, `tool_execution`). The dev run used 30 per role, so one
API process and one worker process would already request 5 × 30 = 150
connections, above a default `max_connections=100`. The production preflight
refuses that startup. Tier 1 needs either:

- a connection pooler (pgbouncer) in front of Postgres, so application pools are
  not server connections; or
- a server `max_connections` large enough for `pool × roles × replicas` plus the
  ten-connection reserve; or
- fewer per-role connections and enough replicas to keep the turn queue short.

The 300-turn run shows that simply lowering the pool makes queueing worse. The
connection budget and the latency target must be sized together.

## Provider call rate

P2.1's 300 analysed turns:

| Measure | p50 | p95 | Mean |
| --- | --- | --- | --- |
| Calls per turn | 4.0 | 12.1 | 5.2 |
| Tokens per turn | 35,702 | 154,683 | 52,824 |
| Seconds per turn | 12.57 | 56.98 | 19.71 |

At 300 concurrent turns and the p50 shape, the sustained call rate is
`300 / 19.71 × 5.2 ≈ 79 calls/s`, or about **854,000 calls per 3 hours**. At the
p95 shape it is still about 27 calls/s, or **295,000 calls per 3 hours**. The
observed provider allowance was about **4,700 calls per 3 hours** (0.44 calls/s).
Even a single turn per second at the mean call count is about 56,000 calls per
3 hours.

**The current provider plan cannot carry Tier 1.** It is short by roughly two
orders of magnitude at the p50 shape and by more than an order of magnitude at
the p95 shape. Tier 1 requires either a much larger provider allowance or a
different answering shape with fewer calls per turn and a longer acceptable
turn time. This is U6: the user must confirm the production provider plan against
this rate before launch.

## Cost per turn and per student

The token distribution is the cost driver. `model_price_schedules` is empty in
the base, so this document gives the formula and the token volumes rather than a
dollar total that would imply a rate nobody entered.

For input rate `Rin` and output rate `Rout` in USD per million tokens, with the
observed 95/5 input/output split:

- p50 turn: `0.033917 × Rin + 0.001785 × Rout`
- p95 turn: `0.146949 × Rin + 0.007734 × Rout`
- per student per day at 10 turns: 10× the per-turn figure
- per student per day at 50 turns: 50× the per-turn figure

Enter the provider's current rates in the Admin price schedule before launch;
the spend alerts and usage dashboard stay Unknown until then. At any plausible
rate, the p95 turn costs about 4.3× the p50 turn in tokens.

## Worker and replica counts

The base Bicep sets API 1–10 replicas, one worker replica and
`--concurrency 4`. That base is sized for correctness, not Tier 1.

A defensible Tier 1 target, subject to a pooler and provider capacity:

| Component | Count | Why |
| --- | --- | --- |
| API replicas | 3 minimum, 10 maximum | 50 concurrent requests per replica |
| Worker replicas | 8 | 32 in-flight jobs each gives 256 slots; 300 turns then queue briefly |
| Worker concurrency | 32 per process | near the process thread cap, with a pooler holding server connections |
| `LLM_MAX_CONCURRENCY` | 40 per worker process | 8 × 40 = 320 provider calls in flight, matching 300 turns |
| Postgres | pgbouncer or `max_connections ≥ 500` | without a pooler, 8 workers × 3 roles × 20 = 480 connections |

The 64-core run used one host with 4 API and 10 worker processes (Tier 1) and
8 API and 16 worker processes (Tier 2), each worker at 32 slots, through
PgBouncer: the same per-process shape as this table on one machine. The provider
plan remains the harder constraint: even with enough application slots,
4,700 calls per 3 hours cannot serve 300 research turns at 4–12 calls each.

## Using every core, and the multi-process stack

`scripts.load_test` runs the API, workers and load generator in one Python
process, so its numbers describe that process, not the deployment; Tier 1's
miss on the 8-core dev host is partly that. The deployed shape now runs as:

- **Across machines:** the ingress spreads requests over API replicas; KEDA adds
  worker replicas for queued plus running jobs; workers claim with
  `FOR UPDATE SKIP LOCKED`, so no two processes or replicas take one job.
- **Across a replica's cores:** `API_PROCESSES` runs that many API processes on
  one port (the kernel spreads connections), and `WORKER_PROCESSES` runs that
  many worker processes under one supervisor that serves the health port,
  forwards SIGTERM for the drain, and exits if a child dies. Both default to 1
  until a measured run picks a value.
- **Threads:** torch threads come from the container's cgroup quota
  (`app/util/cpus.py`), not `os.cpu_count()`, which in a container reports the
  host's cores; processes and job threads split that quota.
- **Budget:** the connection preflight counts pools x roles x processes x replicas.

`scripts.load_stack up` boots that shape on one Linux host with the same fake
models: Postgres, PgBouncer in transaction mode when installed, N API processes,
M worker processes and K load-generator processes over real HTTP, then prints
completions, first-progress and full-answer percentiles, failed and open jobs,
recorded model calls and peak server connections. It is the harness for the
Tier 1 and Tier 2 runs above. It also prints the peak of active and
"idle in transaction" server connections, the statements left idle longest, and
the HTTP detail of driver errors.

## What the deployed run must record

Run Tier 1 and Tier 2 against the deployed stack with the same fake-provider
distribution and record: completed/failed counts, p50/p95 first token, p50/p95
full answer, pool waits and errors, `max_connections`, provider calls per turn,
and cost per turn/student/day from a populated price schedule. The 64-core
single-host run passes Tier 1 with fake models; it does not replace the deployed
run (real ingress, replicas on separate machines, managed Postgres) or a real
provider.
