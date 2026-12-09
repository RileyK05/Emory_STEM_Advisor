# Emory STEM Advisor

A grounded advising system with a Python API, Postgres/pgvector retrieval, and a React frontend. The architecture contract and current implementation status live in [docs/architecture.md](docs/architecture.md).

The frontend ships two entries from one codebase: **Main** for students and
advisors, and **Admin** at `/admin` (`/admin.html` under Vite) for institutional
management and review. They share authentication but load separate bundles.
Expiring, scoped prompt/retrieval overrides are an admin API (`/api/debug/*`)
with no bundle of their own. The two session roles are student and admin.

## Highlights

Emory STEM Advisor answers students' questions about courses, prerequisites,
majors and careers in plain language, cites every claim, and turns a chat into
real files: degree checklists, four-semester plans, credit-tracking
spreadsheets, side-by-side major comparisons and web-page guides. It runs on
about 50,000 lines of Python, 10,000 lines of TypeScript and 30,000 lines of
tests, across more than 280 commits since September 2026.

**Built to scale**

- **Passes the 300-conversation launch gate.** All 300 simultaneous
  conversations completed with zero failures, even with 10% of model calls
  forced into rate-limit errors. p95 time to first progress was 4.4 s (target
  under 5 s) and p95 full answer 26.1 s (target under 60 s), measured on a
  64-core host with model latency simulated from real research turns
  ([load results](docs/plans/scale-6000.md)).
- **Handles 6,000 simultaneous conversations.** 99.5% completed with zero jobs
  lost, zero "database busy" errors, and the database under 30% of its
  connection limit.
- **Scales up and out.** Multi-process API and worker replicas use every core;
  a `FOR UPDATE SKIP LOCKED` job queue means no two workers ever take the same
  job; KEDA adds workers as the queue grows; PgBouncer pools connections in
  transaction mode; thread counts follow the container's real CPU quota; and
  on direct connections a startup preflight refuses a deployment whose pools
  would exceed the database's connection limit.
- **Load testing found two real bugs, and both are fixed.** A
  thread-pool/connection-pool deadlock under bursts, and a silent failure when
  a process ran out of file descriptors. Each fix has a regression test that
  fails without it.

**Grounded, trustworthy answers**

- **The prerequisite graph is deterministic and never written by a model.** It
  is parsed straight from Emory's Course Atlas: 6,000+ courses, 155 programs,
  and the Atlanta/Oxford campus equivalence derived from the Atlas itself. A
  test fails the build if a model ever reaches that code.
- **Hybrid retrieval with large speedups.** pgvector HNSW plus Postgres full-text
  search cut semantic search from 785 ms to 66 ms (12x) and keyword search up
  to 16x, with recall unchanged.
- **Every reply is checked before a student sees it.** Five families of checks
  cover safety, file claims, Emory policy facts, perspective and course
  identity, and an answer may only name a course a source actually publishes.
- **Honest about the web.** Public web search is offered only for career and
  direction questions; forum posts are weighed as word of mouth and are never
  allowed to stand behind an Emory rule or a course requirement.

**Safe for students**

- **A question router reads every message before research starts.** It sorts
  questions by kind and by graded distress. On 318 committed edge cases it
  handled 308 cleanly (word lists alone: 255), and none of the 34 risk cases
  were under-escalated.
- **Crisis and support replies come from hand-verified text.** Code publishes
  them from one reviewed file, the only place the app keeps contact details.
- **Hardened against abuse.** Per-address rate limits, per-student quotas, a
  strict Content Security Policy, a closed zero-click data-exfiltration path,
  and Office/HTML execution built for a separate, isolated sandbox worker with
  LibreOffice macros locked down.

**Production engineering**

- **More than 2,190 backend tests against real Postgres** plus browser and
  integration tests in Chromium; four CI jobs gate every push, all green.
- **Strict contracts.** 523 named SQL queries and no inline SQL in app code; a
  test fails when the Python API schemas and the TypeScript types drift apart;
  a schema-parity check proves fresh installs and upgraded databases are
  identical.
- **Azure infrastructure as code.** About 1,400 lines of Bicep: Container Apps,
  private-network PostgreSQL Flexible Server with pgvector, Key Vault, Blob
  storage, autoscaling and alert rules.
- **Its own campus map**, drawn from an OpenStreetMap survey and linked to the
  buildings named in answers.

## Contributing

You can't push here directly: fork, branch, and open a pull request.
Step-by-step instructions: [CONTRIBUTING.md](CONTRIBUTING.md).

## Repository layout

| Location | Purpose |
| --- | --- |
| `backend/app/` | Backend services grouped by domain; HTTP handlers in `api/routes/` |
| `backend/configs/` | Versioned settings and hand-written data (programs, departments, nudges, source conflicts) |
| `backend/scripts/` | Routine commands; `smoke/` for live checks, `manual/` for one-off probes |
| `backend/tests/` | Offline tests, including real Postgres checks |
| `frontend/src/components/` | Feature folders containing their panels, components, and helpers |
| `frontend/tests/` | Client/browser checks, with the API test server in `fixtures/` |
| `docs/` | Architecture contract, requested handoffs in `plans/`, existing findings in `audit/` |
| `data/` | Ignored runtime data, uploads, catalog snapshots, and test scratch data |
| `sandbox/` | Isolated execution worker deployment |

## Run the local Linux development stack

Install Docker Desktop with the Linux container engine enabled, then run from the repository root:

```sh
docker compose up --build
```

The frontend is at http://localhost:5173, the API at http://localhost:8000, and Postgres is published on localhost:5432. The API applies database migrations when the first database-backed request arrives. Postgres data persists in a named volume; uploaded and ingested files live in the gitignored `data/` directory.

Use the Vite origin (http://localhost:5173) to reach the API through its proxy. A host-side request sent straight to http://127.0.0.1:8000 arrives from the compose bridge gateway address, not loopback, so development auth returns 401; that is expected, not a credential problem.

The backend image runs as root with `--reload` on 0.0.0.0 as development scaffolding only. Do not deploy it as-is; a production image must run as a non-root user without the reloader.

`transformers==4.38.2` and `sentence-transformers==3.0.1` are pinned on purpose (see AGENTS.md). CI's deploy checks build the production and development images, and the backend's multi-process load runs exercise it on Linux.

## Run without Docker

From the repository root, with the project venv active, `python dev.py` starts the
worker, the Vite dev server and the API (embedded Postgres when `DATABASE_URL` is
unset), and points the frontend at the API by writing `frontend/.env.local`.
Ctrl-C stops all three and shuts Postgres down cleanly.

The image is intended to install CPU-only PyTorch without downloading model weights during build; the first model-backed request may download them. Configure provider settings through a root `.env` copied from [.env.example](.env.example). Never commit keys or credentials.

Every question is answered by research, which needs a permitted tools-capable
connection. The advisor keeps a private plan and notebook, revisits earlier
passages, and searches older conversation turns. Published work carries between
turns in the same chat; source selection and fresh citation checks still apply.
Long chats use paged history. API and worker processes must both load the same configuration;
restart them after changing it. See the [working-space contract](docs/architecture.md).

### Make an artifact

Tick **Make a file** under the message box, then ask, naming the program. The
box decides whether a file is made; the words pick its kind. Good examples:

- "A checklist for the Computer Science BS."
- "A four-semester plan for the Biology BS."
- "A spreadsheet tracking my Biology BS credits."
- "A web page guide to the Computer Science BS."
- "Compare the Computer Science BA and BS."
- "What if I switched to the Math BS? I've taken MATH 111 and CS 170."

Checklists, guides, comparisons and trackers are built from the program's
records, plans get a course map, and what-if questions get a chart of the
requirement lines your courses appear on. API callers that do not send
`makeArtifact` keep the older wording-based detection.

The answer appears first; the artifact card starts queued and fills in when the
worker finishes. If the card stays queued, the worker is not running; the API
alone only queues work.

## Run backend checks against real Postgres

Tests use a disposable Postgres service, separate from the development database:

```sh
docker compose --profile test up -d --wait postgres-test
docker compose --profile test run --build --rm backend python -m pytest
```

For host Python 3.12 checks, install `backend[dev]`, start the same test service,
then from `backend/` run (pytest intentionally ignores `.env`):

```powershell
$env:TEST_DATABASE_URL="postgresql://advisor:advisor@localhost:5433/advisor_test"
..\.venv\Scripts\python -m pytest
..\.venv\Scripts\python -m ruff check .
```

An external `TEST_DATABASE_URL` must explicitly name a disposable database ending
in `_test`, different from `DATABASE_URL`. Tests clear its application data.
Without it, the fixture creates an isolated embedded `pgserver`; it never selects
the development database. The Docker path avoids embedded startup limitations
on Windows. Password authentication works without `PGPASSWORD`.

If Windows denies access to pytest's default temporary folder, pass
`--basetemp ../data/test-runs/pytest-<unique-run-id>` from `backend/`. Use a fresh
directory for each run; pytest clears an existing basetemp, so concurrent runs
must never share it. Keep test scratch under ignored `data/test-runs/`.

## Optional HTML visual review

HTML artifacts can be rendered to a screenshot and reviewed by a
vision-capable connection profile before publication. The screenshot runs
inside the disposable sandbox host, not the API or worker process.

Build the fixed browser image on the separate sandbox host:

```sh
docker build -f sandbox/Dockerfile.browser -t emory-sandbox-browser:1.50.0-v1 .
```

Set `VISUAL_ARTIFACT_REVIEW_ENABLED=true`, `SCREENSHOT_RENDERER=sandbox`,
`SANDBOX_SCREENSHOT_IMAGE`, and the existing `SANDBOX_REMOTE_URL` /
`SANDBOX_BEARER_TOKEN`. The selected profile must declare the `vision`
capability. The renderer aborts all network routes and disables JavaScript; a
failed or unavailable review keeps the original validated artifact instead of
blocking generation. `SCREENSHOT_RENDERER=playwright` exists only as a local
development convenience and is not the deployed path.

## Schema baseline and existing data

Fresh databases apply [032_schema.sql](backend/app/db/baseline/032_schema.sql)
once, followed by the post-baseline
[migrations](backend/app/db/migrations/) (`033` onward).
Existing databases and backups keep their original migration history and upgrade
through the byte-preserved [legacy archive](backend/app/db/legacy_migrations/),
then the same post-baseline migrations. Neither path requires resetting the database.
From `backend/`, `python -m scripts.schema_baseline` verifies that both paths
produce the same tables, constraints, indexes, triggers, and functions.

To copy a verified backup into a separate embedded database using the baseline,
run `python -m scripts.restore_consolidated BACKUP --data-dir NEW_DIRECTORY`.
The destination must not exist. The command verifies all application rows,
foreign keys, source version state, and referenced files, then stops the new
server. It leaves the original database and configuration untouched. Use the
[backup and recovery guidance](docs/architecture.md#persistent-backup-and-recovery)
for the existing recovery commands and constraints.

The course exploration graph is fixed departments → learned topics → course
leaves. It stores containment, with no lateral course similarity links.
`backend/configs/departments.toml` controls fixed subject membership; topic
clustering runs separately inside each unit. Semantic chunk retrieval supplies
LLM evidence, and the deterministic prerequisite graph supplies requirements.

## Get the advising data as a teammate

The data is not in git. Ask for the latest team snapshot from the private shared
folder. Install with `pip install -e "backend[dev]"`, which includes the embedded
database, then from `backend/` on a clone with no `data/` folder yet:

```bash
python -m scripts.restore_consolidated PATH/TO/advisor-YYYYMMDD.zip --data-dir ../data
```

Then `python dev.py` runs the app against it, and
`python -m scripts.eval_retrieval` runs the retrieval questions. Your copy is yours:
tests cannot affect anyone else. To take a newer snapshot, delete or rename `data/`
and restore again. Real answers need your own model settings in `.env`; the snapshot
holds no keys. The embedding model downloads on first use.

To publish a snapshot, stop the API and worker, then from `backend/`:

```bash
python -m scripts.team_snapshot --backup ../data/team/advisor-YYYYMMDD.zip --maintenance-confirmed
```

It carries public advising data only, and keeps the file only if a full restore
succeeds. Users, conversations, records and traces stay out, and any new table stays
out until it is added to `SHARED_TABLES` in the script. Do not share a plain backup.

## Reproduce the corpus from an empty `data/`

The repository does not commit catalog, program, or eval data. From `backend/`,
the following rebuilds the same corpus a teammate can verify against:

```powershell
python -m scripts.migrate                                   # applies every pending migration
python -m scripts.scrape_programs --skip-departments       # catalog PDF -> data/programs/catalog/
python -m scripts.bootstrap_programs --collection NAME   # ingest catalog+departments, then bind programs.jsonl
# Or the two-step form:
python -m scripts.ingest --collection NAME --origin-manifest ../data/programs/ingest-manifest.json ../data/programs/catalog/* ../data/programs/departments/*
python -m scripts.import_programs --collection NAME        # after ingest: binds programs to their sources
python -m scripts.reconcile_source_origins --collection NAME --manifest <verified-legacy-groups.json>
```

Notes:

- The origin manifest ties each canonical Markdown file to the exact scrape SHA.
  `data/programs/ingest-manifest.json` is the scraper's output, not hand-written.
- Ingest before `import_programs`: a program binds only to a current indexed
  source with the exact identity the scraper recorded, so importing first leaves
  every program `unbound`. The import prints bound / unresolved / unbound counts;
  the 2026-10-11 catalog binds all 152.
- A manifest entry may carry a `provenance` object that classifies the source
  (`institutional_catalog`, `institutional_department`, `institutional_policy`,
  `institutional_publication`, or `career_reference`) with optional `publisher`,
  `source_url`, `edition`, `geography`, `occupation_id`, `published_at`,
  `acquired_at`, `attribution`, and the publication facets `title`,
  `institution`, `issuing_unit`, `document_roles`, `applicability`, and
  `applicability_status`. The scraper writes it for catalog and department files;
  curated career references use the same `--origin-manifest` import with a
  hand-verified entry, and the reviewed advising-upload pilot is prepared by
  `scripts.prepare_advising_documents` and ingested the same way. Ordinary uploads
  cannot set it.
- `reconcile_source_origins` merges duplicated legacy program sources only for
  groups explicitly verified; keep that verification explicit rather than
  merging on a name match.
- Retire the bogus "Department of Veterans Affairs" program source with the
  existing named query. The catalog splitter fix prevents it on a fresh scrape,
  so on a clean rebuild this is a no-op.
- Rebuild the atlas and simgraph (`scripts.import_atlas`, `scripts.build_simgraph`)
  only if the atlas changed.
- Last measured on the development database (2026-11-11): 374 current of 593
  total sources, 155 programs, and 6,014 courses (4,969 current). A clean rebuild
  should reach the same counts.

## Continuous integration

[.github/workflows/ci.yml](.github/workflows/ci.yml) runs the backend suite
against a `pgvector` Postgres service, the schema-parity check, and the frontend
`typecheck`/`build`/`format:check`/`test` on every push to `main` and every pull
request. The frontend integration job drives Chromium against the real API and a
Postgres service, and must pass like the others. [deploy-checks.yml](.github/workflows/deploy-checks.yml)
compiles the Bicep and builds every image when infrastructure or deploy files change.

## Azure deployment scaffold

[infra/README.md](infra/README.md) documents the two-phase Bicep deployment:
production API/worker/migrate images, a Vite+nginx web image, Container Apps,
PostgreSQL Flexible Server with the `vector` extension, Blob + Azure Files,
Key Vault, monitoring, and a migrate job. `bash deploy/azure/deploy.sh` builds
the images in ACR, sets the Key Vault secrets, deploys the apps and runs the
migration.

This is a base, not the school's final topology. PostgreSQL, storage and Key
Vault are private behind a VNet, and only the web app has public ingress. It
still uses Azure Files for `DATA_DIR` and the existing OIDC adapter. The custom
internal sign-in, Blob adapter and retention policy remain in
[docs/plans/azure-hosting-requirements.md](docs/plans/azure-hosting-requirements.md).

## Frontend checks

From `frontend/`, run `npm ci`, then `npm test` and `npm run build`.
`npm run test:integration` also exercises the browser against the real API and a
temporary Postgres database with offline fake models. It needs the backend dev
dependencies and a locally installed Chromium browser.

Run `python -m scripts.worker` from `backend/` to process native artifact jobs.
Generation uses the configured capable provider; local HF experiments do not
support constrained artifact output or native tool calls. Manual native artifacts
remain available. See the architecture for evaluated routing, operation limits,
private OIDC preparation, and [sandbox/WORKER.md](sandbox/WORKER.md) for the
dedicated Office/code worker. Production activation and live isolation checks
remain separate from local scaffolding.

Private OIDC generation requires evaluated connection routing. Configure an
encrypted connection profile with every required data scope (including
`private_workspace`), set `ROUTING_ENABLED=true` and
`ROUTING_EVAL_SUITE_HASH`, run that evaluation, then record its actual outcome:
`python -m scripts.record_profile_evaluation PROFILE_ID --suite-hash HASH --status passed --metrics RESULTS.json`.
The command records an operator attestation; it does not run or verify the
evaluation. Editing the profile requires evaluating its new revision. An
environment API key alone cannot serve a private workspace.

Deleting a workspace creates a permanent deletion tombstone and revokes its
sessions. Signing in again with the same identity does not reopen that workspace;
writes return 410. Re-enrollment would require a separate account-lifecycle policy.
