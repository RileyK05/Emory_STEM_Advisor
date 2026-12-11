# Architecture: Emory STEM Advisor

This is the single design doc for the project. It is the contract: code and
the frontend API types (`frontend/src/api/types.ts`) must match it. A section
that states a requirement the code does not yet meet says so explicitly.
Handoffs in `docs/plans/` and findings in `docs/audit/` are evidence, never
another contract.

The primary goal is accuracy: institutional advice must be grounded in the
internal docs, and the system must be able to show why each claim is believed.
The artifact tools may also use user-supplied documents/data, with that
provenance distinguished from authoritative institutional material.

The data layer has four parts:

| Layer | Job | Built from |
| --- | --- | --- |
| Keyword | Find chunks that use the query's words | Postgres full-text search |
| Embeddings | Find chunks that mean the same thing in other words | Embedding model, pgvector |
| Prerequisite graph | What a course requires and what it unlocks | Parsed **deterministically** from Emory's course atlas. **An LLM never writes it** |
| Similarity graph | Course recommendations and visuals | Clustering of course embeddings, plus hand-written nudges |

The first three are retrieval seams that feed one fusion and citation
contract. The similarity graph is separate: fixed departments contain learned
topic groups and their courses. There is no TOC layer.

## Provenance: this grew out of Stacks

Stacks is an earlier project by the same author (a local-first, single-user
study tool; separate private repository). **Stacks is a reference, not a
template.** Its layers share names with ours but behave differently, so a
table that fit a Stacks layer is no evidence it fits ours. Design each layer
from what it does here, then check Stacks for lessons.

Rules: (1) nothing from Stacks is adopted by default; only **Keep** and
**Adapt** items apply. (2) Stacks code, schemas, configs, and names are not
copied; a lesson enters by being written here. (3) Where terms differ, this
project's meaning wins. (4) Moving an item between lists is a decision: edit
this file and say why.

| Term here | Stacks term | Difference |
| --- | --- | --- |
| collection | course | A container of sources, with no owner student and no memory. |
| source / locator / chunk | same | Same. |
| prerequisite graph | dependency graph (LLM-tagged) | Atlas-derived, deterministic, authoritative; never model-written. |
| similarity graph | chunk↔chunk course graph | Department → learned topics → courses; whole-subtree recommendations and visuals. |
| fusion | fusion + cross-encoder reranker | Relevance allocation across sources; no reranker. |
| artifact | artifact | Validated specs with immutable revisions and conversational editing; no desktop Office/Companion mechanics. |
| (none) | TOC; memory (`MemoryObject`) | Dropped. Conversation "memory" views here inspect saved conversation context only. |

**Keep.** Free-string `locator_type` (and other `kind`/`target_type` fields).
`UNIQUE (source_id, chunk_index)`, so a double-ingest race fails loudly. Only
`status='indexed'` sources are citable, and every seam filters on it. Locator
offsets and chunk text come from the same joined text. Fallback line-range
locators cover text with no structure, including preamble; never cite preamble
as the next heading. Text normalization (BOM, NFC, cp1252, NUL stripping). No
full-extracted-text column. Embedding absence is "no row", never NULL, with a
dimension guard in SQL and at write. Traces keep per-chunk seam attribution.
Eval cases reference (source, exact locator label), never chunk IDs; "page 1"
must not match "page 12"; seams and fusion are compared at the same k. Uploaded
text is fenced as untrusted data in every prompt. The keyword seam tokenizes to
`[a-z0-9]+` with OR semantics, preserving the fixed S/U search alias as the
indexed `satisfactory/unsatisfactory` compound. Fusion normalizes every seam higher-is-better.
Whole topic groups are returned for exploration; no lateral similarity links.

**Adapt.**
- Embeddings: per-model rows, so models can be compared on the eval set.
- Chunk/locator mapping: a chunk never crosses a locator, so one `locator_id`
  per chunk replaces Stacks' `chunk_locators` join table.
- Clustering: agglomerative hierarchy and medoids over courses within fixed
  departments; deterministic labels.
- Jobs: persistent claims (not held row locks), heartbeats, dead-lettering
  after N claims, a savepoint per stage, and "mark indexed" raises if it
  updates nothing.
- Access control: authorization happens at the API boundary through verified
  workspace ownership plus a shared corpus (Stacks trusted the given course ID).
- Persistent conversations and artifacts: immutable inputs/revisions,
  expected-parent checks, draft recovery, and summary coverage; no student
  mastery or course memory.
- Usage and operation budgets: per-attempt accounting and a shared operation
  budget for routing, retries, batch and tool jobs; no pricing tiers or billing.
- Replacement publication: stage new indexes/revisions and publish only against
  the expected current revision; failures retain last good data.
- Artifact and tool reliability: separate intent/scope from search text,
  validate typed structures, preserve original Office files, export the chosen
  revision, and reject stale completions.
- Operational recovery: server backup/restore, not desktop `.course` archives.

**Drop.** The TOC (versions, entries, writer call, seam). LLM extraction of
concepts or dependencies (`knowledge_extraction`) and evidence-level review
gating for prerequisites. SQLite, WAL/single-writer rules, FTS5, Tauri,
llama.cpp, ONNX bundling, PyInstaller. The memory vocabulary and subsystems
(user/course memory, `MemoryObject`, student model, practice suites, mastery).
Companion window, Office add-in, document capture. `.course` archives, the
30-day trash and keepsakes. Customer pricing tiers and billing. The graded-work
three-zone assistance policy.

**Deferred.** A reranker and OCR, only on a documented baseline failure.

## Core principle

No single retrieval method is trusted alone. Each seam answers a different
question about the query. Candidates from all active seams are fused, and
every surviving chunk must carry a locator back to its source. A chunk that
cannot be traced to a source location never reaches the model.

Invariants. These hold in every configuration and are enforced by tests.

1. Every chunk handed to the generative model has a locator and an audit entry:
   retrieval records its contributing seams; research records its exact scoped
   read, source revision and server-issued evidence ID.
2. Vectors of different dimensionality or from different models are never
   scored against each other.
3. Seam settings, fusion parameters, and model routing live in versioned
   config. Nothing retrieval-critical is hardcoded.
4. Legacy retrieval refuses queries with zero grounded candidates. The opt-in
   research path can ask a clarification or explain insufficient evidence without
   citations; factual blocks still require exact evidence from the final request.
5. Every change ships with an eval delta against the frozen eval set. A
   regression blocks merge.
6. The prerequisite graph is written only by the atlas parser. No model call
   writes, edits, infers, or fills in any of its rows, including as a fallback
   when parsing fails. `tests/test_no_llm_in_prereq.py` enforces the imports.

## Decisions

Database connection ownership is explicit. Run endpoints complete database
bootstrap before entering JobStore transactions and retain no outer request
connection. Conversation execution uses its own bounded `conversation_execution`
pool while lease heartbeats, progress, and cancellation use the default control
pool. A handler returns a pooled request borrow before a store-owned operation
borrows from the same pool: conversation abandonment releases the request
connection before `JobStore.cancel`, so a single-slot pool cannot self-wait.
Tool execution ledgers use their own bounded `tool_execution` pool.
`DB_POOL_MAX_SIZE` is a limit per role per process, and no path nests a borrow
of the pool it already holds. The pooled runtime configures
`DB_STATEMENT_TIMEOUT_MS` and `DB_IDLE_TRANSACTION_TIMEOUT_MS`. A commit ends a
transaction but does not return the borrow, so paths that wait on a provider
call (synchronous query generation, the conversation turn guard, tool calls and
research calls) commit, release the borrow, and reacquire lazily for
accounting, fences and publication. Never release a borrow while an open
transaction must survive.

- **D1 Store:** Postgres 16+ with `pgvector`, raw SQL through `psycopg` 3. No
  ORM. Every statement is a named block in `backend/app/db/queries/*.sql`.
  Fresh installs use consolidated checkpoint `032_schema.sql`; existing
  databases retain the immutable `001`–`032` archive and their migration rows.
  Later changes append `033` and higher. SHA-256 checks accept exact historical
  LF/CRLF equivalents and normalize verified legacy metadata under the migration
  lock; any actual SQL change or incompatible history fails closed.
- **D2 Dev/test database:** the `pgserver` package (embedded Postgres with
  pgvector) when `DATABASE_URL` is unset. Production sets `DATABASE_URL`.
  Relative `DATA_DIR` values resolve from the project root, independent of the
  process working directory; absolute paths are preserved.
- **D3 Stable IDs:** content-addressed `uuid5`, so re-ingesting the same file
  gives the same IDs and saved citations keep resolving:
  `source_id = uuid5(collection_id, file_hash)`,
  `locator_id = uuid5(source_id, "loc:{ordinal}")`,
  `chunk_id = uuid5(source_id, "{chunker_version}:{chunk_index}")`,
  `course_id = uuid5(collection_id, "course:{code}")`.
  A `chunk_id` names a chunk by its index, so the chunking rules are part of
  what it means: one chunking measure is used on every ingest path, so the
  same bytes chunk the same way whichever path indexed them, and a re-index
  that would move a chunk's text under an unchanged id is refused unless the
  chunker version changed with it. The chunking measure counts the tokens a
  text occupies; the embedding measure counts the tokens the model sees,
  special tokens included, because that is what the model's ceiling applies
  to. The two are deliberately different.
- **D4 One locator per chunk:** a source's locators are disjoint, ordered, and
  cover all its text; a chunk never crosses a locator boundary, so
  `chunks.locator_id` is exact.
- **D5 Context budget:** `target_tokens = 384`, `overlap_tokens = 48`,
  `cited_set_size = 6`. Config loading rejects
  `cited_set_size * target_tokens > 0.6 * HF_MAX_CONTEXT`.
- **D6 Prerequisite storage:** every course code a requisite mentions is
  stored as a *mention*, always. The boolean requirement tree is stored only
  when the parse is unambiguous. The raw requisite text is always kept.
- **D7 Department topic graph:** fixed departments contain learned topic groups,
  which contain course leaves. Agglomerative clustering uses cosine distances
  only within each fixed department. No course-to-course scores or lateral
  edges are persisted.

## Assumptions and open questions

- **A1** Course leaves come from the atlas. Department membership is fixed;
  topic groups within departments are learned.
- **A2** The importer retains subject codes, not authoritative institutional
  department IDs. `configs/departments.toml` supplies explicit
  subject-to-department membership; unmapped subjects remain separate fixed
  units labelled by their exact code. This fallback is not a claim that a
  subject and a department are the same entity. Cached catalog records rarely
  carry ownership (the scraper cache omits the payload's `departments` field),
  so they cannot establish a general ownership map. Never infer or merge
  department membership from embeddings; verified membership can be added to
  the config and rebuilt without changing the clustering algorithm.
- **A3 Course requirement authority.** The public Course Atlas
  (`atlas.emory.edu` search/detail pages) is primary for course requirements:
  where it conflicts with the College Catalog, exact captured Atlas registration
  restrictions win (owner decision). Atlas evidence comes from the public UI
  only, never hidden APIs. `python -m scripts.manual.capture_course_atlas`
  stores browser-copied DOM as immutable local captures under
  `data/atlas/<term>-capture` without fetching the site; `app/atlas/live.py`
  reads saved index/detail captures into typed staging records (career, term,
  class number, section identity, raw evidence hash) without mapping identities
  to catalog codes, inferring equivalence, or writing the database. Validated
  captures publish through [term-scoped offerings](#term-scoped-offerings) and
  [Atlas-primary reconciliation](#atlas-primary-course-reconciliation). The
  College Catalog remains the baseline and the labelled fallback where Atlas
  evidence is absent. Captured term snapshots do not establish all-career or
  year-round coverage.
  Parser grammar evidence is a recorded set of real requisite statements with
  individual official URLs in
  `backend/tests/fixtures/emory_prerequisites_2026_2027.json`; uncertain cases
  retain mentions without requirement trees. Explicit transfer credit remains a
  condition, and Oxford `_OX` course IDs remain distinct. An explicit trailing
  `or equivalent transfer credit` is an alternative to the complete preceding
  course expression, including a conjunction; an explicit `and` retains the
  additional condition. The parser must not absorb unrelated permission wording
  into that condition; unsupported suffixes fail closed with their raw wording
  retained.
- **O1 (open, not blocking):** should visuals also draw prerequisite edges, or
  only similarity edges?

## Data model

```mermaid
erDiagram
    COLLECTIONS ||--o{ SOURCES : contains
    SOURCES ||--o{ LOCATORS : "indexed by"
    SOURCES ||--o{ CHUNKS : "chunked into"
    LOCATORS ||--o{ CHUNKS : spans
    CHUNKS ||--o{ CHUNK_EMBEDDINGS : "one per model"
    SOURCES ||--o{ COURSES : "atlas source"
    LOCATORS ||--|| COURSES : "one per course"
    COURSES ||--o{ PREREQ_MENTIONS : mentions
    COURSES ||--o{ PREREQ_NODES : "requirement tree"
    COLLECTIONS ||--o{ SIM_BUILDS : has
    SIM_BUILDS ||--o{ SIM_COURSES : has
    SIM_BUILDS ||--o{ SIM_CLUSTERS : contains
    SIM_CLUSTERS ||--o{ SIM_CLUSTER_MEMBERS : contains
    COLLECTIONS ||--o{ RETRIEVAL_TRACES : logs
    RETRIEVAL_TRACES ||--o{ TRACE_SEAMS : records
    RETRIEVAL_TRACES ||--o{ TRACE_CONTRIBUTIONS : records
```

`backend/app/db/baseline/032_schema.sql` defines the fresh-install schema
through checkpoint 032 (source quality/versioning, generation evidence, jobs,
profiles, artifacts, ownership, conversations, summaries, gaps, and program
requirements; later migrations drop what was cut), omitting obsolete create/drop and constraint-replacement steps.
The exact historical files `001`–`032` remain in `db/legacy_migrations/` for
existing databases and backups; their bytes and recorded names are preserved.
Fresh databases record checkpoint 032 under `032_schema.sql`; upgraded legacy
databases retain their historical rows. Both paths apply the append-only files
`033_*.sql` and higher in `db/migrations/`. Never edit an applied file or the
baseline. Missing files, history gaps, mixed histories, unknown versions, and
changed SQL are rejected before application; readiness requires a complete
canonical history for either path.

`python -m scripts.schema_baseline` builds both paths on disposable PostgreSQL
databases and compares columns, defaults, indexes, constraints, triggers, and
functions. It loads no models. Exact excerpt snapshots keep frozen locator and
content identities without a restrictive live-chunk foreign key; source
reindexing can make an active plan stale while preserving durable evidence.

### collections / sources

A collection is a container of sources (no owner, no memory). A source is one
ingested file. Its nullable `workspace_key` distinguishes shared operator-imported
material from private uploads. `file_hash` dedups re-uploads within the same
collection and ownership scope; private IDs use a UUID5 workspace namespace.
Raw bytes and artifact originals go through the storage seam in `app/storage/`
with backend-neutral object keys (`raw/<collection>/[private/<workspace-hash>/]
<sha256>`, `artifacts/originals/<workspace-hash>/<sha256>`); local is the
default backend and the only production adapter. Each write is recorded in
`storage_objects`, `artifacts.original_storage_key` carries the artifact key,
and legacy absolute paths in `sources.raw_path`/`artifacts.original_path` still
resolve so old backups restore. `scripts.backfill_storage` moves old rows onto
keys with a checksum check. `status` is `uploaded`, `parsed`, `chunked`,
`indexed`, or `failed` (with `error_message`). Current retrieval requires both `status='indexed'` and
`is_current=true`. Historical sources and chunks remain readable for stored
citations and immutable evidence snapshots.

An optional `origin_key` identifies an authoritative document across content
versions. A partial unique index permits one current version per collection,
ownership scope, and origin. Replacement extraction/embedding stages an inactive
source; publication locks the origin and claimed revision, replaces its index,
and switches current flags in one transaction. Failure keeps the last good
version current. Explicitly selected retired sources cannot enter new retrieval
or artifact publication. Atlas versions use `emory:course-atlas`; replacement
prepares the deterministic graph before atomically replacing course/graph rows.
Historical atlas sources/chunks survive durable artifact references.

### locators

The per-format table of contents of one source:
`(locator_id, source_id, ordinal, locator_type, label, start_char, end_char)`.
`locator_type` is a free string (`page`, `section`, `line_range`, `course`,
...), so new formats need no schema change. Citations render the label
("page 3", "ECON 101").

### chunks

The retrieval unit, token-bounded and inside one locator (D4).

```sql
CREATE TABLE chunks (
    chunk_id      uuid PRIMARY KEY,
    source_id     uuid NOT NULL REFERENCES sources ON DELETE CASCADE,
    locator_id    uuid NOT NULL REFERENCES locators ON DELETE CASCADE,
    chunk_index   int  NOT NULL,
    start_char    int  NOT NULL,
    end_char      int  NOT NULL,
    token_count   int  NOT NULL,
    text          text NOT NULL,
    search_vector tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    UNIQUE (source_id, chunk_index)
);
```

Text is normalized at extraction (BOM stripped, Unicode NFC, cp1252
fallback, NUL bytes removed), so re-ingesting identical bytes gives identical
chunks. Locator offsets and chunk text come from the same joined text, so
citations don't drift.

### chunk_embeddings

One row per chunk per model: `(chunk_id, model, dim, embedding vector)`, with
`CHECK (vector_dims(embedding) = dim)`. Vectors are L2-normalized and checked
(dimension, unit norm within 1e-3) before they are written. A chunk with no
row for the current model is dormant, not an error. Re-embedding under a new
model adds rows beside the old ones. Different models and dimensions must remain
isolated.

`searchable` is true only for vectors that search can return: chunks of an
indexed, current source that are not `search_hidden`. Triggers keep it in step
whenever a source is published, superseded, reactivated or fails, or a chunk is
hidden or shown, so no write path sets it by hand. The 768-dimension HNSW cosine
index is partial on `searchable` (migration 091). The nearest-neighbour step
takes its rows before the collection, workspace and scope filters, so an index
that held superseded or hidden rows let them use up those slots.

Each row also records `text_sha256`, a hash of the exact text it embedded
(heading prefix included). Ingest copies an existing vector for the same model
and text instead of running the model, and embeds a text that repeats within a
source only once. Only vectors from sources the ingesting owner can read count
(shared sources, or the same workspace). The source being re-indexed never
counts: re-indexing recomputes its vectors on purpose. Rows written before
migration 090 have no hash until their source is indexed again.

### courses / prereq_mentions / prereq_nodes

The prerequisite graph (D6). `courses` holds one row per course identity in a
collection, linked to its locator, with `requisites_raw` and a `parse_status`
of `none`, `parsed`, `ambiguous`, or `unparsed`. `prereq_mentions` holds every
code each course mentions, by kind (`prerequisite`, `corequisite`,
`recommended`); `target_course_id` is NULL when the course is not in the atlas.
`prereq_nodes` holds the requirement tree (`all`, `any`, `course`, `condition`)
only for `parsed` courses.

Two orthogonal fields carry a course's provenance and availability:

- `courses.authority` — `atlas` (an explicitly captured public Course Atlas
  record), `catalog` (the catalog baseline or a labelled catalog fallback),
  `admin_correction` (a reviewed manual correction to an existing identity) or
  `admin_created` (a course introduced by a reviewed admin action with no
  institutional evidence). Editing never produces `atlas`; a correction cannot
  acquire Atlas authority by being saved.
- `courses.lifecycle` — `current` or `retired`. A retired identity left the
  published catalog; it keeps its original source, locator, chunks, parsed
  evidence and citations, and is excluded from current catalog,
  prerequisite-seam, planning and similarity reads. A retired identity never
  satisfies another course's prerequisite; the dependent edge becomes an
  explicit unresolved dependency.

Current reads filter `lifecycle = 'current'`. Program requirements, admissions documents and career
references never rewrite a course requirement.

### sim_builds / sim_courses / sim_clusters / sim_cluster_members

One immutable department/topic hierarchy per build; at most one version-2 build
per collection is current. `sim_courses` stores clustering input vectors for the
build, not related-course scores. `sim_clusters` stores parent, level, label,
medoid, centroid, size, `kind`, and fixed `department_key`; it also snapshots the
representative's `medoid_code`/`medoid_title`. `sim_cluster_members` lists every
course under each cluster with its own `code`/`title` snapshot. Terminal course
leaves and unweighted containment links are derived from this hierarchy.
`sim_builds` records graph/config versions, department/nudge config hashes, and
the `content_hash` of the catalog revision it was built from.

A build owns its course identity: there is no foreign key from the graph
snapshots to the live `courses` rows, so deleting or retiring a catalog listing
never deletes a saved build, its members, or its vectors. The live course pointer
is informational and the medoid may dangle. A build is served as current only
while its `content_hash` matches the published atlas source; an atlas import
retires (does not delete) a build made from a different catalog, and the graph
stays unavailable until it is rebuilt.

> Schema history: migration 033 replaced the earlier global learned hierarchy
> and course similarity pairs with fixed department containers, removed
> `sim_edges`, and retired legacy builds from serving. Migration 034 removed the
> cascading course foreign keys and added the identity snapshots and catalog
> binding. Applied history stays immutable.

### retrieval_traces / trace_seams / trace_contributions

The audit record; see [Evidence chain](#evidence-chain). `kind` is `retrieval`,
or `research` for a research run's root trace.

### Program binding and source provenance

No model writes any of this.

**Program → source binding.** `programs` rows carry `source_id`,
`source_index_revision`, `source_sha256`, `origin_key`, `parsed_content_digest`
and `binding_status` (`bound | evidence_unresolved | unbound`).
`scripts.scrape_programs` records, for each parsed program, the exact-SHA manifest
identity of the catalog file it parsed (`source: {origin_key, content_sha256,
catalog_id, manifest_path}`). `import_programs` (`app/programs/binding.py`) binds
only through that identity: it requires a current, indexed, shared source with
exactly that origin key and file hash, never a title or filename match. It then
locates every requirement line (`program_item_evidence`) and header field
(`program_field_evidence`: title, degree, hours, courses required, department)
verbatim in the source's chunk text, after folding whitespace. A PDF-wrapped line
and its Markdown rendering differ only in line breaks. A line that occurs again
earlier is accepted only if it is unique in the program. Support may step over
the ≤2-character separator the chunker leaves between locator regions, never a
longer hole. Each row stores chunk-local span offsets and the SHA-256 of the exact
span. A line that cannot be located leaves the program `evidence_unresolved`; it
is a discovery lead, never a cited requirement. Lines with no letters or digits
(`------`) state nothing and need no support. Records without an identity stay
`unbound`; nothing is backfilled. Bindings are computed read-only. The
replacement (rows, bindings, evidence) then publishes in one transaction, which
share-locks each bound source at its exact revision and fails (`SourceChanged`)
if it was republished meanwhile.

Program imports update stable program identities and retire missing projections
using `programs.is_active`; publication does not delete rule releases or
reviews. Identical reimports preserve the active release pointer.
Changed source identity, parsed content or retirement clears incompatible
current pointers and archives the old published and pending releases. Historical
releases restrict parent deletion rather than cascading with a current
projection. Current discovery and research exclude retired programs.

Program semantics stay narrow. Mentioned codes include alternatives and
exclusions. `choose` is an explicit count on one raw line. A shared mention
(`app/advising/comparison.py`, kind `mention_overlap_only`) never means both
programs require the course, that credits count twice, or that the combination
is permitted.

**Source provenance.** `source_provenance` holds a verified classification
(`institutional_catalog | institutional_department | institutional_policy |
institutional_publication | career_reference`) with publisher, URL, edition,
geography, occupation id, and publication/acquisition dates.
`institutional_publication` covers official publications that fit no more
specific category: advising offices, professional-school admissions,
graduate/extended-degree programs, and partner institutions. Only verified
importers write provenance:
- an optional `provenance` object on an `--origin-manifest` entry, validated by
  `app/ingest/provenance.py` (unknown fields, untrusted categories, non-http(s)
  URLs and malformed dates are rejected before any setup);
- the atlas importer, which classifies the atlas as `institutional_catalog`.

It is written in the same transaction that publishes the indexed version, or
refreshed for unchanged bytes, and lives outside canonical document identity.
The upload API cannot set it. A source without a row reads as `user_supplied`
(workspace upload) or `unclassified` (shared, unverified). The corpus is never
blanket-promoted. The scraper classifies catalog sections (`institutional_catalog`,
policies as `institutional_policy`) and department pages
(`institutional_department`).

Publisher/institution/issuing unit, multiple document roles, and applicability
are independent facets. The row stores `title`, `institution`, `issuing_unit`,
`document_roles` (JSON array), `applicability` (dimension-to-label-array object
over school, program/pathway, track, cohort, admissions cycle, term/session, or
unknown), and `applicability_status` (`reviewed_default|historical|unknown`).
Roles and topic labels can expand without a new exclusive category. Official
authorship does not make every statement a binding rule; preserve the source's
requirements, recommendations, exceptions, qualifiers, and dates, and review
authenticity, currency, and applicability separately. The validator bounds
labels/dimensions and their combined UTF-8 metadata to 8 KiB and canonicalizes
label sets without inventing an applicability scope. Existing sources retain
unknown applicability. `is_current` identifies the latest published version of
an origin, not the applicability of its rules.

The planner directory and research document leads expose compact verified
publisher, role, edition, and applicability metadata; long discovery metadata is
explicitly marked incomplete, and exact document/program reads retain full
bounded metadata. Applicability is descriptive, not an automatic eligibility or
default corpus filter; the reviewed intake registry keeps historical/held
material out of the pilot. New documents use descriptive canonical names,
preserve original names/aliases, and keep stable origin keys independent of
names. `metadata_revision` increments on changed provenance and stays stable on
identical imports. The provenance upsert locks the owning source row,
synchronizing with research share locks. Directory format 2 includes metadata
revisions in its memo key. Research scope format 2 pins them; reads, evidence
acquisition, and publication lock content first and then re-read metadata,
rejecting changes with `ScopeChanged`. Old evidence snapshots retain their saved
labels and honest defaults for absent metadata. Active format-1 scopes cannot
publish verified metadata they never pinned and must restart. Discovery metadata
remains a lead, never evidence for a requirement.

## Ingest

```mermaid
flowchart LR
    F["file"] --> X["extract + normalize"] --> L["locators"] --> C["chunk (inside each locator)"]
    C --> E["embed, validate"] --> I["status = indexed"]
    A["atlas JSONL"] --> R["render one block per course"] --> X
    A --> P["requisites parser (no model)"] --> G["courses, mentions, trees"]
```

`ingest_file` never holds a transaction across extraction or embedding. A failed
first index marks the source `failed`; a failed replacement preserves the prior
`indexed` status and rows, with an actionable replacement error.

Private uploads bound extracted characters (`UPLOAD_MAX_EXTRACTED_CHARS`,
2,000,000), each tokenizer input (`UPLOAD_MAX_SEGMENT_CHARS`, 16,384), and emitted
chunks (`UPLOAD_MAX_CHUNKS`, 300). Embedding runs in bounded
`UPLOAD_EMBED_BATCH_SIZE` batches (64), and a cooperative deadline
(`UPLOAD_INDEX_TIMEOUT_SECONDS`, 60 seconds) is checked before tokenization,
between embedding batches, and before publication. Oversized embedder inputs are
rejected rather than silently truncated. Section headings are included in the
embedding input for continuation chunks without changing exact source text.
These failures use the same revision-fenced failed-index path. The deadline
still cannot interrupt one native embedding call already running; process-level
ingestion isolation and stale-upload recovery remain future work. Shared operator
imports retain their existing limits. Uploads with PDF magic require a PDF
filename; duplicate bytes retain their stable source ID and report the existing
filename in an upload-response warning when the name differs.

### Pipeline (`app/ingest/pipeline.py`)

`ingest_file(conn, *, collection_id, path, content_type, count_tokens,
embedder, embed_model, config, workspace_key=None, on_chunk_transaction=None,
force=False, expected_index_revision=None, origin_key=None) -> UUID`:

1. Hash raw bytes (sha256). An indexed source in the same ownership scope
   returns its stable ID unless `force=True`.
2. Store checksum-verified raw bytes through a unique atomic staging file.
   Private uploads use a hashed workspace subdirectory. Upsert the source while
   preserving any prior usable index; commit.
3. Atomically claim the next `index_revision`, optionally requiring the caller's
   expected revision. Commit before external work. A concurrent claim fences an
   older completion without clearing its previous index.
4. Extract, chunk, embed, and validate dimensions/unit norms outside a transaction.
   Exact embedding token counts include special tokens; overlength inputs fail
   before encoding instead of being silently clipped.
5. In one transaction lock and verify the claimed source revision, replace
   locators/chunks/vectors, run the atlas graph callback, store warnings, and mark
   indexed. Callback/publication failure rolls back the entire replacement.
   Failure status updates require the same claimed revision; stale failures
   cannot overwrite a newer attempt. Existing citation snapshots remain intact.

Each successful index also copies its chunk text into
`source_revision_evidence`, so a fetch by an exact older revision still returns
the stored text after a later reindex replaces the live chunks.

### Program and advising documents

Official program scraping emits canonical Markdown with stable catalog/department
provenance. Retrieval dates and transient signed download URLs live in sidecars,
so acquiring unchanged requirements again preserves hashes and UUID5 IDs.
The PDF splitter ends a program at the next program start or at a department
front-matter heading (`... Department`, or `Department of ...`), so an appendix
after the last program is never labelled as that program; department front
matter is emitted as its own correctly titled documents.

The generated `DATA_DIR/programs/ingest-manifest.json` binds each path to an origin
and exact SHA-256. Run `scripts.ingest --origin-manifest MANIFEST` with the
catalog/department files; the CLI excludes metadata sidecars and verifies all
declared paths/hashes before constructing providers or opening the database.
`scripts.scrape_programs --pdf PATH --source-url URL` prepares a supplied catalog
PDF through the same renderer and manifest writer without a network client,
department config, or department scraping. `DATA_DIR` selects the output root;
use a separate staging directory to review regenerated documents. Local
preparation does not ingest or establish program evidence bindings.

`scripts.prepare_advising_documents [--check]` validates the explicitly reviewed
`configs/advising_sources.toml` pilot registry against the unpacked original
hashes. It preserves PDFs and removes only the exact acquisition wrapper from
chosen Markdown captures. It writes canonical documents, an exact-SHA ingestion
manifest, and separate derivation lineage under ignored data staging.
Historical, held, alias, and unlisted inputs never enter that manifest. It is a
document-preparation path, not an archive handler or a filename classifier.

For old scraper versions, `scripts.reconcile_source_origins --collection NAME
--manifest MANIFEST` accepts explicit origin groups with `source_sha256s` and
`current_sha256`. Its default is a read-only dry run against an explicitly
configured database, without automatic migrations. `--apply` additionally
requires an explicit `--database-url`; rehearse on a separate database first. It
verifies stored raw hashes and indexed shared sources. Markdown retains exact
legacy-header checks. PDFs additionally require `provenance_by_sha256` with an
exact configured department URL and matching logical origin; configured
acquisition intent is not independent HTTP verification or academic
applicability. Per-hash verified metadata may be assigned in the same
transaction. Existing foreign origins or unlisted versions abort the operation;
source and provenance changes during verification also abort after row locking
and a fresh metadata read. No historical source/chunk/excerpt is deleted or
reindexed, and identical metadata retains its revision on repeat reconciliation.

### Extraction (`app/ingest/extract.py`)

`extract(raw, content_type, *, lines_per_locator=40) -> Extracted(text,
locators: list[LocatorSpan])`. `LocatorSpan` is `(locator_type, label,
start_char, end_char)`.

- `text/plain`: one `line_range` locator per `text_lines_per_locator` lines,
  label `"lines 1-40"`.
- `text/markdown`: `section` locators from ATX headings (`#`..`######`),
  label = heading text. Fenced code blocks (``` and ~~~) are masked before
  scanning so `#` inside code is not a heading; offsets must not shift. Text
  before the first heading, or a file with no headings, gets `line_range`
  locators instead. Never attribute preamble to a heading. Body-less headings
  merge with surrounding sections.
- `application/pdf` (pypdf): page texts joined with `"\n\n"`; one `page`
  locator per non-empty page, label `"page N"` (1-based). Spans are computed
  from **the same join** that builds the text. Mixed PDFs keep physical page
  identity and warn about textless pages and suspicious replacement characters.
  If every page is empty, raise `EmptyExtraction` ("no text layer; OCR is not
  supported").
- `application/x-course-atlas+jsonl`: rendered by the atlas importer (below).
- Other types raise `UnsupportedContentType`.

Post-condition (asserted in code, tested): locators sorted, disjoint, and
every non-whitespace character lies inside exactly one locator.

`app/ingest/normalize.py` (`decode_text`, `normalize_text`): decode honoring a
byte-order mark (UTF-8/16/32), else `utf-8-sig`, else `cp1252`; then `\r\n`/`\r`
-> `\n`, Unicode NFC, remove NUL, other C0 controls (except `\n` and `\t`), the
C1 block, soft hyphens, and zero-width/bidi characters. Same bytes always give
the same str.

### Chunking (`app/ingest/chunker.py`)

`chunk(text, locators, *, count_tokens, target_tokens, overlap_tokens) ->
list[ChunkSpan(locator_ordinal, start_char, end_char, token_count)]`.

- Each locator span is chunked independently (D4).
- Split into sentences with `(?<=[.!?])\s+` and blank lines; pack sentences
  until adding the next would exceed `target_tokens`.
- Overlap: the next chunk starts with the trailing sentences of the previous
  one whose total is at least `overlap_tokens` (or none if a single sentence
  exceeds it).
- A single sentence over `target_tokens` is hard-split on whitespace into
  pieces of at most `target_tokens`.
- Spans are char offsets into `text`; chunk text is `text[start:end].strip()`
  (store the stripped offsets). Empty chunks are dropped.
- `count_tokens` is injected. Production passes the **embedding model's
  tokenizer** (`AutoTokenizer.from_pretrained(settings.embedding_model_id)`)
  via a helper in `ingest/pipeline.py`; tests pass `whitespace_tokens`.

### The atlas

`data/atlas/*.jsonl`, one course per line:

```json
{"code": "ECON 101", "title": "Principles of Macroeconomics",
 "description": "...", "credits": "3", "requisites": "Prerequisite: MATH 111 or 112."}
```

`app/atlas/records.py`:

- `AtlasCourse` pydantic model (`code`, `title`, `description`,
  `credits: str | None`, `requisites: str | None`, `crosslisted: list[str]`),
  extra fields ignored. `crosslisted` carries the explicit cross-list codes
  only; a similar title never creates an identity.
- `normalize_code(s) -> str | None`: uppercase subject of 2-5 letters, one
  space, 3 digits plus optional letter (`"econ101"` -> `"ECON 101"`,
  `"ECON  101W"` -> `"ECON 101W"`); anything else -> `None`. Duplicate codes in
  one file raise. Cross-list entries are normalized the same way; invalid ones
  are dropped and a self-reference is removed.
- `canonical_code_map(courses) -> dict[str, str]`: union-find over the explicit
  cross-list relations. Every code maps to its group's anchor, the
  lexicographically smallest code in the group. Referenced aliases missing from
  this import stay in the union (dropping one listing cannot silently split a
  group) but never become their own course.
- `render_courses`: for each course in **code order**,
  `"{code}: {title}\n\n{description}\n\nRequisites: {requisites}"` (omit the
  requisites line when empty), courses separated by `"\n\n"`, one `course`
  locator per course with label = code. `crosslisted` is identity metadata and
  is never rendered into the searchable text.

`app/atlas/importer.py` `import_atlas(conn, *, collection_id, path, embedder,
embed_model, count_tokens, config, allow_course_removal=False) -> UUID`:

1. The atlas file is a versioned source under the atlas origin. A replacement
   is staged and embedded while the previous published source remains current.
   The importer rejects an empty atlas and, by default, rejects a snapshot that
   omits any existing current course code. A reviewed complete snapshot may opt
   in to removals with `allow_course_removal=True` (CLI
   `--allow-course-removal`). Removed codes are not deleted: they move to
   `lifecycle='retired'`, retaining their source, locator, chunks and parsed
   evidence. A retired code that returns to a later published snapshot becomes
   `current` again under the same content-addressed `course_id`. The course set
   is checked again under the serialized publication transaction, so a
   concurrent replacement cannot bypass the guard.
2. The rendered text is chunked and embedded through the normal pipeline.
3. In the same publication transaction as locators/chunks: insert `courses`
   (`locator_id` = that course's locator, `canonical_code` = the course's
   cross-list group anchor), run `parse_requisites` on the structured
   `requisites` field. If empty, use the exact description text from an explicit
   prerequisite/corequisite label through its end; preserve all later conditions
   and prose so the parser can reject unsupported text. Insert mentions and,
   only for fully parsed records, tree nodes
   (`node_id = uuid5(course_id, f"{kind}:{path}")` where `path` is the node's
   position path like `"0.1"`), then resolve `target_course_id` for all
   mentions in one UPDATE. Program requirement mentions are re-linked to the
   newly published course rows. The topic build is retired in the same
   transaction, so a failure before commit preserves the old source and current
   topic build together.
4. An unchanged indexed atlas still refreshes old parser metadata. A
   `PARSER_VERSION` change uses a locked, byte-identical current source and an
   atomic update; it preserves source, chunk, locator, vector, and department
   topic identities, and advances the source revision to invalidate queued jobs
   using old facts. A canonical-code change is not a parser fact: it updates
   `canonical_code` without advancing the parser revision or forcing a topic
   rebuild.

**Cross-listed identity (migration 035):** `courses.canonical_code` is the
course's cross-list group anchor. Retrieval reads it through the citation-detail
query and fusion treats two chunks with the same non-null `canonical_code` as one
course, deduplicating before the embedding quota and context budget so an alias
cannot displace a distinct course. A cited cross-listed course is labelled by all
of its official codes (`"AAS 325 / REL 325"`). Courses without an explicit
relation keep their own code as the anchor.

**Campus equivalence (migration 079):** an Oxford course is the other campus's
offering of a course. `MATH 112` is "Calculus II" in Atlanta and `MATH_OX 112`
is "Calculus II" at Oxford: a student who took one has taken the other, and a
requirement that names either accepts either.

`course_campus_equivalents` states the relation, one row per pair, with the
basis on which it was established. Both bases are the Atlas's own statements,
never an inference:

- `catalog_requirement` — a requirement offers an Atlanta course and an Oxford
  course with the same course number in one alternative list. This is how
  Emory states it: `"BIOL 142 or BIOL_OX 142 or BIOL_OX 142Q or BIOL 240"`.
  A code whose number carries a topic suffix the Atlanta course does not
  carry is that course's variant, so `BIOL_OX 142Q` is BIOL 142. A code whose
  own number is an Atlanta course's number exactly is that course: `MATH_OX
  112Z` is MATH 112Z, not a variant of MATH 112.
- `course_record` — two records with the same course number and compatible
  titles are the same course at the two campuses. The title is required,
  because the number alone proves nothing: `PE_OX 101` is "Weight
  Training/Conditioning" and `PE 101` is "Personal Health". The campuses
  abbreviate each other's titles (`Concepts And Methods in Biol Anth` and
  `Concepts & Methods in Biological Anthropology`), so one title's content
  words must be contained in the other's, and the titles must open with the
  same word.

The relation is deliberately not `courses.canonical_code`. That column is the
retrieval deduplication key, and an Atlanta/Oxford pair sharing it would
delete one campus's passage from the candidate set, relabel the survivor, blind
the answer's course-identity check to the difference between the campuses, and
leave the research search unable to open the Oxford record at all. Here the
Oxford code may name a course the master has no row for, which is the point:
the catalog names it and the master does not carry it. `prereq_mentions` and
`program_course_mentions` resolve such a mention to the Atlanta course it
stands for, keeping their own text code, and the prerequisite graph traverses
either campus's code to the same course.

The traversal expands the edge's codes before the join, with a lateral that
yields the edge's own code and its counterpart. A correlated subquery in the
join condition is correct but blocks the index on `courses.code` and made the
prerequisite seam eighty times slower; the lateral keeps the index and costs
about half a millisecond per course.

**Campus, schools, topics and lab pairings (migration 078):**

- `courses.campus` (`atlanta` | `oxford`) is generated from the `_OX` subject
  suffix. The equivalence between the campuses is stored separately, in
  migration 079, because it is a statement about satisfying a requirement
  and not about a course's identity.
- `course_schools` holds the Atlas career a course is offered under, verbatim
  (`source = atlas_offering`, with its term), or `Emory College` for a reconciled
  catalog fallback (`source = college_catalog`). Legacy unlabelled catalog
  imports get no school.
- `course_topic_offerings` holds one row per topic per term. A topics course is
  one identity; its title is the base the Atlas offerings share, cut at a `": "`
  boundary, or the catalog course title when that prefixes the Atlas title.
  Topics without a shared base fail preparation rather than guess.
- `course_lab_pairings` is a view: a lab (`X 123L`) pairs with its lecture
  (`X 123`) only where either one's parsed mentions name the other as a
  corequisite. Same-number codes alone never pair; `list_unpaired_labs` lists the
  remainder for parser or curator review.

`_write_courses` writes schools and topics with the courses, so reparse and
publication keep them in step. It writes in batches — one statement per table
however many courses change — and the import then refreshes the graph tables'
planner statistics, since a bulk rewrite outruns autovacuum and the
prerequisite seams otherwise plan against stale row counts.

`python -m scripts.import_atlas --collection NAME FILE` also prints every
`ambiguous`/`unparsed` course with its raw text so a human can fix the parser.
A replacement that removes current course codes requires
`--allow-course-removal` after snapshot completeness is reviewed.

Coverage gaps (codes that resolve to no course, unsupported phrasings,
self-references) are parser and data-coverage work, not evidence that a course
is invalid. An absent College master row is a coverage gap; Oxford identities
are preserved with their campus suffix. The acceptance sweep in
[audit/db-data-review.md](audit/db-data-review.md) is the regression gate for
parser fixes, and no model may edit the graph to satisfy it.

### Term-scoped offerings

Live Atlas offerings (migration 070) are a separate evidence lane from the
master course records and the parsed prerequisite graph. `app/atlas/offerings.py`
accepts the latest captured index for a career and term and requires exact
detail captures for every visible result link. Details attach to that index by
exact result identity, which survives cursor shifts; each original cursor
remains acquisition metadata. Atlas's announced course count is a lower bound,
because group cards and their child links can make the visible link count
higher. Staging checks cursor, raw course code, class number, and the result's
group, matched identity, and source-database metadata. Empty indexes and missing
or mismatched details fail closed. Known placeholder rows are retained as held
structured records and excluded from searchable Markdown and ordinary snapshot
reads; a snapshot containing only held placeholders cannot publish as ordinary
advising evidence. Raw displayed course codes remain exact; no suffix or
cross-list equivalence is inferred. A group card stays one offering row with a
null class number, its section identities nested metadata.

`scripts.ingest_offerings` validates by default; explicit `--publish` writes a
deterministic Markdown source under `data/atlas/offerings/` and sends it through
normal source indexing, with an origin scoped by exact career and term. The
snapshot header and per-result metadata are stored in the same
source-publication transaction as its chunks and embeddings. Distinct raw
capture sets for the same canonical source append under a capture-set hash;
repeat ingests cannot replace earlier acquisition evidence. The structured
reader defaults to the newest capture set, can pin an exact set hash, and is
pinned to the source ID, source revision and collection ID; workspace-private
sources are excluded from this institutional lane. Historical indexed snapshots
can be read only by exact source ID and index revision; the reader returns the
source's current flag and performs no global discovery.

Capture timestamps and canonical capture-envelope SHA-256 hashes are acquisition
metadata kept with the header and each raw result alongside the parser's HTML
evidence hashes. They do not enter canonical Markdown identity, so identical
facts keep stable source IDs across recaptures. Searchable Markdown contains
course facts and concise section scope; class cards expose only their own CRN's
section scope, while group cards retain all child-section scope. Raw identity,
cursor, notices, section payloads, and capture proofs remain in the structured
snapshot. The selected original capture envelopes are written as canonical JSON
under `data/raw/atlas-captures/<sha256>.json`; the database stores
source/capture-set/hash/path references, and the checksummed backup includes
these files and rewrites their pointers on restore.

Offering publication alone never populates `courses`, prerequisite
mentions/trees, or the department topic graph; verified reconciliation is the
separate path below. Publishing a snapshot does not establish that all careers
or all Atlas offerings have been captured.

### Atlas-primary course reconciliation

`app/atlas/authority.py` deterministically prepares one exact term's
authoritative course records from validated, eligible offering snapshots (see
A3). Exact displayed identities from every captured career, including Oxford,
enter the same course dataset. Oxford campus markers, writing suffixes, short
course numbers, four-digit health-science numbers and longer program suffixes
remain intact. No equivalence or prerequisite is inferred from a title, matching
number, campus relationship, or plausibility.

Atlas title, description, credits and registration restrictions replace matching
catalog fields. A missing restriction field uses only an explicitly labelled
requisite description tail, never the entire description. Notes and raw capture
proofs are retained separately; structured restrictions control prerequisite
parsing. Different section rules retain all variants and fail closed instead of
choosing a section or majority. Courses absent from the captured term remain
explicitly labelled catalog fallbacks, so term-limited or historical records are
not presented as current verified Atlas rules. `prepare_courses_across_terms`
repeats this for every captured term, so each course takes its newest Atlas record.
Once at least four terms were checked, a catalog course none of them shows is
`retired`: it keeps its row and stays readable by name, and retrieval drops its
chunks unless the query names it.

`scripts.reconcile_atlas` writes a separate canonical JSONL atomically, without
overwriting the catalog input. Validation/build is the default; `--publish` uses
`import_authoritative_atlas`. That trusted importer verifies the complete Atlas
record set and each field against deterministic preparation and the exact indexed
offering evidence in the same collection, rechecks the pins in the publication
transaction, then builds the graph with the ordinary deterministic parser. The
existing course-source origin is replaced atomically, so current retrieval uses
the new authority while immutable prior sources/chunks remain available for
historical citations. Course IDs remain content-addressed by collection and code.
A plain catalog import cannot replace an Atlas-primary source. Only conflict
holds backed by the same incoming course's exact capture are released in that
publication transaction. Topic builds are retired on replacement and rebuilt
against the published vectors. Canonical per-course metadata retains authority,
term, careers, capture-set/hash proofs, and section notes; citable text visibly
labels Atlas authority and catalog fallbacks. Term snapshots alone do not
establish a complete academic-year schedule.

**Requirement conflict holds (migration 071)** are explicit curator decisions
keyed by the exact indexed master source and course code. Applying a hold
requires the exact current master file hash and a course present in that source;
the record retains the conflict reason and a SHA-256/local pointer to the
captured offering evidence. It may also pin an indexed offering source revision
and capture-set hash; the capture digest must belong to that exact set. Saved
evidence is checksum-verified and copied to `DATA_DIR/raw/holds/<sha256>` before
its absolute path is persisted, so backups include it. The
`scripts.requirement_hold --release HOLD_ID` command records a curator's
disposition through `--reason`, with the
same source, course, and master-hash checks as applying a hold. The advising
snapshot keeps the cited master text visible, marks the requirements incomplete
and ambiguous, and omits the parser tree from verified requirements and sequence
planning. Automatic retrieval removes active held-master chunks from the
generation context after fusion across all seams and adds a trace warning (or a
review-pending refusal if no other evidence remains). Direct source reads and
historical citations remain available for review. The prerequisite seam also
skips graph adjacency through the held course. A hold never edits prerequisite
mentions or nodes. A curator releases it against the same source, course, and
master hash with a recorded review note; a different master source or hash
requires its own review.

### Course maintenance

Admin course maintenance (`admin/course_maintenance.py`, migration 073, the
Courses surface of the Admin bundle) is a versioned, reviewable publication,
not a mutable row edit:

1. A change is recorded in `course_changes` with actor, reason, expected admin revision, base
   authority, the observed original values and the proposed values. A draft is
   not active.
2. Preview renders the changed fields, the deterministically parsed
   prerequisite text, unresolved wording, program references and the derived
   artifacts that publication will invalidate.
3. Publication applies in one transaction: it replaces the course values,
   re-runs the deterministic requisites parser, replaces mentions and nodes,
   re-resolves mention targets, unresolves dependents of a retired course,
   retires the collection's current topic build, advances
   `courses.admin_revision`, and writes the audit record. A failed parse still
   publishes the raw wording with `parse_status` `unparsed`/`ambiguous` and
   writes no invented edges.
4. `admin_revision` is optimistic concurrency. A change whose expected revision
   is stale is rejected, not merged.
5. A later Atlas or catalog import does not overwrite an admin-controlled
   identity (`admin_correction`/`admin_created`) and does not resurrect an
   admin-retired course. When the incoming baseline differs from the evidence
   the correction was based on, a `conflicted` change is queued for review and
   the published correction stays active.
6. Retirement and restoration are themselves changes. Restoration is a reviewed
   publication with a preview of the identities that will become current.

## Retrieval seams

### Keyword

Full-text OR-match over chunk text (`tsvector`, `ts_rank_cd`). Query text is
tokenized to `[a-z0-9]+` before it reaches `to_tsquery`, so hostile input
can't build an expression. Explicit course-shaped queries also contribute their
literal subject and number tokens, preserving Oxford markers and suffixes;
compact `CS171` can therefore find `CS 171` without creating an alias. Exact
Markdown course headings receive a bounded ranking preference over repeated
term boilerplate and body-text references to the course; term/year phrases do
not. It has zero model dependency and is the baseline every other seam must beat.

`app/retrieval/seams/keyword.py` `keyword_seam(conn, collection_id, query,
config) -> SeamResult`:

- Tokenize in Python: lowercase, `re.findall(r"[a-z0-9]+", ...)`, drop tokens
  shorter than `min_token_len`, dedupe in order, and remove the explicit
  conversational scaffold vocabulary in `QUERY_SCAFFOLD` (for example,
  "recommend", "courses", and "catalog"), so repeated general policy prose does
  not outweigh a requested subject. Numeric references and course codes remain
  searchable, and exact numeric references distinguish Table 2.2 from Table
  12.2. **Only these tokens reach SQL**, so `f(x) = x^2`, `a <-> b`, `!`, `:*`
  cannot break the query.
- OR semantics: build `"tok1 | tok2 | ..."` and pass it as a parameter to
  `to_tsquery('english', %(q)s)`.
- S/U queries also search the fixed `satisfactory/unsatisfactory` compound
  PostgreSQL indexes, and numeric references retain `+` (for example, 4+1).
  Phrase matches in locator names, filenames and verified titles, plus an
  explicitly requested checklist role, supply bounded discovery preferences.
  An exact program-title phrase additionally selects its actual field/item
  evidence chunks, only from its bound current source revision. This is raw
  source retrieval, not publication of parsed requirements as verified rules.
  The program-title lateral is skipped unless the question names a program,
  degree, major/minor, checklist, concentration, or track.
- Title-match counts are computed once per candidate source/locator in a
  materialized CTE, not once per chunk.
- Score `ts_rank_cd(search_vector, query)`.
- Filter: source in collection **and `sources.status = 'indexed'`**.
- Order: `score DESC, source_id, chunk_index`; `LIMIT %(limit)s`.
- No tokens -> `state='dormant'`, reason `"no searchable terms"`.
- Disabled in config -> `state='disabled'`, no query run.

### Embeddings

An embedding model maps text to a unit vector, so cosine similarity is a dot
product. The caller embeds the query once before the seam, on an idle
connection, so a remote embedder call never runs inside a database transaction;
an embedder failure fails only this seam. The seam receives the vector (from
`embedder.embed_query`), not an embedder, and runs only its vector SQL:

```sql
SELECT c.chunk_id, c.source_id, c.chunk_index,
       -(e.embedding <#> %(q)s) AS dot
FROM chunk_embeddings e
JOIN chunks c  ON c.chunk_id = e.chunk_id
JOIN sources s ON s.source_id = c.source_id
WHERE e.model = %(model)s
  AND e.dim = %(dim)s
  AND s.collection_id = %(collection_id)s
  AND s.status = 'indexed'
ORDER BY dot DESC, c.source_id, c.chunk_index
LIMIT %(limit)s;
```

`dim` is `len(query_vec)`; rows of another dimension are excluded, never
truncated. `min_similarity` is a floor: chunks below it are dropped in SQL
(a cosine in [-1, 1] over unit vectors). No rows for the model, or none above
the floor -> `state='dormant'`. The model and dimension filters keep vectors
from different models apart; the ordering is fully deterministic. When a
grounded seam (keyword or prerequisite) also matched, at most
`seams.embed.only_quota` chunks found *only* by embeddings survive, so semantic
expansion can't crowd out grounded hits. With no grounded match the quota does
not apply.

Kill switch: if retrieval without embeddings matches or beats retrieval with
them on the eval set, set `seams.embed.enabled = false`.

Retrieval records wall times by stage in `trace.timings` (`keyword_ms`,
`embed_query_ms`, `embed_ms`, `prereq_ms`, `details_ms`, `fusion_ms`,
`total_ms`, `trace_write_ms`; planned searches add `planned_ms`). These are
diagnostic only. Trace row inserts are pipelined; the trace is still exactly
one row per `retrieve()` call. `GraniteEmbedder` keeps a bounded per-instance
query-vector cache (128 entries) for repeated questions; document vectors are
never cached there, and the cache dies with the process. With
`EMBEDDER_WARMUP_ON_STARTUP=true`, the app loads the embedding model in a
daemon thread at construction so the first real query does not pay the cold
model-load cost; the default is off because it trades startup memory for that
latency.

### Prerequisite graph

Course codes in the query (`MATH 111`, `MATH 111 or 112`) are looked up in
`app/retrieval/seams/prereq.py`. Codes are found with a regex over
`[A-Za-z]{2,5}\s?\d{3}[A-Za-z]?`, plus subject carry-forward as in the
parser. The seam returns, per `seams.prereq.directions`:

- `self`: the course's own chunks, score 1.0;
- `upstream`: chunks of the courses it requires, score `decay` (0.8);
- `downstream`: chunks of the courses it unlocks, score `decay`; only for a
  reverse-intent question ("unlock", "opens", "what can I take after", "which
  courses require"). Ordinary forward prerequisite questions keep self/upstream
  only. Reverse-intent retrieval raises the citation budget to 12 so the
  downstream course rows are not displaced by program prose.

Neighbor expansion uses only course references in successfully parsed
prerequisite/corequisite trees. Mention rows from ambiguous or unparsed text and
courses with an active conflict hold do not create graph neighbors. Neighbor
chunks are retrieval candidates for the original request, not standalone claims
that their course is unconditionally required: the returned source text
preserves catalog alternatives, conditions, and exclusions (`A or B` is not
asserted as `A and B`). The queried course's own chunks remain available through
`self`, including when its requisite text did not parse. Only `indexed` sources
are eligible. Order `raw_score DESC, source_id, chunk_index`.

#### The parser (`app/atlas/requisites.py`)

Pure functions over fixed rules; no model. `PARSER_VERSION` identifies the
grammar. It splits by label (`Prerequisite:`, `Corequisite:`, `Recommended:`);
collects every code, carrying the subject forward (`MATH 111, 112, or 115`);
strips grade qualifiers; maps a fixed allowlist of conditions (`permission of
instructor`, `or equivalent`, `junior standing`, ...); then parses
`and`/`or`/`,`/`/` with parentheses. A fixed list in the module drives this
(not config, not a model).

Grammar: `expr := term (op term)*`, `term := CODE | CONDITION | '(' expr ')'`,
`op := and | or | , | /` where `/` means `or`.

- All operators at one paren level the same -> that group is `AllOf` or
  `AnyOf`.
- A comma list takes the operator of its final conjunction (`"A, B, and C"` ->
  `AllOf`); a comma list with no conjunction is ambiguous.
- **Mixed `and`/`or` at the same level without parentheses -> the whole course
  gets `status="ambiguous"`** and no tree. Never pick a precedence.
- Single item -> just that item (no wrapper).
- Any `leftover` -> `status="unparsed"` (mentions kept, no tree); any ambiguous
  segment -> `ambiguous` (mentions kept, no tree); otherwise `parsed`.
- Empty / whitespace / None -> `status="none"`.

A requisite the parser gets wrong is fixed in the parser or by hand, never by
a model.

Required parser test table (`tests/test_requisites.py`), exact outputs:

| Input | Status | Tree (prerequisite) | Mentions |
| --- | --- | --- | --- |
| `None` | none | – | – |
| `"Prerequisite: ECON 101."` | parsed | `CourseRef(ECON 101)` | ECON 101 |
| `"MATH 111 or 112"` | parsed | `AnyOf(MATH 111, MATH 112)` | MATH 111, MATH 112 |
| `"ECON 101 and MATH 111"` | parsed | `AllOf(...)` | both |
| `"ECON 101, ECON 112, and MATH 111"` | parsed | `AllOf(3)` | three |
| `"ECON 101, ECON 112"` | ambiguous | – | both |
| `"ECON 101 and MATH 111 or MATH 112"` | ambiguous | – | three |
| `"ECON 101 and (MATH 111 or MATH 112)"` | parsed | `AllOf(ECON 101, AnyOf(MATH 111, MATH 112))` | three |
| `"ECON 101 with a grade of C or better"` | parsed | `CourseRef(ECON 101)` | ECON 101 |
| `"ECON 101 or permission of instructor"` | parsed | `AnyOf(ECON 101, Condition(permission of instructor))` | ECON 101 |
| `"ECON 101 or equivalent"` | parsed | `AnyOf(ECON 101, Condition(equivalent))` | ECON 101 |
| `"Prerequisite: ECON 101. Corequisite: MATH 211."` | parsed | prereq `ECON 101`; coreq `MATH 211` | one per kind |
| `"ECON 101 and a love of graphs"` | unparsed | – | ECON 101 |
| `"MATH 111/112"` | parsed | `AnyOf(MATH 111, MATH 112)` | both |

#### Enforcement test

`tests/test_no_llm_in_prereq.py`: walk every `.py` under `app/atlas/` plus
`app/retrieval/seams/prereq.py`; fail if any contains `app.llm`,
`get_provider`, `transformers`, or `sentence_transformers`.

## Fusion

```mermaid
flowchart LR
    Q["query"] --> K["keyword"]
    Q --> E["embeddings"]
    Q --> P["prerequisite graph"]
    K --> F["normalize -> union (max) -> embed-only quota -> allocate across sources"]
    E --> F
    P --> F
    F --> C["cited chunks with locators"]
```

`app/retrieval/fusion.py` `fuse(results, cited_set_size, embed_only_quota,
min_score=0.0, chunk_texts=None, canonical_keys=None) ->
list[FusedChunk]`. Pure, no DB. `FusedChunk` carries `chunk_id, source_id,
chunk_index, seams, normalized_score, source_slot, rank`.

1. **Normalize per seam, higher is better.** Embedding scores are min-max
   normalized per query to [0, 1] (all-equal scores become 1.0). Keyword scores
   min-max the same way, except a set whose best raw score is below 0.05 keeps
   those absolute scores so `fusion.min_score` can drop it. A single keyword
   hit has no competitor and becomes 1.0, so one exact term stays citable. The
   keyword seam folds lexical rank into [0, 1) and places a longer topical
   token in [1, 2), so repeated shorter generic words ("work", "first") cannot
   sort above it. The prerequisite seam's scores are already fixed values in
   (0, 1] and are used as-is; min-max would turn every prerequisite into 0.
2. **Union, max not sum.** A chunk found by several seams keeps every seam in
   its provenance and the highest normalized score. Agreement is recorded,
   never added.
3. **Filter and deduplicate:** drop scores below `fusion.min_score` (the
   relevance floor; `0` disables it) and, when `fusion.dedupe` is on, collapse
   identical stripped passage text before allocating either quota or context
   slots. When `canonical_keys` is supplied, chunks sharing a non-null canonical
   key (officially cross-listed aliases) also collapse here, before the
   embedding quota. Keep the strongest actual chunk identity; a tied grounded
   chunk wins over an embedding-only duplicate. Do not merge another chunk's
   provenance.
4. **Embed-only quota:** if a grounded candidate (`keyword`, `prereq`) survives,
   keep at most `embed_only_quota` chunks whose only seam is `embed` (the best
   ones). If no grounded seam matched, no quota.
5. **Allocate across sources with a soft cap.** Each source's weight is its
   best score. First reserve exact named-program field/item evidence, bounded
   by `cited_set_size`, so diversity cannot strand its continuation chunks.
   Apply the ordinary allocation to the remaining slots: select one best passage from each source in descending
   weight order, up to `cited_set_size`. When every source fits, remaining
   slots go to the strongest remaining passages globally. Under a tight budget,
   a stronger sibling from a represented source may replace the weakest
   selected passage only when its score is strictly higher; equal scores keep
   diversity. A displaced source contributes no further siblings.
   `source_slot` is the 1-based order of the source by weight; deterministic
   ties use source ID, chunk index, chunk ID.
6. Final order: `normalized_score DESC, source_id, chunk_index`; `rank` 1..n,
   contiguous over the emitted list. Citation attachment retains a defensive
   duplicate check.

The embedding seam's raw cosine floor is not a calibrated abstention boundary:
an unrelated query can exceed it, so abstention quality is measured on the eval
set, not assumed from the floor.

### `retrieve()` (`app/retrieval/retrieve.py`)

`retrieve(conn, *, collection_id, query, embedder, embed_model, config) ->
Retrieved | Refusal`:

- Embed the query before the first SQL read, on an idle connection, then run
  each enabled seam inside its own savepoint; a seam that raises becomes
  `state='failed'` with the error as `reason`, and a PostgreSQL statement error
  rolls back only that seam, so the other seams, the chunk-detail read, and the
  trace still complete on the same connection.
- Fuse. **Contract check:** every fused chunk has a locator (join it) and at
  least one seam, and its source is `indexed`; a violation raises
  `ContractViolation` (it is a bug, not a data condition).
- Zero fused chunks -> `Refusal(reason="no relevant material found", trace)`.
  The model is never called by this module.
- `Retrieved(chunks: list[CitedChunk(chunk_id, source_name, locator_label,
  text, ...)], trace)`.

A NULL `workspace_key` parameter in the keyword, embedding, and citation-detail
queries means shared sources only, matching the source-fence listing. It never
disables the private-workspace fence, so an evaluation or script without a
workspace cannot pull another workspace's private chunks into official results.

## Similarity graph

The graph is **department -> learned topic subgroups -> individual courses**.
Its purpose is to help an unsure student explore what to take for an interest
or career goal. It is not a related-course network.

Three independent responsibilities:

- **Semantic retrieval:** top-k chunks from course descriptions and official
  program/advising documents give the LLM grounded evidence and citations.
  `chunk_embeddings` remains a retrieval index, not a course relationship graph.
- **Topic exploration:** fixed departments contain learned topic groups. Query
  similarity to department/topic centroids selects whole groups of courses.
  Scores express relevance, not calibrated career-success probabilities.
- **Course sequencing:** the deterministic atlas prerequisite graph records
  required relationships and AND/OR conditions. Topic relevance cannot create
  prerequisites or guarantee an exact sequence. Unparsed requirements and
  offering/degree constraints still need explicit evidence and validation.

Built offline by `scripts/build_simgraph.py` after atlas ingestion. Department
membership comes from `configs/departments.toml`, with the fixed subject fallback
in A2; the build records that config's hash. The catalog root (level 0) is an
internal container. Its children (level 1) are fixed departments. Only levels 2+
are learned topics. A single-course department is valid.

A course vector is the normalized mean of its current indexed chunks for one
embedding model. Agglomerative clustering runs separately per department using
`linkage` and decreasing `level_cut_distances`. Distances are transient inputs;
no pair scores are stored. A redundant topic with the same members as its parent
is folded into that parent. Topic labels use the medoid course title and subject;
no model names topics. Clusters store centroid, medoid, size, kind and department
key; subtree membership is explicit. Each course is a leaf under its deepest
cluster. Containment links have no similarity weights.

**Nudges** (`configs/simgraph_nudges.toml`) remain human-written. `together` and
`apart` operate only within one department. Cross-department together nudges are
ignored with a warning, and cross-department apart constraints are already
satisfied. Label nudges apply only to learned topic levels, never department
membership or labels. Unknown/conflicting nudges produce warnings.

**Build safety:** compute before writing, then publish all rows atomically and
make the new build current last. A failure retains the last valid build.
Retired version-1 builds keep their metadata and hierarchy for provenance;
original backups retain the obsolete pair data.

**Recommendations** (`app/simgraph/walk.py`): select department branches whose
centroids are within `walk_top_margin` of the best and exceed
`walk_min_similarity`; choose the highest-scoring eligible department/topic
subtree inside each selected department. Inspect all descendants so a mixed
parent centroid cannot hide a more relevant deeper topic. Eligibility uses
`walk_min_subtree` (default 1 so singleton topics remain discoverable); score
ties prefer the broader node. The path includes intervening topic ancestors.
Return every course in the chosen subtree in course-code order; the top-k used
to retrieve evidence never truncates a topic group. The API shape
(`clusterId`, `path`, `courses`) is fixed, and paths start with the fixed
department label.

The cut distances are versioned config, not a topic-quality guarantee; real goal
queries, cluster coherence, abstention, and human review are the acceptance work.

## Harness

### Provider seam

The model seams provide typed generation requests/results, usage provenance,
finish reasons, tool calls and streaming. HF local, OpenAI, Anthropic, Gemini, and
explicitly configured OpenAI-compatible adapters exist; installed-SDK tests use
fake transports. Provider, model name, and settings are env config.
Concrete providers are imported only in their `factory.py`; no SDK objects leak
past the module. The atlas parser and the prerequisite seam import no provider.

### Experimentation layer

Local development and eval runs use a small open model (default
`openbmb/MiniCPM-2B-128k`, Apache-2.0) loaded via Hugging Face transformers,
behind the provider seam. Weights download on first use; the only install is
pip. Local runs validate the pipeline, not model quality: chunking, fusion,
citations, and refusals must behave correctly regardless of model strength.

Config: `HF_MODEL_ID`, `HF_MAX_CONTEXT` (default 4096, deliberately far
below the model's 128k), `HF_MAX_NEW_TOKENS`, and `HF_STOP_TOKEN_STRINGS`.
The stop setting is a JSON array of up to eight unique exact tokenizer tokens,
each nonempty and at most 128 characters. When omitted, the default MiniCPM
uses `<|im_end|>`; other local models have no added stops. Explicit `[]` disables
the additions while preserving the model's native EOS tokens. Configured tokens
must resolve exactly in the vocabulary before generation. Synchronous and streamed
generation use the same deduplicated EOS set; a terminator at the output cap is
reported as `stop`, and counted in completion usage. A profile/factory model
override resets model-specific additions when the model changes, preserving them
when it stays the same. Generation is greedy so eval runs are reproducible.

### Evidence chain

```mermaid
erDiagram
    RETRIEVAL_TRACES ||--o{ TRACE_SEAMS : records
    RETRIEVAL_TRACES ||--o{ TRACE_CONTRIBUTIONS : records
    RETRIEVAL_TRACES ||--o{ RESPONSES : produces
    RESPONSES ||--o{ CITATIONS : snapshots
    RETRIEVAL_TRACES ||--o{ MODEL_CALLS : records
    OPERATIONS ||--o{ OPERATION_CALLS : budgets
    OPERATIONS ||--o{ MODEL_CALLS : accounts
    OPERATIONS ||--o{ TOOL_EXECUTIONS : deduplicates
```

- `retrieval_traces`: query, normalized query, config version, embedding
  model, refused flag, the requesting `workspace_key` where one exists
  (migration 069), and per-stage wall times in `timings` (migration 077).
  Timings are diagnostic metadata, never evidence. Owner deletion removes
  attributed traces and the legacy traces still reachable through saved turn
  evidence.
- `trace_seams`: every seam on every query, including disabled ones, with
  its state (`active`, `dormant`, `disabled`, `failed`), reason, and
  candidate count.
- `trace_contributions`: each cited chunk with its seams, normalized score,
  source slot, and rank. `chunk_id` has no foreign key, so a trace survives
  re-ingestion.
- `model_calls`: each completed or failed generation attempt, with measured,
  estimated, or unknown usage explicitly distinguished.
- `responses`: answers, refusals, and failures with immutable full numbered
  context snapshots and prompt version.
- `citations`: only references actually used by a validated answer, with source,
  locator, and passage snapshots independent of mutable indexed chunks. The
  complete numbered context is persisted separately from this subset; refusals
  carry no claimed supporting citations.
- `claims`: citation-bearing paragraph review units stored with candidate
  context numbers and `review_status=unreviewed`. A unit may contain several
  assertions; it is not an atomic, verified claim.

The API persists answer evidence before returning it. An admin replays a
trace to see which seam surfaced each cited chunk and how it scored. Every
`retrieve()` call writes exactly one trace, refusals included. Citation syntax
and stored snapshots are structural evidence; they do not prove that a passage
semantically supports its claim.

### Config

`backend/configs/retrieval.toml` is versioned; unknown keys are errors.
`app/retrieval/config.py` loads it into frozen dataclasses and enforces the
D5 budget check (it needs `Settings.hf_max_context`). The config diff is the
decision record.

```toml
version = 7

[chunking]
chunker_version = "2"   # 2: spans measured whole (BPE counts whitespace)
target_tokens = 384
overlap_tokens = 48
text_lines_per_locator = 40

[seams.keyword]
enabled = true
limit = 40
min_token_len = 2

[seams.embed]
enabled = true
limit = 40
only_quota = 4
min_similarity = 0.25

[seams.prereq]
enabled = true
decay = 0.8
directions = ["self", "upstream"]
limit = 40

[fusion]
cited_set_size = 6
min_score = 0.15
dedupe = true

[research]           # research working-state bounds
max_candidates = 6
max_evidence_items = 100
max_evidence_bytes = 256000
max_state_bytes = 8000
no_progress_rounds = 2

[simgraph]
level_cut_distances = [0.18, 0.12, 0.08]
linkage = "average"
walk_top_margin = 0.05
walk_min_similarity = 0.3
walk_min_subtree = 1
```

Thresholds and similarity numbers are starting values to be tuned on the eval
set. The kill switch for any seam is `enabled = false`.

### Answers

Every answer is research (next section). There is no second answering path and
no flag that selects one. The research gate checks course identities with one
shared reader, `canonical_codes_in` (`atlas/requisites.py`), on both the answer
and the evidence, so a code the answer names canonically always matches the same
code a passage spells unusually. The reader resolves identities with the
requirement parser's subject resolution but reads prose, not a requirement: it
applies no labels, exclusions or trees, and it never asserts that a course is
required. It reads the corpus's `Math_OX 112`, `Psyc_ox 110`, `Phys_OX 151`,
`Econ_OX 101`, `BIOL 151or`, `Math 112_OX` and `BIOl 142L` spellings, and
carries a subject across a listing separator (`CHEM 202Z + 202ZL`,
`MATH 411-412`). A number printed in a level phrase (`GER 300 level courses`)
still names that course. The reader must never find fewer codes than the
requirement parser finds: a code it misses makes a correct answer look
unsupported. These are structural checks; no model judges whether surrounding
prose is entailed.

`LLM_COMPATIBLE_THINKING` is an optional `enabled`/`disabled` vendor extension
for compatible endpoints that document `thinking.type`. It is unset by default,
does not alter native OpenAI, Anthropic, or Google payloads, and the adapter
never chooses a model-specific value itself.

Nothing here imports a concrete provider: it takes a `Provider` from the API
dependency wiring.

## Research advisor

Research answers every question, from `/api/query` and from saved turns
(`api/query_service.py`). It needs a tools-capable connection; an unavailable
one fails explicitly and `/ready` reports `no_advising_model_configured`. It
settles token and cost quotas after publishing and records unanswered questions
(`insufficient_evidence`) in the gap list. A turn may carry the active theme's
voice in an optional `persona` (`swoop` or `dooley`); it appends a persona and
level note (`app/generation/voice.py`) after the one shared rulebook, scaling
automatically across `light` (factual lookups and file intros), `full`
(choices, career outlook, study/wellbeing, smalltalk), `steady` (acute school
stress), and `off` (`check_in`, `support`, `crisis`, and declines), while
facts, citations, and checks stay identical and an unset persona gives the plain
advisor voice. Migrations 037–040 hold its
data; migration 039 adds
private `research_steps.details` for discovery results, read/entity
associations, executed preparation checks, provider-context evidence IDs/state
revision/prompt digest, and rejected proposals. Root retrieval traces have
`kind=research`; search calls retain ordinary child traces with seam scores.

The workflow supports reasoned recommendations grounded in scoped facts. For an
open decision, such as choosing a major while preparing for professional school,
the model may develop alternatives, compare interests and tradeoffs, and
recommend a path. Factual premises (required courses, credits saved, admissions
statistics, equivalence, popularity) still need applicable evidence. Unknown
rules and conflicts remain explicit; a judgment label cannot exempt an embedded
factual claim from validation. Institutional requirements are interpreted
within their institution, program, edition/cohort and admissions-cycle scope.
The model proposes and explains paths; deterministic tools enforce the rules
they support. No model writes prerequisite or similarity graph facts.

### Scoped reads

`app/advising/research_repository.py`. `build_scope` pins a `ResearchScope`
with the workspace, collection, effective selection (`[]` is empty), every
accessible current indexed source with its revision and verified kind, and the
programs bound to exactly those revisions. Its `manifest()`/`digest` identify
it. A saved conversation's frozen source snapshot becomes the selection and
must still be current at its revisions (`ScopeChanged`). Each read runs in one
transaction that first share-locks the sources it touches and checks their
pinned revisions. Reindex, supersession and removal update the source row
before changing its chunks, so a read cannot stamp new content with an old
revision; the program read also share-locks the program row against a
concurrent re-import. Since source IDs are content-addressed by file hash, a
revision change can only re-chunk the same bytes, never swap the document.
Out-of-scope and unknown identifiers both raise `NotInScope`.

- `read_program` returns header fields and raw lines. A line is cited only
  while its stored span digest still matches the chunk text; otherwise it is a
  lead. A projection re-imported since pinning raises `ScopeChanged`.
- `read_courses` returns exact atlas records, eight per call. A longer list (up to
  24, most wanted first) is a queue: the first eight are read and the rest come
  back unread as `queued_codes`, so the model stops once it has enough.
- `read_document` returns a section index plus whole chunks up to a byte page.
  It never cuts a chunk, and reports an oversized chunk as incomplete.

### Research records

`app/advising/research_store.py`:

- **Runs.** `research_runs` stores the pinned manifest and digest, prompt/config
  versions, bounded state with an optimistic `state_revision` (the update tool
  may omit the expected revision; only the model writes its own run, so it
  defaults to the current revision), status and stop reason. A conversation
  request binds at most one run (unique), and a duplicate start returns the
  existing run. Only a `running` run is writable: `finish` ends it once in a
  terminal status (repeating the same ending is a no-op), after which state,
  evidence, steps, decisions and status raise `RunClosed`.
- **Evidence.** `research_evidence` holds immutable `EvidenceRecord` snapshots:
  exact chunk text and identity, source kind and provenance, with no live chunk
  foreign key. Acquisition locks the run and accepts a read only from a source in
  the run's stored manifest at its pinned revision and kind, whose chunk is that
  source's indexed text now (under share locks); otherwise it raises
  `InvalidResearchRecord`, or `ScopeChanged` when the source moved. Snapshots
  take their text and metadata from the database, not caller fields. Acquisition
  reuses the ID of an identical (source, revision, chunk, digest) item, issues
  the next `eN` otherwise, and commits evidence with its `research_steps` row. A
  replayed tool execution (unique `(run_id, tool_execution_id)`, migration 038)
  returns its recorded step and IDs. A step that would exceed the register
  bounds keeps nothing.
- **State.** State may cite only issued evidence and must fit `MAX_STATE_BYTES`.
  It includes up to eight revisable tasks (`pending|active|done|blocked`) and
  eight concise notes (`hypothesis|user_report|evidence_summary`). Evidence
  summaries require issued evidence; note/task IDs are unique within each list.
  These are model work products, never source facts or prerequisite graph data.
- **Decisions.** A finish may include one optional `artifact` request
  (`document|workbook|html`) with a title, brief, purpose, and, for a revision,
  the exact `{artifactId, revisionId}` the turn referenced. Create forbids a
  revision, revise requires one, and summary requires a document with no
  revision; an unreferenced revision rejects the finish as `rejected_finish`.
  Whether a file is wanted comes from the request's `makeArtifact` flag, the
  composer's "Make a file" box: true always asks for one, false drops any
  artifact except a revision of a referenced one. A request without the flag
  (an API caller) falls back to reading the wording.
  When a valid finish omits a requested artifact, the controller
  asks for one correction if the budget allows. If the finish still has none,
  the controller makes the request from the student's own words (kind from
  the wording, the question as title and brief), but never for a declined,
  clarifying or insufficient-evidence answer, for a turn that referenced an
  artifact without the box ticked, or for a degree program no program in scope matches. In that last
  case the finish is asked once to say so, and any artifact it carries is
  dropped. A document made for a request to summarize the conversation takes
  the `summary` purpose, which is built from the saved turns.
  `research_decisions` stores structurally valid decisions
  (limits, issued evidence only, every fact cited) with their digest. A fact
  block that asserts program inclusion must name only course codes present in
  its cited evidence or in cited program requirement text; an absent code is
  rejected rather than published as degree inclusion. An entry/starting-point
  claim must cite the named course's record; if that record states a prerequisite
  (an exclusion such as "students completing MATH 119 cannot enroll" and a campus
  equivalent are not prerequisites), the claim is rejected unless it is stated first.
  A credit or hour number the student wrote, or the load a plan or check used, may
  be repeated without a passage that states it.

Runs are workspace-private: another workspace reads them as not found. Backups
are a full logical dump and include these tables. An owner deletion removes
research runs, steps, evidence, and decisions before conversations and their
requests; the deletion inventory and tombstone fence are recorded by the
privacy service.

### Tools and controller

`generation/research_tools.py` implements scoped discovery, program browsing,
paged program/document reads, exact course reads, mention comparison,
deterministic preparation checks, program audits of reported courses, topic-graph
course suggestions, deterministic course-topic grouping, state replacement and
finish. Run-local
opaque handles and cursors authorize reads within the pinned manifest.
`CORPUS_RESEARCH` grants discovery/state/finish only; handle reads retain
`SOURCE_READ` resource checks. Search snippets are discovery leads. Discovery
version 2 adds `kind=document` for admissions, advising, handbooks and
checklists; it ranks exact scoped source metadata alongside chunk hits, and an
`any` search interleaves program, document and course leads before paging, so
matching programs cannot hide document leads. Matching metadata does not acquire
evidence or widen the source selection. The tool version participates in the
execution fingerprint.

Program comparison uses only read requirement items and reports
`mention_overlap_only`, never credit savings. `advisor_suggest_courses` returns
the closest topic groups for a goal, minus courses no checked Atlas term shows,
labelled as suggestions and never as requirements or evidence.
`advisor_group_courses` sorts up to 24 exact course codes, or every current
course of one subject in a level range ("three 300-level CS courses" names no
codes), into their deepest learned topic groups from the current topic build. It
reports codes in no topic as ungrouped and courses no checked Atlas term shows as
`not_offered`; its topics are similarity groups from descriptions, not
requirements, and the result is discovery only. Course checks expand at most 30
codes, use the citation-scoped deterministic parser trees and sequence planning,
and disclose blockers, unexplored dependencies and unverified completed courses.
Preparation checks may discover prerequisite alternatives for evidence, but only
the student's explicitly selected course set enters the sequence plan.
Unselected OR branches are not added as mandatory selections; unfinished
discovery on an unused branch does not invalidate an otherwise complete plan.
The rebuilt model context retains each check's actual stages, blockers,
completeness, unexplored codes and enrollment-scope limit so the answer reports
the deterministic result.

`generation/research_controller.py` rebuilds each provider request from the
question, bounded history, comparison state, issued handles, compact checks and
active exact evidence. It retains only the last complete assistant/tool round and
drops it as a unit when necessary. Evidence that cannot fit is explicitly listed
as omitted and cannot be cited. Evidence backing a declared candidate's program
handles is retained ahead of newer reads, so a compared program stays citable.
The controller retains bounded handle titles across rebuilt contexts and, after
two discovery-only rounds, offers exact source reads or finish before allowing
more discovery. Factual lookups can keep candidates empty. New reads and
trusted cached read outputs move their already-issued evidence IDs to the front
of the active set; this affects context selection only, since only IDs actually
supplied in the next request authorize its answer. Active-order changes count as
progress; identical cached no-ops still trigger bounded finalization. Explicit
working-state updates retain control over their requested active order.

Opened program records with a continuation cursor must finish their remaining
pages before another discovery or final proposal while reads are affordable.
Research progress counts a read only when it advances a page/cursor or adds
evidence; rereading the same page does not reset the no-progress window. After
that window the controller narrows the tool set to `advisor_finish` and records
the remaining gap as a partial result.

Continuation requests advertise the current pending handle/cursor pairs and
drop duplicate prior-page native read outputs, so a superseded cursor cannot
invite a cached reread. A cursor presented with a different program handle
returns recoverable, scoped feedback and cannot authorize another program.
At the existing finish reserve, all opened programs (including factual lookups
without candidates) with unread items force partial coverage and record exact
read/total counts. The controller does not grant extra calls or time.

Policy discovery includes policy text in institutional catalogs and department
publications. Document search handles open their highest-ranked matching
section; a read returns `beginning_handle` for the document start only after the
matching section has been opened. Reads expose their starting chunk and
explicitly identify any preceding unread material. When a policy search must
be read before the next search, the controller offers the read tool with every
section the search matched, not only the one the keyword seam ranked first:
a rule often sits in a different section of the same document from the one the
ranking favours, and pinning the read to a single section makes that rule
unreachable. A section handle points at that section's first chunk, and a read
returns one page from there, so a rule further into a long section is reached
with the returned cursor.
Program searches also return bounded `requirement_documents` from verified
requirements/checklist provenance, so a missing parsed program projection does
not hide an available captured checklist. Discovery metadata never authorizes
citations; the corresponding source still must be read.

Calls reuse the existing accounting and durable tool ledger with a stable
scope/provider/tool/prompt fingerprint. Changed arguments on a reused call ID
fail closed. Identical read/discovery calls can reuse their result within the
run. Research limits (`RESEARCH_*`) bound one persisted operation; prompt bounds include tool schemas. The controller reserves
final-call capacity for a final proposal and up to two corrections within the
original budget. A rejected proposal starts a correction round with its
validation feedback. That round offers `advisor_finish` and, while the budget
allows, the read and check tools the feedback may ask for (read courses, documents
or programs, search, the preparation check, term plans, schedule checks,
`advisor_courses_unlocked`), up to three such calls a turn and always leaving room
to finish: a model told "read MATH 221" or "search the career references" with
only `advisor_finish` left could not comply, and gave up. Corrective tools follow
only a refusal of the answer's content, never a truncated or malformed reply, and
only while the token budget still leaves a finish; when their schemas would not
fit the prompt bound or the budget, the round is finish-only. Before validation
the server cites, on the model's behalf, the record of each course a fact or
judgment names when the request supplied it (the same checks still apply), maps
`outcome: "partial"` to an information answer, and rewords the planner's name.
When the corrections run out, the salvaged reply leads with what the
deterministic tools computed (a term plan's verdict and chain, a student
schedule's problems, what a course is required for), written by the server and
cited to their records, so the computed answer is never lost to a citation slip.
`RESEARCH_MAX_PROMPT_BYTES` is 64,000 (tool schemas and the system prompt are
about 38 KB of it) and `RESEARCH_OPERATION_TOKEN_BUDGET` 250,000, so evidence keeps
its room as tools are added. The rejected proposal and matching tool result stay
together in the correction context when the prompt bound permits, while old read
rounds are still dropped. A whole JSON terminal decision (optionally fenced) may
supply the missing tool-call envelope, then passes through the same ledger,
schema, evidence and decision validation as a native finish call. Prose,
ambiguous JSON and unsupported proposals cannot publish. Truncated/incomplete
provider replies use the same bounded correction allowance; their partial tool
batches and text are discarded before any execution or terminal JSON
normalization. Provider errors, content filters and explicit provider refusals
still fail closed.

Prompt compaction may omit whole discovery/action summaries before dropping
exact evidence, preserving the current notebook and transcript page. It reports
metadata omission counts and reserves space for evidence-omission IDs; it can
remove additional whole selected-history turns without dropping referenced
artifact revisions. Finish compaction reserves all supporting evidence of each
executed preparation check, including support deactivated by a later notebook
update, ahead of optional passages. If a complete check and its support cannot
fit, it omits the check as one unit, identifies it as unavailable, and requires
a disclosed readiness limit. It also restores already acquired support for
declared program and course candidates from the server's entity-to-evidence
bindings, reserving one passage per entity before optional passages; a notebook's
active selection cannot make a still-declared candidate's read record disappear.
For factual lookups, finishing also restores up to four already acquired passages
ranked by unique question-term coverage weighted for rarity within the run's
evidence. Executed-check and candidate support retain priority. This bounded
context selection is not an entailment check or a publication gate.
Compaction never grants citation authority to an omitted passage, and
model-proposed evidence IDs never acquire new passages or bypass pinned-source
verification. A run with no scoped sources advertises only conversation reads,
notebook updates and finish.

### Final validation and response shape

`generation/research_final.py` checks active evidence/candidate references,
factual support, recommended entity reads, preparation claim coverage and
executed results. It rejects empty finals and raw model-authored citation
markers. A judgment needs supporting evidence but no candidate; every course a
judgment names joins `recommended_course_codes`, so it must have been read, exist
and be currently offered. Course-specific suggestions use
`FinalDecision.recommended_course_codes`;
course-only candidate paths also require actual course evidence. Course codes
within a program candidate remain research hypotheses, so listing a program's
requirements does not demand descriptions of every required course. The
course-identity check has two halves, because it answers two questions.
*Identity* is a question about the course and the run: a course the answer
names must be one that exists. The course master is the authority on
existence and the run's evidence is the authority on what the run established,
so a course Emory offers may be named even if the run never read it — an
answer may say so — while a course that is in no master and in no passage is
not a course at all. *Claim support* is a question about the passage a block
cites: a fact block that asserts a course is required, listed or part of a
program must be backed by that passage. Both sides of both comparisons are
read with the shared `canonical_codes_in` reader, and the locator label is
part of a cited passage. A clause that reports the
evidence does not establish the claim may name the absent code; a positive
clause may not. `judgment` and `question` blocks are exempt from the claim-support
and identity halves: neither asserts an institutional fact about a course. A
judgment's named courses remain recommendations, so they still face the
read/current checks. The server
renders numbers in first-use order, with `trace.contextBlock` and citations in
exactly that order. JSON/citation acceptance is structural validation. Typed
factual blocks become entailment-review units; subjective suitability judgments
remain separately labelled, and program/course evidence cited by judgments is
preserved. Partial investigations remain partial in the API and chat. Current
sources/program projections, provider selection, cancellation and operation
budgets fence publication.

The question router (`generation/question_router.py`, see
`docs/plans/question-router.md`) runs before research: a decision model scores
fixed questions from `configs/question_router.toml`, fixed rules run beside it,
and code turns the result into kinds, signals and a distress tier. A signal
(`torn`, `wants_pick`, `outside_view`, `pushback`, `multi_step`) changes how a
turn is handled and not which records it must use: a torn student gets options
and a question, a student who asks for the pick gets it, a turn that needs
knowledge from outside Emory may search the web, a disputed reply is re-read
instead of repeated (`PUSHBACK_NOTE`), and a question whose answer is a chain of
computed steps gets room to compute them.

`multi_step` (2026-12-11) is the decision model's reading that a good answer has
to work through connected steps about the student's own semesters (a timeline,
a what-if such as failing or dropping a course or adding a minor, a term away, a
schedule to check, what a course opens) rather than look up one fact or give
one pick. Its threshold is low (0.4): a miss leaves a planning question in the
ordinary budget, where it ran out of rounds, and a false hit only spends more
time on a lookup. With no model, `multi_step_words` reads it from the timeline,
term-away and schedule readers in `student_request` plus a what-if word list.
Code enforces what it changes (`needs_steps`): the turn gets the advice budget
(`query_service.research_budget`); the planning tools (`advisor_plan_terms`,
`advisor_check_plan`, `advisor_courses_unlocked`, `advisor_check_preparation`)
stay on offer in a round narrowed to recording state or reading
(`research_controller._planning_tools`), so a pacing round cannot take away the
step the model was about to compute; and a refused answer may make up to six
corrective calls (`DEEP_CORRECTIVE_CALLS`, three otherwise) across three
correction rounds (two otherwise), because on such a question a refusal usually
means a missing step, not a slip. `MULTI_STEP_NOTE` tells the model to split the
question into parts, settle each with the tool that computes it, and treat a
what-if as a second plan or check, never an estimate. With the decision model off (`DECISION_MODEL_ENABLED=false`,
or no `DECISION_MODEL_ID`) or failing, `rule_reading` gives the same route from
word lists alone, less accurately; `scripts.manual.router_eval --rules` measures
the gap on the same cases. The kind sets the
policy: how many `perspective` blocks of general advice an answer may have (none
for Emory facts), which source kinds must be searched, and which found records
must be cited. When every substantive kind on the route wants one source kind
(careers: career references; study and wellbeing: policy), a plain
`kind=any` search reads only that kind (the model may still name another), and
code runs that search before research's first round and hands it to the model
as its own previous round, through the same tool ledger and handles. A mixed or
Emory-facts route searches everything, as before. A file turn (the file box is
ticked and code will build the file from a program the request names: a plan,
checklist, tracker, comparison or overview, per `artifact_pipeline.code_built_template`)
gets a smaller budget (`RESEARCH_FILE_*`) instead of the advice budget: code reads
the named programs before round one, and the reply only introduces the file,
described from a fixed account of what that template holds. A perspective block cites nothing and states no number, course
code or Emory rule; it carries no citation chips and, since 2026-11-30, no label.
A torn student (`question_router.is_torn`: the route's `torn` signal on a calm
or steady turn, unless they ask for the pick) gets `TORN_NOTE` appended to the prompt: the reply maps
how the paths fit together and ends with one or two questions instead of a
verdict, and the route's search and citation obligations are dropped for that
turn. `research_final.plain_text` removes label openers ("Short answer:") and
em dashes, and `with_follow_ups` ends the reply with a follow-up the model
filed under `unresolved_questions`. While the advisor's last reply asked a
question in such a conversation (`still_deciding`), `DECIDING_NOTE` keeps it
open: the reply uses the answer, offers the neighbouring programs
(`related_programs`, the programs naming the most of the same courses), and
asks a level deeper, until the student asks for the pick.

Public web search (2026-11-30, off unless `WEB_SEARCH_ENABLED`) covers what
Emory's records cannot say: what a field is, national admissions and hiring
figures, how students in a position handle it. The question router decides
where: `web_allowed` is true only on a calm or steady turn that is about a
career, carries the `outside_view` signal or is a torn student's (with no
decision model, any advice turn), never on a turn that is only a course,
requirement or policy lookup, a file turn or a distress tier, and on other
turns the tool is not in the registry at all. `advisor_web_search` takes a short query the model wrote
(`web_query_problem` refuses the student's own message, an address or a long
number), calls the `WebSearchProvider` seam (Ollama Cloud `/api/web_search`),
keeps the passages of each page that share the most words with the query, and
registers them with `ResearchStore.acquire_web` as evidence of one of two
kinds, which are weighed differently. `web` is a published page and can stand
behind a fact. `word_of_mouth` is people talking (`web_page_kind`: a forum or
personal-post site by its address, or any page with a passage written in the
first person); it is unverified, useful for ideas and nothing more, so only a
`perspective` block may cite it, the block must say whose view it is, and it
carries no figure. Both are snapshots only: they are outside the run's source
manifest and are never written to `sources` or `chunks`.
`web_support_problems` holds these rules and also rejects any block that
cites either kind and names a course code or an Emory rule, or that retells
one person's account. The response marks them with `sourceUrl` and
`sourceKind`, the chat shows a Web or Word of mouth tag and a link, and the
applicability notice covers Emory's sources only. A turn
makes at most `WEB_SEARCH_MAX_CALLS` searches. Distress
escalates over turns instead of referring on the first sign: `steady` and
`check_in` get a normal answer with no counseling contacts (code strips any the
model writes; `check_in` ends with a human "how are you doing?"), `support`
(the same signs again on the turn after a check-in) puts the fixed CAPS and 988
note first and still answers, and `crisis` (an explicit statement of suicide,
self-harm or danger) publishes the fixed reply with no research. Distress is
judged on the latest message alone; the saved tier of the previous turn is the
only memory. A request that is only out of scope gets the fixed decline with no
research. The route is saved as a `route` research step.

The `AnswerResponse` has optional nullable `research` metadata:
`{runId, outcome, completeness, blocks, unresolvedQuestions, places}`. Each block has
`{kind, text, evidenceIds, citationNumbers, candidateIds}`; `kind` is
`fact|judgment|assumption|limitation|question|perspective`. Outcome is
`recommendation|information|clarification|insufficient_evidence`; completeness is
`complete|partial`. This metadata survives saved-turn reload. Conversation
progress also accepts `researching`, `comparing` and `finalizing`; the UI renders
plain progress and a partial-result notice. Saved runs settle in the same
transaction as their assistant turn; abandonment/failure closes any
still-running research. History is untrusted context, and old evidence must be
read again in the next run.

### Conversation working space

Saved research turns reopen the latest published notebook in the same workspace,
conversation and collection (`advising/research_workspace.py`), using existing
run/state/evidence JSON. Failed, abandoned, interrupted and unpublished work
cannot seed another investigation. The prior notebook is explicitly untrusted
and is replaced in the prompt once the model saves its current state. Student
reports and pending work can survive a source-selection change; source summaries
and candidates whose supporting sources/revisions/metadata are no longer
available are discarded. Surviving program handles are rebound to the new run
and candidates return to investigating. Prior `eN` references are replaced with
opaque recall handles, preventing collisions with new-run evidence IDs.
Oversized rebound notebooks omit whole entries and report the omission;
recall-hint lists yield before useful notes. Source-dependent work never gains
citation authority by surviving.

`advisor_recall` searches/pages every earlier published citation and research
read, including read-but-uncited passages. Its default index holds twelve leads
and a cursor; it is not the evidence context and is not restricted to the warm
eight. With up to four issued handles it reopens the current exact database
chunks under the pinned source locks, preserving their real identities and
indexes before issuing current-run evidence. Excluded/retired sources never
appear, and removed chunks are reported unavailable. Cached recall reads
reactivate only their server-issued IDs. Wrong-reader issued handles return
actionable typed guidance; unissued handles remain out of scope. Memory handles
reopen through `advisor_recall` in handle-only mode, separately from archive
search queries and cursors. Program recommendations and preparation conclusions
still require their ordinary program reads and newly executed deterministic
checks.

Research requests use an explicit whole-turn history selection from the latest
50 saved turns (at most 6,000 UTF-8 bytes, further bounded by
`CONVERSATION_CONTEXT_MAX_BYTES`) instead of failing when the complete
transcript exceeds 12 KB. The selection reports its total and omitted turn
counts. Exact student messages are selected newest first before assistant
replies, then rendered in chronological order. Oversized messages are omitted
whole without preventing smaller messages from being selected. Further prompt
compaction drops selected assistant replies before student messages. The
selection does not merge or verify reports, and it is never presented as
complete transcript coverage.

`advisor_read_conversation` searches/pages the saved published transcript as
untrusted discussion, with a cursor inside long turns. Pages are bounded to
6,000 serialized JSON bytes, including metadata and escaping. Cursors preserve
the original search and character position even when a model omits or rewords
the query; unknown and cross-tool cursors read as not found. Conversation search
matches any query words, with an explicit browse hint on empty results. The
latest page is retained as untrusted context after a native tool round is
discarded. Page movement counts as progress; identical cached pages do not.
Completed transcript reads request an initial notebook checkpoint before more
investigation when the budget permits. Read spans are recorded in private step
details. Old records with null citation/context lists remain readable. This
recovers student reports and earlier goals; it never acquires source evidence.
Both synchronous and streamed turns use this shared working space under the
current source scope, privacy, cancellation, final-answer validation and shared
operation limits; it enables no background work, arbitrary network/filesystem
access or global student memory.

### Prompt rules

The research prompt checks institution, rule target, program/track,
edition/cohort and admissions cycle before comparing authority. Undergraduate
catalog precedence does not replace a professional school's admissions rules.
Scope notices are derived only from evidence actually supplied after compaction.
Unknown dates and applicability remain unknown; `reviewed_default` does not
establish student eligibility. Conditional requirements retain their exact
predicates, exceptions and table qualifiers. Recommendation judgments cite their
factual premises and can explain conditional fit without claiming a universal
best major. Missing cohort data does not prevent describing captured rules
conditionally with an applicability caveat; clarification-only answers are
reserved for missing decision goals or preferences. QTM is historical
departmental/course naming: search both QTM and DATASCI without inventing a
course-level substitution. Course recommendations distinguish required core
courses, supported electives and unknown degree applicability using actual
program reads. Subjective fit is a conditional judgment supported by course
content and student preferences, not an objective major ranking or an
employment guarantee. Prompt rules and citation validation do not establish
semantic entailment; fact claims remain unreviewed until checked against their
source text.

Manual judgment checks (real provider, not part of the test suite):
`python -m scripts.smoke.live_advising --mode research --case
research-data-major --limit 1 --max-calls 12 --token-budget 640000`; use
`research-beginner` and `research-clarify` for restrictions and clarification.
`python -m scripts.smoke.research_workspace --max-calls 12 --token-budget 400000`
checks older evidence, long student reports and empty source selection in a
disposable fixture database (no developer database, no embedding model; `--case`
repeats one check; ceilings apply across all selected checks). Curated career
references use the verified origin-manifest import; there is no arbitrary live
URL fetch tool.

## Term cards in search

Each Atlas term publishes a result card for every class, so a course that runs every
term had up to 13 near-identical cards. They filled the keyword and embedding candidate
pools before ranking began. `chunks.search_hidden` takes a chunk out of those two seams
only: it stays readable and citable, and exact reads such as `advisor_read_courses`
still reach it. `atlas/offerings.py` `refresh_term_card_search` hides a card when the
master record already says the same thing, when a newer term's card has the same title
and description, or when the course is retired. A topic title or section-specific
description stays searchable in its newest term. 999-numbered placeholder courses leave
search with their cards. Offering publication and Atlas imports refresh this;
`scripts.refresh_term_cards` does it by hand.

## Answers the server already holds

For "which majors need X" and "what does X unlock", the database holds the complete answer,
so `research_tools.py` sets `answer_in_hand` and the next round is the final answer. A
which-majors read carries `program_lines`, each program's requirement line with its evidence
opened, and an unlock read names the courses the answer must list (`must_name`). A question
naming a code that is no current course reaches the model as `no_current_course`.

## Program audits and comparisons

`program_items` preserve raw lines and course mentions, not executable
whole-degree rules. A program audit evaluates a reviewed rule release against the
courses a student reports in the chat, and keeps nothing beyond that conversation.
Dependency stages from the sequence planner do not verify
semester schedules or graduation, and semester planning with actual offerings,
loads, approvals and student constraints is not implemented. An audit exposes
satisfied, outstanding and unresolved conditions rather than replacing missing
rule support with model judgment.

### Rule releases and the audit engine

`programs/rules.py` and `programs/review_service.py` hold reviewed executable
rule releases. The rule language supports exact courses, all-of, any-of,
choose-count and explicit credit thresholds. Raw course mentions and parser
counts prepare unresolved review drafts; they do not decide full-clause
semantics. Structure validation rejects duplicate IDs/options, empty containers,
invalid credit bounds and global student waivers. Supported reviewed clauses
must reference their exact bound item evidence.

Rule releases pin the parsed program digest and source metadata revision as well
as the exact source identity/index/hash. Approval and publication serialize on
the program and revalidate that binding; publication requires an approved
release. A catalog refresh archives incompatible pending reviews as well as
published releases.

The pure bounded allocator (`advising/audit_engine.py`) considers alternatives
and repeat attempts while consuming each course identity once. Search exhaustion
returns `unresolved`, never an asserted deficit; `AUDIT_MAX_SEARCH_STATES` bounds
execution. Verified completed allocations can be `satisfied`; unverified or
planned contributions are `conditional_satisfied`, in-progress work remains
`in_progress_satisfied`, and unused alternatives are `not_selected`. Unknown
pass/fail equivalence for a letter-grade threshold remains unresolved.

`advisor_audit_program` runs on a program the run has read in full. With a
published release that still matches current evidence (`get_current_rule_release`),
it runs the allocator over the reported codes. A reported course is an unverified
pass with no grade or credit hours, so it never reaches `satisfied`, and grade
floors and credit rules stay unresolved. A course from the other campus counts as
the code the rules name. With no such release, `comparison.match_reported_courses`
reports only which raw lines name the courses, as `reviewed_rules: false`. A line
match is never a claim that a requirement is met; that wording rests on the tool
contract and the system prompt, with no final-answer validator behind it.
Neither path is a whole-degree or semester-completion claim.

### Term plans: "can I finish in N semesters?"

`advisor_plan_terms` answers timing questions ("can I graduate in fewer than four
semesters?", "how many semesters will the CS BS take?") from code, not from a
model's arithmetic. `advising/term_plan.py` reads the program's raw lines:

- one course per choice, preferring the student's own ("MATH 111 or MATH 115");
  "or" partners in a counted list are one choice ("(101), or FIN 201");
- lettered requirements in one sentence ("A. Two Introductory Courses ... B. One
  Intermediate Course ...") as one line per letter, each with its own count;
- one track when a program lists tracks side by side (sections sharing half
  their courses): the one the student names, else the first. A section for some
  students only ("Students who earn credit through AP ...") is skipped;
- a plain comma list as required; a list that calls itself a menu ("from",
  "such as", "including") with no count is not;
- asides (notes, "will not count", "may be counted", "it is recommended") are
  not requirements, unless the parser gave the line a course count;
- a line that asks for courses by subject and level ("Three 400-level CS
  courses") becomes a slot filled with the current courses of that kind the
  graph reaches soonest. That is the best case, the right test for "can I
  finish by"; topics, research, honors, internship and graduate courses never
  fill one, and labs fill only lab slots. A slot with no subject ("six to nine
  track courses") stays a counted placeholder with no prerequisites.

The session adds the prerequisites the graph says are still missing (the first
route the requisite lists, Atlanta before Oxford), orders everything with
`plan_sequence` and packs it with `pack_terms` (fall and spring, starting from the
next term or the season the student says they start, default 16 credits and 5
courses, or the load they state). Among ready courses the packer takes the one with
the longest chain still waiting on it first, so a prerequisite-free elective never
pushes the chain back a term. Offered seasons are a preference.
A course whose requirements cannot be read is still scheduled, with no known
prerequisites, and reported as `order_unverified`; a grade threshold is assumed
met and reported. A reported lecture counts its paired lab as done
(`assumed_labs_done`). The result gives `fits`, `minimum_terms`, the terms, the
longest prerequisite chain with its course records as evidence, and what each
first-term course builds on. It covers only the programs' courses: not general
education, the College's total hours, AP or transfer credit, or summer terms.

A program title counts as named only when its words sit close together in the
question ("CS BS ... add a math minor" names Computer Science (BS) and Mathematics
(Minor), not Mathematics and Computer Science (BS)); a subject before a course
number ("MATH 111") names a course, not a program.

A question that asks this and names a program gets the plan as a prefetched
call before round one (`ResearchSession.term_plan_call`), so the model starts
from the laid-out terms. A program named without a degree is read as a major
(`naming.programs_named_by_subject`; the BS where both exist). If the model reads
a program for such a question and no plan has run, the server runs one
(`ensure_term_plan`). `answer_checks.course_claims.term_plan_problems` then
requires the reply to cite the plan's records and, when it does not fit, to say
how many semesters it needs.

A term away (study abroad, a semester off, a co-op; 2026-12-11) is a term in
the calendar with no Emory courses: `advisor_plan_terms` takes `away_terms`,
numbered like the plan's terms (1 is the next term), and `pack_terms` leaves
those terms empty, so the chain waits and `minimum_terms` counts calendar terms.
When the model passes none, code reads them from the question
(`student_request.away_terms_from_text`): a term named near a word for being
away ("abroad junior spring", "a semester off next fall", "spring 2028"), placed
from the student's stated year ("I'm a sophomore"; "rising" moves term 1 to the
next year) and the first planned term. A class-year term with no stated year is
not guessed: the model asks. "Graduate on time" with a stated year sets the
terms tested to the terms left through senior spring (`on_time_terms`). The
result adds `without_away` (the same plan with every term on campus) and
`delayed_by_away` (each course that moved later, and `offered_only` when it runs
only in the season the student is away). Credit earned away counts toward no
named course here; the reply says the program decides and searches the
study-abroad policy for the rules. Such a question also gets the prefetched plan
(`asks_term_away`), and salvage states the verdict with the away term named.

### Schedule checks: the model's planning workspace

`advisor_check_plan` is the other half of the term planner: the planner builds a
schedule, the check tests one that is written out. The model writes terms as
lists of course codes (the student's own schedule, or a term plan's terms with a
change: another first term, a heavier load, an added minor), and
`sequence.check_terms` returns every course's verdict from the parsed graph:

- **ok**, with `builds_on`: each prerequisite it uses and where the schedule has
  it ("MATH 210 (term 2)", "DATASCI 110 (completed)"), so the chain is visible;
- **problems**: a prerequisite in the same or a later term (`too_late`) or not in
  the schedule (`not_in_schedule`), reported on the route closest to done
  (fewest courses missing, home campus first, never a route that is only words
  like "equivalent transfer credit"); a corequisite after its course; a season the
  checked terms never offered it; a term over the credit or course cap; a course
  completed or repeated; a code that is no course or is retired;
- **cautions**, what cannot be confirmed: unreadable requirements, a condition,
  a summer course not seen in a captured summer.

With program handles, `term_plan.requirement_coverage` reads the lines exactly as
the planner does (preferring the schedule's own pick in each choice) and reports
which lines the schedule covers, which are missing, and which name no course and
so stay unchecked. The model can revise and check again; the prompt forbids
presenting a term-by-term schedule that no check or plan produced.

The sandbox does not run model-written code, and this is why: a script the model
wrote would encode its own reading of the prerequisites, which the hard rule
forbids, and its result could not be cited. The check is that script, written
once in code, so every verdict is the graph's and cites the course record.

A schedule the student writes in the question ("Fall: MATH 111, DATASCI 210.
Spring: ...", "semester 1: ...") is read by `student_request.plan_from_text` and
checked before round one (`ResearchSession.student_plan_call`), so the reply starts
from each course's verdict. `answer_checks.course_claims.plan_check_problems` then
holds the reply to that check: no "yes" over problems and no "no" over a schedule
that passed, and every course placed wrong is named.

The model does not always call the check before it writes a schedule, so the
server checks at finish too (`ResearchSession._verify_written_schedules`): every
schedule a reply lays out with term labels ("Fall: ...", "Spring with ...",
`plan_from_text(..., written=True)`) is checked, minus any terms that quote the
student's own schedule or a term plan's layout. A schedule that breaks refuses
the reply with each course's problem; one that passes stands. So no
term-by-term schedule reaches a student without passing the graph.

### Reachability: "what can I take now?"

`advisor_courses_unlocked` reads the graph in reverse. From the courses a student
finished, `sequence.reachable_courses` marks each course of a subject and level
range as open (with the finished courses its route uses), one course away,
further, or waiting on a condition, always on the route closest to done. With
`needs_code` it lists every current course whose requisites name that course
(`research_courses_with_requisite`) and whether every route needs it or another
route avoids it; a same-number variant (MATH 112Z, MATH_OX 112) counts as the
course. That answers "what does failing MATH 112 delay?" and "which upper-level CS
courses can I take without CS 255?" from the graph instead of from memory.

A written-out schedule whose first term needs courses it never takes gets a second
verdict, `if_already_taken`: the same check with those counted as done, so the
reply can say "if you took CS 170, CS 171 and MATH 111, only CS 350 is a problem".
A gap in a later term stays a problem. "Which is faster, the BA or the BS?" plans
each program on its own (`asked=compare`). A double major lets one program's
courses meet the other's field slots ("six to nine courses in a substantive
field"), and a block of suggested electives ("Areas of Specialization / students
might consider ...") is a menu, not more requirements, up to the next notes
heading, under which only counted lines can be requirements.

### Comparisons

A comparison is a bounded, evidence-linked result, not a degree audit and not a
registration clearance.

- Shared requirement-line mentions stay `mention_overlap_only` with no credit
  savings while sharing policy is unknown. Nothing about a comparison is saved
  apart from its conversation.
- Inputs are conversation identity, exact course/program identities, a term or
  cohort when known, stated goals and reported course statuses. Statuses stay
  distinct: completed, in progress, planned and explicitly not completed.
  Hypothetical changes are scenario overlays and never rewrite reported history.
  Comparison context belongs to the existing private conversation or scenario;
  a new chat inherits nothing.
- Reported coursework stays unverified unless a separate verified institutional
  action says otherwise, and an assistant summary cannot supersede the student's
  own correction.
- Rows separate sourced facts from judgment, carry source authority and
  applicability, and disclose missing coverage. Prerequisite support is never
  presented as registration clearance; unknown term availability or degree
  applicability stays labelled unknown.
- Program-family metadata supports discovery only. Department membership does
  not establish interchangeability; school, campus, degree, track and edition
  are preserved.

### Completion semantics

A request has required deliverables and optional research. Required work is
tracked separately and its capacity is reserved before research broadens.
Completion is derived from obligations covered and available evidence; a model's
self-assigned "complete" label is insufficient. Check status is rendered from the
execution ledger, never from prose: `not_requested`, `not_executed`,
`executed_supported`, or `executed_but_unavailable`. The last state must not be
reported as "no check ran". Deterministic academic checks stay in application
code.

## HTTP API

`app/api/` is a FastAPI app (`create_app`). Concrete providers are built once
there through `app/runtime.build_runtime` and stored on `app.state`;
dependencies read them from the app, and tests overwrite them with fakes.
`scripts/serve.py` runs it (`uvicorn app.api:app`). Request/response schemas
mirror `frontend/src/api/types.ts` field-for-field (`tests/test_contract_drift.py`).
A named collection that does not exist is a 404, never an empty result.
`DEFAULT_COLLECTION` (env) names the collection used when a request omits one.

### Corpus, query and recommendations

| Method | Path | Returns |
| --- | --- | --- |
| GET | `/health` | `{"status": "ok"}` |
| GET | `/ready` | Public base-readiness status: 200 `{"status":"ready"}` or 503 `{"status":"unavailable","reasons":[...]}` |
| GET | `/metrics` | Loopback-only, admin-enabled process metrics (Prometheus text); process-local counters |
| GET | `/api/collections` | collections |
| GET | `/api/sources?collection=` | sources with status, chunk count, error message, extraction warnings |
| POST | `/api/sources` | ingest an uploaded file -> source |
| POST | `/api/sources/{id}/reindex` | owner-only reindex with `{expectedIndexRevision}` |
| POST | `/api/query` | grounded answer or refusal (with trace) |

`/ready` checks the configured authentication service mode and a read-only
database connection against the exact release migration versions and checksums.
It never initializes the schema, loads model weights, decrypts profiles, or
contacts an issuer/provider/sandbox. Results are cached per process for five
seconds and return bounded reason codes with `Cache-Control: no-store`.
`READINESS_TIMEOUT_SECONDS` (default 3, range 1–10) configures connection and
statement timeouts; a late result is rejected (driver limits do not give one
hard wall-clock bound across DNS, connection, query, and cleanup). Run
`python -m scripts.migrate` as a controlled release step before waiting for
readiness on a fresh database. Office/model/OIDC live readiness requires separate
deployment checks; the isolated worker setup is in
[`sandbox/WORKER.md`](../sandbox/WORKER.md).

The frontend `HttpClient` calls these paths; `VITE_API_MODE=http` selects it,
and the Vite dev server proxies `/api` and `/health` to `127.0.0.1:8000` so
there is no CORS in development. `VITE_API_BASE_URL` overrides the proxy.

Both HTTP uploads and scripts use the embedder's exact tokenizer. Oversized
uploads and unsafe filenames are rejected. Ingestion runs synchronously in the
upload request. Source records also expose `indexRevision` and `canReindex`.
Only the owner of a private upload can reindex it; shared official sources
remain visible but return `canReindex=false`. Failure refreshes diagnostics
while preserving any previously indexed source and name.

Query source scope is `sourceIds:null`/omitted for the whole selected collection,
`sourceIds:[]` for no sources, or a validated UUID list. Unknown sources return
404 rather than widening scope. This selects sources; verified ownership is
enforced separately. Generation uses configured output and transport limits,
with SDK automatic retries disabled so attempts remain visible in the ledger.

### Native artifacts

Native artifact endpoints (verified workspace scope):

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/api/artifacts` | List the workspace's artifacts |
| GET | `/api/artifacts/{id}?revisionId=` | Exact revision, or current head when omitted |
| GET | `/api/artifacts/{id}/revisions` | Immutable revision history |
| GET | `/api/artifacts/{id}/preview?revisionId=` | Document/HTML preview data or workbook cells/formulas |
| GET | `/api/artifacts/{id}/download?revisionId=&format=` | Revision-specific MD/DOCX/XLSX/HTML attachment bytes |

Native records use `artifactId`, `revisionId`, `parentRevisionId`, `kind`
(`document|workbook|html`), `title`, `spec`, `original`, `status`, and
`message`. Formula workbooks have `status=needs_recalculation` until isolated
recalculation is verified. Downloads identify their revision and recalculation
status in headers. Full specs preserve stable block/sheet/cell IDs; workbook
date values retain an explicit `value_type` through JSON storage. Revision
operations use the Python spec's snake_case keys. Stale saves return 409;
a successful draft replay is idempotent.

Workbook cell styles include `bold`, `italic`, `font_color`, `fill_color`,
`number_format`, and optional `wrap_text` (strict boolean or null). Null/omitted
wrapping automatically wraps literal values containing physical CR/LF line
breaks; explicit false preserves unwrapped text. Sheet `row_heights` maps Excel
row numbers 1–1,048,576 to minimum heights in points greater than zero and at
most 409, with at most 10,000 entries. Wrapped physical lines receive at least
15 points per line; a taller explicit minimum is retained. If that minimum
cannot fit Excel's 409-point ceiling, export fails rather than clipping known
content. Import preserves wrapping and explicit row dimensions; unsupported
alignment features remain rejected. Long unbroken strings or custom fonts may
still overflow their column width.

HTML preview data is untrusted. Preview and exported HTML are static: active
elements and navigation attributes are removed, scripts are disabled by CSP, and
the iframe has an empty sandbox permission set. Original HTML remains stored for
editing. Allowing scripts permits self-navigation in Chromium despite the CSP,
so arbitrary JavaScript requires a stronger, browser-tested containment
boundary before it is enabled.

Each artifact declares a validated kind/spec, revision, and provenance including
trace, model, prompt version, input revisions, and source references.
Institutional claims are grounded to original chunks/courses; user-supplied
values and computed results carry their own explicit input provenance. Schema
validation does not prove factual support or Office fidelity. Malformed output
is withheld or repaired within the shared operation budget. Source inspection
leads back to exact chunks and locators. No artifact or tool call writes
prerequisites or generates similarity nudges. Typed tables/charts can form
document/workbook content; standalone diagram/chart renderers do not exist.

Artifact generation is a checked chain of small provider calls, never one call
that emits a whole spec: grounding, outline, one call per section, assembly,
deterministic checks, and targeted repair. A run made from a research turn
grounds on that run's stored evidence in its stored order; a direct run uses
retrieval. Course records and program requirement lines are fixed database
slots, never model facts. Each stage is one tool conversation with a single
terminal tool, so a rejected stage returns its reason to the model in the same
conversation. Term plans are ordered by `advising.sequence.plan_sequence`. Code
renders each course with its own course record citation and puts blocked courses
in a final advisor section with the planner's reasons. The model may add one
short course-code-free excerpt from the section's evidence. If the outline stage
exhausts its bounded calls on a term-plan request, the matched program's required
lines and the deterministic planner build the plan instead; provenance records
`outline_fallback`. Common document, workbook and page requests start from a
base template (checklist, comparison, report, page, tracker, prerequisite
sheet); the outline call sees it, and if that call exhausts, the template
becomes the outline. Provenance records `template` and `template_fallback`.
Workbooks receive
rows as data; code assigns cell identities, headers, widths, and the only
formulas (declared total columns). HTML sections are fragments assembled and
sanitized once. Sections are written from the outline alone (every heading and
purpose, not sibling text), so they run in parallel, up to
`ARTIFACT_SECTION_CONCURRENCY`, each on its own connection and budget
reservation against the run's one operation; the provider gate still bounds
calls in flight. A run cut short by its deadline reports that it took too long,
not a connection failure. Revisions are `keep`, `replace`, `insert_after`, and `delete`
edits: kept sections and their evidence stay byte-identical. The checks shared
with the benchmark live in `app/artifacts/checks.py`.

Office PDF preview runs the selected document/workbook revision through the
authenticated isolated LibreOffice runner. Formula workbooks require verified
recalculated caches before PDF preview. XLSX downloads report recalculation
status. [`sandbox/WORKER.md`](../sandbox/WORKER.md) describes pinned image
builds, runsc/image readiness, transport/resource bounds, and live checks.
Separate-host attestation is an operator statement, not isolation proof.

### Identity, private scope, admin and debug

`AUTH_MODE=development` serves loopback clients and loopback Hosts only and
rejects forwarded requests; development mode is a local admin. OIDC mode
requires fixed HTTPS issuer/callback URLs, a stable base64 server key of 32+
bytes, client credentials, and an explicit institutional membership policy:
exact verified claim values or exact email domains with `email_verified=true`.
Reference documents cannot approve access. No institutional identity provider
is activated by default.

Login uses PKCE, nonce, server-stored single-use state, and a short-lived
browser-bound Secure/HttpOnly/SameSite=Lax state cookie. Signed tokens are checked
for algorithm, issuer, audience/authorized party, nonce, and finite time claims.
Discovery, token, and JWKS responses are bounded before parsing and cannot
redirect. Opaque server-side sessions expire and are revoked on logout.
`app_users` is the durable identity record keyed by `(issuer, subject)`: it
carries the institutional role (`student|admin`) and
`active|disabled` status. A first verified login may be promoted by
`ADMIN_BOOTSTRAP_EMAILS` or `ADMIN_BOOTSTRAP_SUBJECTS`; that list is
first-insert only, so later role changes made in the Admin surface are not
overwritten. A disabled user's existing sessions resolve to no principal on the
next request. Cookie-authenticated mutations require the configured Origin and
Host. API responses are private/no-store; forwarded headers never establish
identity.

The Admin surface is a separate bundle and API boundary (`/api/admin/*`). It
requires the operation's admin capability; `ADMIN_PANEL_ENABLED=false` disables
it. Deleting a conversation also deletes its turns, checkpoints, requests, and turn
jobs and is audited. A queued job can be cancelled and a running job can receive
a cancel request, both audited. Only empty collections (no sources or artifact
runs) may be deleted; the configured default collection is protected from
rename and delete. Source deletion and artifact revision deletion stay in their
owning ingest/artifact workflows because they own file and revision cleanup.
The last active admin cannot be demoted or disabled, and an admin cannot demote
or disable themselves.

The Debug surface is an admin API (`/api/debug/*`); it no longer has a bundle. An
admin creates an expiring `debug_sessions` row; the bearer token is returned once
and stored only as a digest. The token, carried in `X-Debug-Session`, scopes
validated, allowlisted overrides to that admin's debug requests. Secrets,
database/auth configuration, routing credentials, and provider keys are never
overridable. The override set includes research limits, the context cap,
operation/admission limits, and a bounded retrieval/fusion subset; a session's
system prompt is stored but research does not apply it. A conversation turn stores the validated override set in its immutable
input snapshot, so the worker reproduces the same effective settings. Debug
overrides never apply to Main users and never cross a workspace; the Main bundle
does not send the header.

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/api/session` | `mode`, `authenticated`, and verified `workspaceKey`, `displayName`, `email`, `role` when signed in |
| GET | `/api/auth/login` | Fixed IdP redirect; no client-selected return URL |
| GET | `/api/auth/callback` | Consume browser-bound state, set session, return to `/` |
| POST | `/api/auth/logout` | Same-origin session revocation and cookie clearing |
| GET | `/api/admin/overview` | Admin-only institutional counts |
| GET/PATCH | `/api/admin/users`, `/api/admin/users/{id}` | Admin-only user search/detail; role/status changes with audit |
| GET | `/api/admin/users/{id}/sessions` | Admin-only session metadata (no token hashes) |
| POST | `/api/admin/users/{id}/revoke-sessions` | Admin-only session revocation with audit |
| GET/POST | `/api/admin/jobs`, `/api/admin/jobs/{id}/cancel` | Admin-only job inspection and audited cancellation |
| GET | `/api/admin/sources`, `/api/admin/audit` | Authorized operational inspection |
| GET/POST | `/api/admin/telemetry/usage`, `/api/admin/pricing/schedules` | Authorized read-only usage, cost, cache, and price views; schedule mutation is admin-only |
| GET/POST/PUT/DELETE | `/api/admin/connections`, `.../{profile_id}`, `.../{profile_id}/secret`, `.../{profile_id}/diagnose` | Encrypted connection profiles: masked list, create/update, secret replace/remove, diagnostics |
| GET | `/api/debug/settings` | Admin-only allowlisted registry and defaults |
| POST/GET/PATCH/DELETE | `/api/debug/sessions`, `/api/debug/session` | Admin-only scoped override session (bearer token) |
| POST | `/api/debug/experiments` | Record a debug experiment for an authorized immutable request snapshot |

The advising collection is shared; uploaded sources, artifacts, revisions,
originals, and jobs use the verified issuer/subject workspace. Ownership filters
precede candidate limits and are rechecked before citation. Other-workspace or
unknown IDs return 404. Historical source rows migrate as shared because the
old schema recorded no owner; review that corpus before activation. Trusted
CLI retrieval without a workspace is an operator path, never an HTTP default.
Private generation requires evaluated profiles authorized for
`private_workspace` and every other required scope; environment-key fallback
is unavailable. Manual import/edit/export works without a model.

Ordinary OIDC responses redact prompt bodies, retrieval seam/contribution
diagnostics, provider details, and internal warnings/errors at the HTTP boundary.
The trace ID and numbered cited excerpts remain available for citation display;
uncited context slots are blanked without renumbering. Administrators and local
development retain full diagnostics. The same rule covers saved-turn replies and
request replays; internal immutable results retain the full trace. Invalid request
responses omit submitted values and validator context, including credentials.
Operational database and pool failures return a bounded 503 response; pool
checkout checks replace dead idle connections before handing them to a caller.

The browser waits for session resolution, hides signed-out data, clears memory
on identity change/logout/401, and lists/reopens persisted scoped artifacts.
Manual create/import cannot supply source authority. Revision saves retain
immutable references only for unchanged blocks/cells/HTML and mark changed
elements unverified.

### Operations, routing and tools

Each logical generation operation persists its first deadline, call count,
output cap, and token planning budget. Reservations commit before provider I/O.
Retries/tool turns share those limits; unknown usage stays reserved. Every
provider call is prepared with the reservation's per-call timeout, itself capped
by the operation's remaining seconds, so a request starts with a bounded timeout.
Usage persists before validation or cancellation discards output. Prompt reservations are conservative byte-based estimates, not
exact token counts or hard dollar caps; SDK inactivity timeouts cannot prove
remote computation/billing stopped.

Greedy generation sends temperature zero by default. An operator must explicitly
select `LLM_SAMPLING_POLICY=model_default` for models without that control and
explicitly configure reasoning effort. Profiles carry the same validated policy.
Requested output/timeout/policy/profile and observed usage are recorded
separately; model-default sampling is not described as deterministic.

Routing remains disabled until evaluated profiles are approved. Its narrow
standard route recognizes complete, short course-code lookup patterns; complex
signals take precedence, and ambiguous requests select the complex route.
A standard answer rejected for recoverable output integrity (missing/invalid
citations, empty output, or truncation) may make one complex attempt under the
same operation budget and retrieval snapshot. Refusals, provider failures,
timeouts, cancellation, stale profiles, and budget failures do not escalate.
Tool-enabled queries do not use this escalation. Every attempted profile is
fenced in deterministic lock order before final publication, and every attempt's
usage remains recorded. This escalation checks output structure, not semantic
support, and does not authorize cheaper routes.

`TOOLS_ENABLED=false` by default. Capable routes can expose the typed calculator,
exact selected-excerpt reads, and artifact staging. A sole terminal staging call
returns a complete validated candidate and never publishes. A persistent ledger
binds calls to operation/workspace, exact context/profile fingerprint, argument
hash, and total tool cap. Completed matching calls replay; changed, interrupted,
unknown, or concurrent executions fail closed. Arbitrary Python/JavaScript tools
are not exposed to models.

#### Advising tools

Tool-enabled grounded advising also exposes three read-only native tools when
the current numbered context contains current indexed atlas courses:
`advisor_explore_topics`, `advisor_read_course_requirements`, and
`advisor_plan_course_sequence`. Tool-enabled context headers include the opaque
chunk `resource_id`; citation numbers still follow the chunk's one-based position,
never its retrieval `source_slot`. All three tools require a nonempty
`resource_ids` list, checked against the exact current excerpt scope. The catalog
snapshot is loaded with named queries under the resolved collection and exact
source/locator pairs; its read transaction commits before provider I/O. No tool
opens another catalog search, writes a graph, or calls a model.

Topic exploration returns current department/topic paths, the full group's
`total_courses`, and only `supported_courses` from the selected excerpts.
`evidence_complete=false` explicitly identifies a partial evidence view; it does
not truncate or change the separate whole-group recommendations endpoint.
The model must not describe uncited members or treat a learned grouping as a
prerequisite, approved major plan, or career guarantee.

Requirements reads return deterministic AND/OR trees, raw requisites, current
citation numbers, parse status, and blockers. The complete raw requisite must
appear in the cited text for that course's exact locator. Only contiguous chunk
indexes with unambiguous text may be joined to establish coverage. Missing
coverage hides raw requirements and trees and yields
`requirements_evidence_missing`; invalid/missing persisted trees remain
unparsed. Tree restoration is bounded to 2,000 nodes and depth 64. A narrower
tool resource list cannot inherit requisite evidence from omitted excerpts.
When raw requisites are absent, conservative detection of requirement wording in
the indexed course description yields `description_requirement_unparsed` and
blocks sequence planning without creating graph edges. This detection is not
exhaustive, and it can also flag wording that needs human interpretation.

Sequence inputs contain up to 50 explicitly selected codes and up to 100
`completed_codes`. Completion is an unverified student assertion, disclosed in
`assumed_completed_codes`. The pure deterministic planner orders only selected,
supported courses. AND requires every branch; OR requires an already completed
branch or one explicit viable choice and otherwise produces a blocker.
Corequisites form concurrent bundles. Missing evidence, unparsed/invalid trees,
grade or standing conditions, unresolved alternatives, cycles, and blocked
dependencies are surfaced instead of guessed. Output `stages` are dependency
order; `complete` means that this scoped prerequisite ordering has no blockers.
The output always says `scope=prerequisite_order_only` and
`enrollment_eligibility_verified=false`. Degree rules, credit loads, offerings,
transfer/grade verification, and semester scheduling are not evaluated here.

A completed course satisfies a requirement for its campus equivalent: a
student who took `MATH_OX 111` at Oxford has taken what a `MATH 111`
requirement asks for. The equivalence changes only what is satisfied, never
what is planned; the student's own plan still reports the student's own
courses. Without the equivalence the planner behaves exactly as before.

The immutable request snapshot, including Boolean tree types and graph IDs,
participates in the durable tool fingerprint. Changed requirements or group
membership cannot replay a prior tool result under a matching identity. These
tools share the existing operation, cancellation, usage, and tool-call budgets.
They are independent over the same snapshot, so a provider may request all three
in one turn and then answer within two provider calls. A sequential
topics -> requirements -> sequence -> answer conversation needs
`OPERATION_MAX_CALLS` of at least 4; the default 2-call operation budget stops
its third provider attempt. A sequence request can call the planner directly
without a preceding requirement read.

The tools path spends provider calls on tool turns, so it needs more of them
than a plain answer does: the tools, then the answer, then a retry when a reply
runs out of output allowance. One operation call is reserved for that retry,
so `OPERATION_MAX_CALLS` of five leaves the tools two turns and the answer
two. With two calls the tools must all be requested in one turn and a cut-off
answer cannot be retried.

The tool-call budget is a fence, not a failure. When the model asks for more
tool calls than the operation allows, none of them run: the call is answered
with a refusal that says the budget is spent, and the model is asked to answer
from the numbered context and the tool results it already has. The same holds
when the durable ledger reports the budget spent, which an earlier provider
attempt on the same request may have done: the fence holds and the operation
still answers. A required deterministic tool that did not run is still
required, so an operation that needed one fails rather than publishing an
answer without it.

### Runs and dependent artifacts

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/api/runs/{id}` | Run state and exact published artifact revisions |
| GET | `/api/runs/{id}/events?afterEventId=` | Bounded persistent progress cursor |
| POST | `/api/runs/{id}/cancel` | Cooperative cancellation with publication fencing |

Successful run results and events retain `artifactIds` for compatibility and add
`artifactRevisions: [{artifactId, revisionId}]`, taken from the publication
transaction. The browser uses these pairs to open the generated revision even if
the artifact head later advances. Historical results without pairs can open the
current head only, and must not label it the exact generated revision. Public
revision pairs contain only valid UUIDs and no arbitrary event fields.

The limits response contains integer `maxCalls`, `totalTokenBudget`, and
`perCallOutputCap` from the same settings used by server plan validation. Client
preflight checks the requested units and repair allowances against these bounds.
Prompt reservations also consume the token budget, so passing preflight does
not guarantee completion; a settings change may still cause a server 422, and
the client retains the submitted plan for review.

The final worker transaction fences lease/cancellation, profile revision,
operation deadline/usage, and expected artifact revision with publication and
terminal success. Late results cannot publish after cancellation or expiry.
Artifact-worker recovery fails closed once a provider attempt exists: an expired
job cannot repeat that call, including when a measured result was not durably
checkpointed. Late provider-reported usage can settle an unknown reservation
once, while the terminal job still rejects publication.

### Saved conversation contract

`/api/query` remains stateless and compatible. Private conversations add:

| Method | Path | Behavior |
| --- | --- | --- |
| POST | `/api/conversations` | Create with `{title}` |
| GET | `/api/conversations` | Active conversations; `archived`, `limit` (default 500, max 500), and `offset` select a page |
| POST | `/api/conversations/{id}/archive` | Reversibly remove from the active 500-conversation quota |
| POST | `/api/conversations/{id}/restore` | Restore when active capacity still exists |
| GET | `/api/conversations/{id}?after=&limit=` | Metadata and up to 200 immutable turns after a sequence |
| POST | `/api/conversations/{id}/turns/stream` | Atomically queue one advising turn; durable request replay |
| GET | `/api/conversations/{id}/turns/{requestId}/events?afterEventId=&limit=` | Owner-scoped stored progress; reconnect without generation |
| POST | `/api/conversations/{id}/turns/{requestId}/abandon` | Settle an unknown/pending request and fence late completion |

Metadata fields are `conversationId`, `title`, `lastSequence`,
`pendingRequestId`, `contextEpoch`, `contextBoundarySequence`, `contextResetAt`,
optional `archivedAt`, `createdAt`, and `updatedAt`. The 500-conversation cap
counts active conversations only. Archive refuses a pending turn or pending
summary and never destroys turns; restore rechecks capacity atomically. Turns carry `sequence`,
`requestId`, `role` (`user|assistant`), `text`, `status`
(`input|answer|refusal|history|failed|abandoned`), `evidence`, optional
`artifactRun` (`{runId, kind, title, purpose}` when the answer started one),
optional `artifactNotice` when admission failed, and `createdAt`. Publication
admits that dependent run in the same transaction as the turn; a summary run is
ignored when `advising_summary_export` is off.
User evidence preserves requested inputs and effective collection/source scope,
retrieval query, and full exact artifact revision specs. Assistant evidence
preserves exact cited context, actual citations, trace identity, and any saved-turn
references independently of mutable indexes.

A terminal execution or publication failure settles the pending conversation
request through the composed worker's failure hook and clears only that
conversation's pending pointer. Housekeeping and backup also settle requests
whose bound job is terminal or missing, or whose synchronous deadline has
passed; live queued/running work is never reconciled away.

A turn request extends `QueryRequest` with UUID `requestId`, integer
`expectedSequence`, optional `artifactReferences`
containing `{artifactId, revisionId}` pairs, and an optional `persona`
(`swoop|dooley`) that selects this turn's voice. Replay of an identical settled
request returns its recorded result without another model call. A changed input,
concurrent request, or unknown pending outcome returns 409. Abandoning cannot
refund an already-started provider call; usage is still accounted before output
is discarded.

Stream start returns `conversationId`, `requestId`, `jobId`, and job `state`.
Matching stream replays inspect the bound job before loading new context;
changed fingerprints conflict. Enqueue freezes the context and selected
source index revisions with the immutable user turn in one transaction. Jobs
allow one attempt, so reconnect or lease recovery cannot initiate another
provider call.

Events return `events`, `nextEventId`, `requestState`, `jobState`, and `done`.
Each event includes `eventId` and a whitelisted `type`: `stage` or `state`. Pages contain at most
100 raw stored events; cursors advance past filtered events too. Event reads
expose no provider error, credential, tool argument, or arbitrary raw payload.
Citations come only from the final saved turn. Validated completion must save that turn with job
success under the lease, cancellation, sequence, source, profile, and operation
budget fences. Ambiguous started calls require inspection or explicit abandon;
they retain unknown usage reservations. Research keeps one durable tool ledger and usage budget per turn.

Native SDK streaming and the default local provider use their own incremental
decoding paths. `hf-local` uses a bounded Transformers text-stream queue and a
single generation thread. Completion requires `generate()` to return; an early
streamer end signal cannot publish an unfinished result. Closing requests
cancellation through the stopping criteria; a model forward pass may outlive the
short join grace, so this is cooperative cancellation rather than a hard process
kill. Timeout usage is measured only after generation returns exact token
counts; otherwise it remains unknown. A per-process model/device slot serializes
synchronous, chat, and streamed generation. The underlying call holds it until
returning or raising, including after a caller closes or times out. Waiting
respects cancellation and the generation deadline; expiry starts no new call.
This does not bound model loading. A returned result is checked against the
deadline even if the model did not invoke its stopping criterion; late text is
withheld while exact measured usage is retained.

Omitted `sourceIds` inherits the last advising selection; `[]` remains empty and
explicit null resets to all authorized sources. Research reads the saved
transcript itself (at most 6,000 bytes of it, student messages kept ahead of
long replies) and pages older turns with `advisor_read_conversation`; see the
[working space](#conversation-working-space). The question reaches research
unchanged. Historical citation numbers and prior answers never become current
institutional evidence. `CONVERSATION_CONTEXT_MAX_BYTES` caps the transcript
plus referenced artifact revisions one turn may carry.

Normal answers expose `claims` as
`{text, citationChunkIds, reviewStatus:'unreviewed'}`: paragraph review units,
not proven facts or atomic claims. Review-unit extraction retains every nonempty
paragraph, including uncited units with an empty citation list; malformed
references cannot silently remove text from review coverage.

### Governance and policy routes

| Method | Path | Contract |
| --- | --- | --- |
| POST | `/api/feedback` | Owner's current vote on a response |
| GET/POST | `/api/feedback/triage` | Reviewer triage with expected revision |
| POST | `/api/feedback/promotions` | Redacted eval-candidate promotion |
| POST/GET | `/api/privacy/exports`, `.../exports/{id}/download` | Workspace export; token-gated download |
| POST | `/api/privacy/deletions`, `.../deletions/{id}/resume` | Fenced, resumable owner deletion |
| POST | `/api/admin/prompts`, `.../{versionId}/approve`, `.../fixtures`, `.../{versionId}/promote` | Immutable prompt versions; human approval before promotion |
| GET | `/api/admin/alerts` | Alert probe readings |
| GET/POST | `/api/admin/sources/{id}/review`, `.../proposals`, `.../proposals/{pid}/approve`, `.../proposals/{pid}/reject`, `.../lifecycle`, `.../evidence` | Source review lifecycle and revision evidence |
| GET/POST | `/api/admin/programs/{id}/inspection`, `.../rules/draft`, `.../rules/{releaseId}/approve`, `.../publish`, `.../reject` | Program rule release review |
| GET/POST | `/api/admin/courses`, `.../courses/{code}`, `/api/admin/course-changes`, `.../conflicts`, `.../{id}/preview`, `.../{id}/publish`, `.../{id}/reject` | Course maintenance changes |

## Governance and operations

### Roles and feature policy

The two session roles are student and admin. Authenticated workspace routes
require the corresponding read/write capability. Worker entry and publication recheck persisted role/status; short shared publication locks
serialize that decision against role changes.

A workspace belongs to its student. No staff role reads another user's chat,
artifact or record: workspace routes require ownership, and a caller-supplied
workspace key is not authorization. Feedback triage shows the answer a student
chose to flag, and nothing else crosses workspaces.

Each feature is one setting in `config.py`. Process settings are ceilings over
debug and profile settings, and research also requires tools. HTTP and worker
execution read them through `auth.capabilities.execution_settings`, which also
rechecks that the workspace may still run. Policy and ownership denials are
terminal job failures.

### Source review

A reviewer proposes, rejects, approves, deprecates, or replaces a source through
the admin review surface. Approval is pinned to the expected metadata revision;
a stale revision keeps the typed draft. The worker consumes source-invalidation
events once under a lease. A resolved gap whose source appears in that outbox is
ineligible as soon as the event exists, before consumption finishes. An
identical program reimport keeps saved releases and reviews.

### Feedback, experiments and prompt versions

Response feedback keeps one current vote per owner and response; a different
vote replaces that row's current flag. Only the owner may submit a vote; a staff
role has no route onto another user's response. Submission verifies a persisted
response's trace ownership and returns 404 for unknown or other-workspace IDs.
The public trace ID is the vote identity; a response UUID aliases that same
revision chain, and current vote counts are owner-scoped. Feedback is not tied to the original
result, so it remains readable when that result or a depended-on source becomes
stale. A reviewer with source-review authority records an issue type and a
triage transition. Missing evidence on a negative vote opens a gap investigation
and does not write a course or prerequisite fact. Provider, explanation,
privacy, and UI issues stay separate and do not open that gap. A stale triage
revision is rejected and the reviewer's note is left in the draft. An eval
candidate stores only a redacted prompt, expected answer, and optional feedback
id. Promotion deduplicates that digest, rejects another collection's trace, and
marks the candidate stale when the pinned source index moves unless the reviewer
sends an explicit re-review. The candidate has no workspace, comment, or student
history, and a request that includes student history is rejected.

A debug experiment records a new id for an authorized immutable request
snapshot. Replaying the saved conversation request does not create an
experiment, and the experiment is not appended to the student conversation. A
pending or unknown provider outcome is not replayed. The stored snapshot keeps
the query and scope pointers and drops secret-bearing fields.

Prompt text is an immutable version identity; different text cannot reuse a
version id. Promotion stays blocked until a human marks the version approved and
a current eval fixture is present. No model call approves or judges the release.
The newest promoted version named `grounded-answer` replaces the built-in
grounded-answer system prompt (a debug-session prompt still wins); each response
row records the prompt that produced it as `registry-<digest>`,
`debug-override`, or the built-in prompt version.

### Usage, cost and quotas

Model-call telemetry includes research and artifact attempts. Provider-reported token counts with unreported cache use are
conservative tariff estimates when cached and ordinary input prices differ.
Cache-share denominators include only calls reporting cache counts, and
reporting coverage stays visible. API summaries and breakdowns expose
`costCurrency`/`costCurrencies`; mixed currencies have no combined monetary
total. Costs are tariff calculations, not reconciled provider invoices. Model and
operation breakdowns obey the same filters as totals.

Usage totals keep a known portion when some calls are priced and others are
not. The dashboard headline stays Unknown while any call is unpriced or the
currency cannot be summed; an all-unknown set never becomes a zero total. Cache
ratios are cache measurements, not answer quality.

A stored quota of zero stays zero. Generation admission settles one query charge
per request id in the same transaction as the queued turn. A rejected start,
including a stale sequence or a missing source, does not charge. Replaying an
admitted stream does not charge again, and an unknown provider outcome of an
admitted job stays charged. Admission resolves the same user/workspace/cohort
policy as the effective-quota read. Quota checks and increments serialize per
workspace, including the first empty bucket; opening the policy list never
overwrites an administrator's limits. Policy mutations and their audit entries
commit together. Alert probes that fail or have no source stay unknown rather
than a healthy zero, and one failed SQL probe does not abort the next reading.
Deployed alert delivery and legal retention are outside this behavior.

### Privacy export and deletion

A privacy export inventories conversations, artifacts, research, gaps, sessions,
feedback, and jobs. The create
response reveals the download token once; later list and detail responses omit
it. Download requires the owner session and that token, and it expires. The
manifest digest is the checksum of the stored bundle.

Deletion fences the workspace and removes local artifact originals and private
upload bytes before deleting owned rows, including the workspace's uploaded
sources and their chunks (the inventory counts them). A failed delete stays resumable and does not write those
files back. A tombstone blocks later private record, conversation, feedback and
artifact writes, new jobs, and worker execution/publication. Short store writes
serialize with fence creation; job cancellation follows the committed fence to
avoid reversing job-publication locks.

### Persistent backup and recovery

The logical backup includes the complete application database plus checksummed
raw uploads, immutable Office originals and Atlas capture envelopes referenced by
that database snapshot. It preserves conversations, citation snapshots, artifact
revisions, jobs, tool state, encrypted profile ciphertext, and
unknown usage reservations. Unreferenced files and model caches are excluded.
Authentication, profile-encryption, and sandbox transport keys remain external
secrets and must be restored separately using the same configuration.

Stop writers and workers before confirming maintenance. Creation uses an exported
repeatable-read Postgres snapshot for both the named reference queries and
`pg_dump`; PostgreSQL client/server major versions must match. Before the read-only snapshot, creation reconciles only pending conversation
requests whose bound job is already terminal/missing or whose synchronous
request has outlived its deadline; it never settles live queued/running work.
The readiness check then refuses remaining live work, naming the blocking kinds
and sample IDs, including summary checkpoints,
and intents persisted before a provider reservation.
Settled unknown usage remains durable backup data; it does not justify retrying
an ambiguous call after restore. From `backend/`:

```sh
python -m scripts.backup create --backup ../backups/advisor.zip --maintenance-confirmed
python -m scripts.backup restore --backup ../backups/advisor.zip --database-url "$FRESH_DATABASE_URL" --data-dir ../restored-data
```

Restore requires an empty target database and a new, absent data directory;
it never overwrites a running installation. Archive paths, symlinks, checksums,
and referenced files are verified; database paths are rebased to the fresh
directory. Database restoration uses a single transaction. A subsequent file or
reference failure leaves a failed fresh target that must be discarded, not used
as a partial installation. Round-trip tests cover raw files, revisions,
conversations, shared file references, unknown reserves, checksum damage and
path traversal; production Linux restore, rollback, scheduling, retention, and
monitoring are deployment acceptance work.

`scripts.restore_consolidated BACKUP --data-dir NEW_DIR` builds a separate
embedded database from a verified archive. It restores and upgrades an isolated
reference using its genuine migration path, applies the immutable baseline and
subsequent release migrations to a second database, and copies the upgraded
application data while keeping the fresh path's own migration records. Copying
the upgraded reference preserves later dropped tables/backfills; never copy a
pre-upgrade dump into a post-upgrade schema. Table row counts/fingerprints,
every foreign key, final schema catalogs, and source current/origin state must
match the upgraded reference. Referenced raw/original files are independently
copied from the checksummed archive and database paths are rebased. The
reference is dropped after validation and the new server is stopped cleanly. The
original database is never opened. A failed target must not be used or
overwritten; retry in a new directory. Switching the API or worker to the new
database is an explicit operational step.

## Platform requirements

These requirements govern the provider, job, artifact, product and deployment
layers. Where code does not yet meet one, the requirement still applies.

### Providers and routing

- The provider Protocol has typed requests/results, structured output, tool
  calls, streaming, finish reasons, typed errors, and per-attempt usage, with a
  compatibility wrapper for the plain chat call. Concrete providers and SDK
  clients stay confined to their factories and are wired once at startup.
- Admin-managed OpenAI, Anthropic, Google/Gemini, local HF, and explicitly
  configured OpenAI-compatible connections store server-side credentials
  encrypted with an environment-provided master key, and expose masked profiles,
  rotation, diagnostics, model capabilities, and data permissions. Credential
  absence and credential-read failure are different states. Each saved profile
  owns its own settings editor and credential-replacement draft: changing a
  profile's provider clears provider-dependent fields (account id, base URL) and
  aligns decision-only roles, and a credential replacement never carries another
  profile's unsaved draft.
- Versioned routing configuration (`configs/routing.toml`) rejects unknown keys.
  Roles are standard answering, complex reasoning, fast generation, and discrete
  decisions. Route by task, difficulty, required capabilities, approved data
  scope, and measured quality; prefer the stronger route when classification is
  uncertain. Cheaper routes must pass held-out semantic evals against the
  stronger baseline.
- The typed decision interface covers predicate, choice, and score tasks, with
  native OpenAI Decisions and Cloudflare Clef adapters and a structured
  classifier fallback. Model catalogs, IDs, and prices are configurable and
  dated. Decision models never grant access or infer/edit prerequisites.
  Connection/model settings are pinned for the logical operation, recording any
  fallback. Retries, repairs, and continuation share one request, time, and
  token budget. Every attempt is recorded before validation or rejection,
  including failed, cancelled, and late results. Missing usage remains
  explicitly unknown; estimates are distinct from provider measurements. A hard
  concurrent spending cap requires atomic reservations, not a check of an
  earlier ledger.

### Tools, jobs, and evidence

- The application owns the sequence: authorized inputs, retrieval, routing,
  generation/tool execution, validation, then persistence. Typed tools expose
  source inspection, retrieval, deterministic calculations, document/workbook
  operations, and rendering. Models receive scoped
  resource IDs, not arbitrary host paths or credentials.
- Conversations, responses, claims/citations, immutable artifact revisions,
  files, runs/jobs, model calls, and tool executions persist through
  append-only migrations and named queries. Revisions require an expected
  parent; retries are idempotent. Input revisions and source provenance persist
  so edits cannot silently change the material an answer cites. Generated output
  is never promoted automatically into institutional facts or the prerequisite
  graph.
- Worker leases, heartbeats, retries, cancellation, and terminal errors persist.
  No database transaction is held during extraction, model calls, or rendering.
- Answers publish only once validated; failures and cancellations are distinct
  terminal states.
- Conversation context covers every retained turn exactly once through raw
  history or a successful summary with a coverage boundary. Failed summarization
  cannot advance that boundary. Citations and artifact revision IDs are
  preserved; summaries aid context and never become factual evidence. Follow-ups
  resolve the current topic and selected sources before retrieval; questions
  about the conversation use conversation history rather than unrelated readings.

### Native artifacts, imports, and sandbox

- Create, preview, export, and conversationally revise Markdown, Word documents,
  HTML, and Excel workbooks; import and revise existing DOCX and XLSX files.
  Keep originals and immutable revisions with provenance.
- Typed document blocks cover paragraphs, lists, tables, and headings; typed
  workbook structures cover sheets, cells, formulas, styles, and basic charts.
  Two visual blocks, `diagram` (nodes in ordered rows, directed edges) and
  `chart` (bar or stacked bar), are drawn by fixed code as inert SVG in HTML,
  as Mermaid and tables in Markdown, and as tables in Word. The writer model
  cannot emit them: a term plan gets a course map built from the sequence
  planner's prerequisite pairs, and a major-switch ("what if") request gets a
  chart and line tables from `match_reported_courses`, which says where a
  course is named, never that a requirement is met.
- Common grounded artifacts are code-built templates
  (`generation/artifact_builders.py`), not free generation, so a weak model
  only has to name the program. A requirements checklist, program overview
  (with a prerequisite map from the sequence planner), two-program comparison
  and credit tracker are filled from the program's header facts and raw
  lines, each block citing the chunks behind it. The model's one remaining
  part is to pick up to three existing catalog sentences by number for a
  "From the catalog" box; the artifact is complete without it. Credits shown
  to a student are only those a course record states. A program overview is
  built only for a guide, report or page request; a narrower question about a
  program, or a request whose program cannot be resolved, uses the
  outline-and-write path.
- One server-owned theme (`artifacts/theme.py`: Emory navy and gold, card
  sections, checklists, light and dark) styles the document preview, HTML
  export and pages; Word exports use the same navy headings and table headers.
  Preserve real newlines, literal heading text, currency, and worksheet order.
  Intent distinguishes creating, inspecting, summarizing, and editing, including
  mixed requests such as a document containing a table. Format/count constraints
  are not retrieval keywords. Large outputs are bounded units with checkpoints.
- python-docx/openpyxl handle supported transformations; isolated LibreOffice
  handles pagination, preview, and formula recalculation. This does not promise
  lossless arbitrary Office editing: detect unsupported features before
  revision, explain limitations, retain the original, and reject destructive
  rewrites. Macros, external connections, and full desktop Office/add-in editing
  are out of scope. Formulas are verified after recalculation; formula strings
  alone are not evidence of correct values.
- Preview and export the same chosen revision or explicitly identified current
  draft. Saving failures retain the draft and block operations requiring a saved
  revision. Repairs retain already valid units. Exports include applicable source
  legends, correct MIME type/extension, and a visible browser download outcome.
  Import containers/XML and output files have bounded sizes and decoded content.
- Office conversion and HTML screenshots run in disposable Linux containers
  with fixed dependencies, bounded CPU/memory/runtime/output, approved
  input/output files, and no network, secrets, database access, privileged
  execution, or Docker socket. Production uses a separate sandbox host with
  gVisor isolation and refuses those jobs when that isolation is unavailable.
  Network tooling is deferred.
- Interactive (script-enabled) HTML stays disabled until a separately verified
  containment boundary passes browser tests; CSP alone is not evidence of
  network or navigation containment.
- HTML visual review is opt-in and advisory. The dedicated sandbox worker
  renders the candidate in a disposable Chromium container with no network, a
  read-only root filesystem, and JavaScript disabled; only the bounded PNG
  returns. The app sends it to a connection profile that declares the `vision`
  capability and allows one bounded, schema-validated HTML correction. The
  writer does not need vision: with routing enabled, any evaluated profile that
  declares it can review; with routing disabled, `LLM_VISION=true` marks the
  statically configured provider. The request includes the current HTML, so a
  revision can keep facts and course codes the screenshot cannot show, and a
  rejected revision is retried once with its validation reason. The screenshot
  is not persisted or published; the visual verdict and screenshot digest are
  artifact provenance. A missing browser image, a missing vision capability, or
  a failed review leaves the original candidate publishable; no browser runs in
  the API or worker process.

### Product, access, and deployment

- The UI covers source upload, progress/errors/quality warnings, locator views,
  recommendations, artifact workspace, revisions, conversation history, and job
  progress. Answers stream and status updates stay active through long jobs,
  with no fifteen-minute polling cutoff. Stale completions are ignored after
  switching sources, conversations, revisions, or connection profiles.
- The advising corpus is shared while user workspaces stay private. Access and
  explicit source scope apply before every candidate limit, model/tool call,
  file download, and job action. An explicitly empty selection does not mean all
  sources. User-supplied document facts are attributed separately from
  institutional advice.
- Local development uses one loopback-bound development identity without
  sign-in. Public student mode requires authentication; school OIDC/SAML
  approval, credentials, and activation are external dependencies.
- Deployment uses a Linux app host plus a separate sandbox host (the Azure base
  in `infra/` and `deploy/`; see
  [plans/azure-hosting-requirements.md](plans/azure-hosting-requirements.md)),
  with configuration, migrations, health checks, monitoring, backups and a
  proven restore, rollback instructions, and the school-auth handoff before
  students use the product.
- Student-scale capacity (about 6,000 students) is demonstrated on one 64-core
  host with simulated model latency: 300 simultaneous turns pass the Tier 1
  gate (p95 first progress 4.4 s, p95 full answer 26.1 s) and 6,000 complete
  5,969 with no lost jobs. The workload assumptions, gates and the remaining
  deployed-stack run are in [plans/scale-6000.md](plans/scale-6000.md).

Release evidence includes all backend tests with real DB tests and zero skips,
Ruff, frontend typecheck/build, and browser tests for substantive UI behavior.
Semantic answer quality is tested separately from citation/schema validity; an
LLM judge is a review aid, not ground truth. Paid live provider evals need an
agreed budget.

## Measurement

The eval set is the contract.

Eval set. 30 to 50 real questions in user voice, each with manually verified
supporting passages, frozen in `data/eval/retrieval.jsonl`. Each case names
expected `(source filename, exact locator label)` pairs, never chunk IDs;
"page 1" does not match "page 12". Adding questions is fine; editing existing
ones requires re-baselining.

`scripts/eval_retrieval.py` reports recall@k per seam and fused, at the same
k, and whether fusion beats the best single seam (strictly). A case whose
expected source/locator doesn't exist is reported as `unresolved` and
excluded, never counted as a pass.

Decision rules:

- Fusion must beat the best single seam, or be simplified.
- Each seam must beat the funnel without it, or be turned off.
- Every change lands with an eval delta against the previous config. A
  regression blocks merge.

## Learning loop

The system should answer more from the corpus over time. The mechanism is gap
capture: unanswered questions become work items, and resolved work items
enter the corpus through the normal ingestion pipeline. The system learns by
accumulating sources, never by caching answers (a cached answer has no
locator and would turn a wrong answer into permanent "knowledge").

1. **Gap detection.** Retrieval refusal or generation withholding records a
   typed gap. Provider outages, cancellation, and stale-profile failures do not
   imply missing corpus material. Low-score capture remains disabled until
   absolute relevance is calibrated.
2. **Gap capture.** A private workspace/collection queue deduplicates query text
   by Unicode/case/whitespace while preserving numeric punctuation. Exact source
   selection is part of identity; null and empty selections stay distinct.
   Trace/event identity prevents duplicate observations. Open gaps appear oldest
   first, up to 100 records; metrics cover the whole authorized queue.
3. **Resolution (human-only).** An explicit resolution checks expected revision
   and accessible, indexed, same-collection sources with locators and chunks.
   A restricted original scope must contain every selected resolution source.
   The note and source IDs record human attestation, not factual verification.
   That check is a point-in-time snapshot of indexed, current sources and does
   not lock those rows through commit. A later reindex or replacement leaves the
   attestation readable and makes dependent reviews ineligible through the
   source-invalidation outbox, including before the consumer finishes. A later
   failure reopens the gap and preserves the prior resolution audit.
4. **Promotion.** New material enters through normal ingestion; cached model
   answers never become sources. Prerequisite facts change only through the atlas.

`GET /api/gaps?collectionId=` returns `{gaps,metrics}`; each gap exposes `gapId`,
`collectionId`, original `query`, `sourceIds`, `state=open|resolved`, `revision`,
occurrence/recurrence/successful-recurrence counts, first/last-seen timestamps,
and nullable `resolution:{sourceIds,note,resolvedAt}`. Explicit
`POST /api/gaps/{id}/resolve` takes `{expectedRevision,sourceIds,note}`; source IDs
must be 1–20 unique UUIDs and notes are limited to 1000 characters. Other-workspace
IDs return 404 and stale state/revision returns 409.

`metrics` contains `repeatedGapObservations`, `successfulRepeatedObservations`,
and nullable `recurrenceRate` (successful repeats divided by all repeats; no
repeats gives null). Only existing gaps receive successful recurrence observations;
these never resolve a gap automatically. The API records successful retrieval
after final answer validation/publication; this measures structural recovery,
not semantic answer accuracy. Gap-storage failure preserves an already-published
answer and reports a bounded trace warning.

## Layout, commands and review

The repository layout, setup and test commands, dependency pins (including the
exact `transformers`/`sentence-transformers` pins and the Granite trusted-loading
rule), and the review rules (no model in the prerequisite path, no TOC, every
seam filters `indexed`, no inline SQL, D3 IDs, zero skipped DB tests, `ruff`
clean) live in [`AGENTS.md`](../AGENTS.md). This document is the design and API
contract; it does not repeat them.

## Appendix A: failure modes from the prior system

This appendix adopts relevant lessons from the prior project's bugs and
reference documents. Historical statuses describe Stacks, not Emory; the rows
below are the guards and acceptance checks this project applies.

### Guards and their limits

- **Page identity and chunk size:** D4 keeps each chunk inside its locator;
  D5 bounds chunks. PDF offsets use the same joined text as extraction, and
  empty chunks are dropped. Corrupted fonts/digits, missing spaces, and scanned
  pages are not repaired.
- **Source identity:** model context carries source filename and locator label.
  Author metadata is not extracted; filenames must not be treated as authors.
- **Vector compatibility:** model/dimension filters and write validation prevent
  incompatible vectors from being scored together.
- **Relevance and scope:** embedding and fusion floors exist; a weak keyword set
  is not stretched to 1.0. Explicit source scope is enforced before
  ranking/limits, including an empty selection. Semantic refusal quality and
  real-corpus relevance calibration are measured, not assumed.
- **Duplicates:** fusion deduplicates identical selected text, not arbitrary
  overlaps or all duplicate passages at ingest.
- **Configuration and ingestion failures:** the shell environment wins over the
  .env loader deliberately. `error_message` is stored, failed sources are not
  citable, and SourceDoc exposes errors and extraction warnings to the frontend.

### Acceptance checks

| ID | Reported failure family | Required behavior and evidence |
| --- | --- | --- |
| A01 | Multi-page passages, wrong quote/OCR page, mixed scans, hidden extraction failure | Preserve exact page identities and expose per-page coverage/quality. Check real mixed PDFs, corrupt fonts/digits, blank and header-only pages, spaces, and controls. Bound the upload/decoded size. Never silently claim complete extraction. |
| A02 | A blank page or one OCR error rejects an entire batch; giant low-yield OCR calls | If OCR becomes justified, use bounded page batches with explicit page IDs, distinguish legitimate blank from failed extraction, retain usable pages, and show warnings. Ambiguous page mapping fails that unit. OCR uses the same shared budgets and usage accounting as other calls. |
| A03 | Duplicate passages and failed reindex damaging good sources | Deduplicate at the appropriate stage without losing provenance. Build replacement data outside long transactions; publish only if its expected source/index revision is current. Failed or stale replacements retain the last good index and citation snapshots. |
| A04 | Wrong reading, Week 3/exam labels and output counts searched as topics; Table 2.2 misses | Resolve named files, explicit source selections, conversation references, and artifact targets separately from semantic queries and formatting. Verify a selected reading beats unrelated material, empty scope remains empty, and numeric/table references are found. |
| A05 | Unrelated hits and refusal sources, false follow-up refusals, garbled numeric answers | Calibrate relevance on real questions, including keyword-only misses. Resolve follow-ups using grounded context and original source identity. Refusals show no claimed supporting citations. Suspicious source text cannot become confident guessed facts. |
| A06 | Every retrieved passage listed as used, empty panels, malformed/reversed markers, author misattribution | Keep numbered context stable and parse only actual citations; reject malformed/out-of-range/reversed references. Clicking citations opens the exact source/locator with line breaks. Preserve prior cited material through revisions; test author/filename distinction and semantic support manually. |
| A07 | Provider filter text treated as prose; dropped connection missed by English-message retry | Normalize adapter errors and finish reasons into typed results; retry eligible transport errors by type within the shared budget. Blank, filtered, and incomplete output cannot become a validated answer. Treat an intentional grounded refusal separately from infrastructure failure. |
| A08 | 2048-token truncation, 16k reasoning for tiny tasks, 600-second billed result discarded, missing usage | Plan context/output budgets by task and capability. Bound the whole operation, including repairs/fallbacks; handle truncation without concatenating arbitrary partial JSON. Persist usage for every attempt before discarding output; label unknown/estimated measurements and account for late cancellation. |
| A09 | Dropped turns between summary and recent messages; silent failed summaries; 600-character history and artifact titles only | Persist raw turns and summary coverage boundaries. A failed summary does not erase turns. Context selection retains citations and exact artifact revisions, reports limits, and uses conversation history for questions about the conversation. Summaries are not authoritative sources. |
| A10 | Keyword artifact guessing; essay-with-table becomes spreadsheet; summarize/notes request creates or edits wrong document | Validate intent and target revision before dispatch. Test creation, inspection, summary, and revision separately, including mixed structures and ambiguous named targets. Switching contexts cannot redirect an in-flight write. |
| A11 | Collapsed lines/lists/tables; currency interpreted as math; heading/title edge cases | Use typed blocks and preserve structure through storage, preview, export, and reopen. Cover dollar amounts, literal #1 Priority, one-line headings/documents, long titles, multiline cells, and pasted content. No ad hoc splitting of structured text. |
| A12 | Oversized generation accepted though it cannot fit; repair discards good units | Validate size/count against a generation plan, checkpoint bounded units, and repair only invalid units with bounded retries. Preserve accepted units and visible failure status. Do not clip valid content to satisfy a schema silently. |
| A13 | Imported Office preview falsely treated as a full editor; partial capture and wrong source document | Detect supported import features and partial content, preserve originals, and verify representative DOCX/XLSX round-trips and rendered pages/sheets. Unsupported content cannot be silently flattened or deleted. Inspect the selected document/revision, not a previous Word or Excel context. Full Office/add-in capture is outside this release. |
| A14 | Unsaved edit stuck or lost; export uses older saved content; unclear workspace labels | Serialize saves, use expected-parent checks, retain failed drafts, and prevent stale saves from replacing newer revisions. Export identifies exactly which draft/revision it uses. Label artifacts by title/type/revision, not internal question numbers. |
| A15 | Silent export to app/home folder, saved-page-only export, filename/overwrite/bytes defects | Offer export from the artifact workflow, return correct bytes/MIME/extension, and make the download outcome visible. Verify exported current content by reopening, formulas after recalculation, and source legends; never announce an unverified destination. Desktop file-dialog mechanics are not copied into the web app. |
| A16 | Upload says No sources yet, wrong Auto type, no progress/page/quality data, confusing Reindex/sort | Distinguish empty, uploading, indexing, partial, failed, and indexed states with actionable errors and stable documented sorting. Auto uses actual format detection. Explain reindex behavior and show extraction coverage rather than implying a count proves quality. |
| A17 | Long spinner, polling stops after fifteen minutes, pending input ignored, panels clip answers/cells | Persistent job progress stages; recover event/poll connections until settled or unmounted. Verify slow jobs beyond fifteen minutes, keyboard/IME/pending input, narrow layouts, wrapped cells, focus, and source-panel behavior in the browser. |
| A18 | Missing keychain disables all settings; bigger-model configuration unavailable; stale provider selection | Server-side profiles avoid dependence on a user's OS keychain. Distinguish absent credentials from unreadable secrets, diagnose the selected route, keep available providers usable, and reject completions bound to an obsolete connection/context. Verify env precedence and explicit routing configuration. |
| A19 | Structurally valid output mistaken for factual or product correctness; omitted bugs in the docket | Each adopted family has regression checks and product/semantic evidence appropriate to the feature. Include real app/export checks; historical "fixed in code" is not release evidence. |
| A20 | New native code/interactive HTML and imported files introduce execution risks | Exercise sandbox boundaries, scoped files, malicious XML/ZIP/HTML/code, resource limits, no network/secrets, and private workspace access. Verify failure when production isolation is unavailable. These are new feature acceptance checks, not claims about the old report. |

### Lessons intentionally outside the release

Quiz grading, answer-key balancing, mastery/student memory, slide-specific
navigation, Companion/Office insert/replace, .course archives, desktop file
pickers, and OS keyring polling are not Emory features. Their relevant lessons
about immutable inputs, bounded repair, layout, revision selection, progress,
and error visibility are adopted above; their product mechanics are not. PPTX
and full Office editor fidelity need a separately scoped decision. The
deterministic prerequisite graph and hand-written similarity nudges remain
mandatory regardless of any source document's contrary historical design.
