-- Research advising persistence (migration 037).
--
-- A research run owns one logical investigation: its pinned scope manifest, its
-- bounded working state, the evidence it actually read, and the validated final
-- decision. All of it is workspace/turn private, never global student memory.
--
-- Two rules these queries exist to support:
--   * Evidence IDs are server-issued and stable within a run. Replaying a cached
--     tool result must restore the same IDs, so evidence insertion is
--     idempotent on (run_id, evidence_id) and the caller verifies the digest
--     rather than silently overwriting a different one.
--   * State updates use optimistic concurrency on state_revision, so a
--     superseded tool round cannot overwrite a newer one.

-- name: insert_research_run
INSERT INTO research_runs (
    run_id, operation_id, root_trace_id, workspace_key, collection_id,
    conversation_id, conversation_request_id, scope_manifest, scope_digest,
    prompt_version, config_version, state_revision, state, status, stop_reason
) VALUES (
    %(run_id)s, %(operation_id)s, %(root_trace_id)s, %(workspace_key)s, %(collection_id)s,
    %(conversation_id)s, %(conversation_request_id)s, %(scope_manifest)s, %(scope_digest)s,
    %(prompt_version)s, %(config_version)s, %(state_revision)s, %(state)s,
    %(status)s, %(stop_reason)s
)
RETURNING run_id, created_at;

-- A checkpoint becomes reusable only with its published assistant turn.
-- Failed/abandoned requests and other workspaces never seed an investigation.
-- name: research_conversation_checkpoint
SELECT r.run_id, r.state, r.scope_manifest
FROM research_runs r
JOIN conversations c ON c.conversation_id = r.conversation_id
JOIN conversation_turns t ON t.conversation_id = r.conversation_id
    AND t.request_id = r.conversation_request_id AND t.role = 'assistant'
JOIN conversation_requests q ON q.conversation_id = t.conversation_id
    AND q.request_id = t.request_id
WHERE c.conversation_id = %(conversation_id)s AND c.workspace_key = %(workspace_key)s
  AND r.workspace_key = %(workspace_key)s AND r.collection_id = %(collection_id)s
  AND t.sequence > c.context_boundary_sequence
  AND t.status = 'answer' AND q.state = 'completed' AND r.state IS NOT NULL
  AND r.status IN ('completed', 'partial', 'clarification', 'insufficient_evidence')
ORDER BY t.sequence DESC LIMIT 1;

-- Search every earlier published citation/read, not just the warm eight.
-- The live chunk join and pinned source IDs remove retired and excluded material.
-- name: research_conversation_references
WITH published AS (
    SELECT t.conversation_id, t.request_id, t.sequence, t.evidence
    FROM conversation_turns t
    JOIN conversations c ON c.conversation_id = t.conversation_id
    JOIN conversation_requests q ON q.conversation_id = t.conversation_id
        AND q.request_id = t.request_id
    WHERE c.conversation_id = %(conversation_id)s AND c.workspace_key = %(workspace_key)s
      AND t.sequence > c.context_boundary_sequence
      AND t.role = 'assistant' AND t.status = 'answer' AND q.state = 'completed'
), archive AS (
    SELECT p.sequence, b->>'chunkId' AS chunk_id, b->>'sourceId' AS source_id
    FROM published p,
         LATERAL jsonb_array_elements(CASE
             WHEN jsonb_typeof(p.evidence->'contextBlock') = 'array'
             THEN p.evidence->'contextBlock' ELSE '[]'::jsonb END) b
    WHERE EXISTS (
        SELECT 1 FROM jsonb_array_elements(CASE
            WHEN jsonb_typeof(p.evidence->'citations') = 'array'
            THEN p.evidence->'citations' ELSE '[]'::jsonb END) cit
        WHERE cit->>'chunkId' = b->>'chunkId'
    )
    UNION ALL
    SELECT p.sequence, e.snapshot->>'chunk_id', e.snapshot->>'source_id'
    FROM published p
    JOIN research_runs r ON r.conversation_id = p.conversation_id
        AND r.conversation_request_id = p.request_id
    JOIN research_evidence e ON e.run_id = r.run_id
    WHERE r.workspace_key = %(workspace_key)s AND r.collection_id = %(collection_id)s
      AND r.status IN ('completed', 'partial', 'clarification', 'insufficient_evidence')
), refs AS (
    SELECT chunk_id, source_id, max(sequence) AS sequence
    FROM archive GROUP BY chunk_id, source_id
)
SELECT ch.chunk_id, ch.source_id, s.filename, l.label AS locator_label
FROM refs r
JOIN chunks ch ON ch.chunk_id::text = r.chunk_id AND ch.source_id::text = r.source_id
JOIN sources s ON s.source_id = ch.source_id
JOIN locators l ON l.locator_id = ch.locator_id
WHERE ch.source_id = ANY(%(source_ids)s::uuid[])
  AND (%(query)s = '' OR to_tsvector('english', s.filename || ' ' || ch.text)
       @@ websearch_to_tsquery('english', %(query)s))
ORDER BY r.sequence DESC, ch.chunk_id
OFFSET %(offset)s LIMIT 13;

-- name: research_conversation_turns
SELECT t.sequence, t.role, t.text
FROM conversation_turns t
JOIN conversations c ON c.conversation_id = t.conversation_id
JOIN conversation_requests q ON q.conversation_id = t.conversation_id
    AND q.request_id = t.request_id
WHERE c.conversation_id = %(conversation_id)s AND c.workspace_key = %(workspace_key)s
  AND q.state = 'completed' AND t.sequence >= %(sequence)s
  AND t.sequence > c.context_boundary_sequence
  AND (%(query)s = '' OR to_tsvector('english', t.text)
       @@ websearch_to_tsquery('english', %(query)s))
ORDER BY t.sequence LIMIT 7;

-- name: get_research_run
SELECT run_id, operation_id, root_trace_id, workspace_key, collection_id,
       conversation_id, conversation_request_id, scope_manifest, scope_digest,
       prompt_version, config_version, state_revision, state, status, stop_reason,
       created_at, updated_at
FROM research_runs
WHERE run_id = %(run_id)s;

-- Replay guard: a settled conversation request returns its recorded run instead
-- of starting a second investigation.
-- name: get_research_run_for_conversation_request
SELECT run_id, operation_id, root_trace_id, scope_manifest, scope_digest,
       prompt_version, config_version, state_revision, state, status, stop_reason,
       created_at, updated_at
FROM research_runs
WHERE conversation_id = %(conversation_id)s
  AND conversation_request_id = %(request_id)s;

-- A retried turn starts a new run. The run its earlier attempt left (failed,
-- or still marked running by a worker that died) keeps its record and stops
-- answering for the request.
-- name: detach_research_run_from_request
UPDATE research_runs
SET conversation_request_id = NULL,
    status = CASE WHEN status = 'running' THEN 'interrupted' ELSE status END,
    stop_reason = CASE WHEN status = 'running' THEN 'attempt lost; retried'
                       ELSE stop_reason END,
    updated_at = now()
WHERE run_id = %(run_id)s;

-- name: update_research_state
UPDATE research_runs
SET state = %(state)s,
    state_revision = state_revision + 1,
    updated_at = now()
WHERE run_id = %(run_id)s
  AND state_revision = %(expected_state_revision)s
  AND status = 'running'
RETURNING state_revision, state;

-- name: set_research_run_status
UPDATE research_runs
SET status = %(status)s,
    stop_reason = %(stop_reason)s,
    updated_at = now()
WHERE run_id = %(run_id)s
  AND status = 'running'
RETURNING run_id, status, stop_reason;

-- name: insert_research_step
INSERT INTO research_steps (
    run_id, ordinal, tool_execution_id, child_trace_id, action_kind, summary,
    issued_evidence_ids
) VALUES (
    %(run_id)s, %(ordinal)s, %(tool_execution_id)s, %(child_trace_id)s,
    %(action_kind)s, %(summary)s, %(issued_evidence_ids)s
)
ON CONFLICT (run_id, ordinal) DO NOTHING
RETURNING run_id, ordinal;

-- name: list_research_steps
SELECT run_id, ordinal, tool_execution_id, child_trace_id, action_kind, summary,
       issued_evidence_ids, details, created_at
FROM research_steps
WHERE run_id = %(run_id)s
ORDER BY ordinal;

-- name: update_research_step_details
UPDATE research_steps SET details = %(details)s
WHERE run_id = %(run_id)s AND ordinal = %(ordinal)s AND details IS NULL;

-- name: research_lead_courses
SELECT code, title, canonical_code, source_id, locator_id
FROM courses
WHERE collection_id = %(collection_id)s AND source_id = ANY(%(source_ids)s::uuid[])
  AND locator_id = ANY(%(locator_ids)s::uuid[])
ORDER BY code;

-- Two words at least: a one-word title such as "Honors" names no course by itself.
-- name: research_courses_titled_in
SELECT code, title, canonical_code, source_id
FROM courses
WHERE collection_id = %(collection_id)s AND source_id = ANY(%(source_ids)s::uuid[])
  AND lifecycle = 'current' AND title LIKE '%% %%'
  AND strpos(%(text)s, lower(title)) > 0
ORDER BY length(title) DESC, code;

-- name: research_search_programs
SELECT p.program_id,
       ts_rank_cd(setweight(to_tsvector('english', p.title || ' ' || coalesce(p.department, '')), 'A')
           || setweight(to_tsvector('english', coalesce(string_agg(i.text, ' '), '')), 'D'),
           websearch_to_tsquery('english', %(query)s), 32) AS score
FROM programs p LEFT JOIN program_items i ON i.program_id = p.program_id
WHERE p.collection_id = %(collection_id)s AND p.is_active
  AND p.source_id = ANY(%(source_ids)s::uuid[])
  AND (p.title ILIKE ANY(%(patterns)s::text[])
       OR p.department ILIKE ANY(%(patterns)s::text[])
       OR EXISTS (SELECT 1 FROM program_items i WHERE i.program_id = p.program_id
                  AND i.text ILIKE ANY(%(patterns)s::text[])))
GROUP BY p.program_id
ORDER BY score DESC, p.title
LIMIT 100;

-- name: research_programs_for_chunks
SELECT program_id, chunk_id FROM program_item_evidence
WHERE chunk_id = ANY(%(chunk_ids)s::uuid[])
UNION
SELECT program_id, chunk_id FROM program_field_evidence
WHERE chunk_id = ANY(%(chunk_ids)s::uuid[]);

-- name: finish_conversation_research
UPDATE research_runs SET status = %(status)s, stop_reason = %(reason)s, updated_at = now()
WHERE conversation_id = %(conversation_id)s AND conversation_request_id = %(request_id)s
  AND workspace_key = %(workspace_key)s AND status = 'running';

-- name: research_current_program_pins
SELECT program_id, source_id, source_index_revision, parsed_content_digest, binding_status
FROM programs WHERE program_id = ANY(%(program_ids)s::uuid[]) AND is_active
ORDER BY program_id FOR SHARE;

-- name: mark_research_trace
UPDATE retrieval_traces SET kind = 'research' WHERE trace_id = %(trace_id)s;

-- Idempotent: a replayed tool result must restore the same evidence identity.
-- A changed digest for an existing (run_id, evidence_id) is a bug, not a merge,
-- so nothing is overwritten here; the store compares and fails closed.
-- name: insert_research_evidence
INSERT INTO research_evidence (run_id, evidence_id, snapshot, digest)
VALUES (%(run_id)s, %(evidence_id)s, %(snapshot)s, %(digest)s)
ON CONFLICT (run_id, evidence_id) DO NOTHING
RETURNING run_id, evidence_id;

-- name: list_research_evidence
SELECT run_id, evidence_id, snapshot, digest, created_at
FROM research_evidence
WHERE run_id = %(run_id)s
ORDER BY created_at, evidence_id;

-- name: insert_research_decision
INSERT INTO research_decisions (run_id, response_id, render_version, decision, digest)
VALUES (%(run_id)s, %(response_id)s, %(render_version)s, %(decision)s, %(digest)s)
RETURNING run_id, render_version;

-- Scoped reads (research_repository). Every read is limited to the run's pinned
-- source manifest by the caller passing that manifest's source IDs; the WHERE
-- clauses below re-check current/indexed/workspace state on every call, so a
-- source that changed or left scope since the run started reads as absent.

-- name: list_research_scope_sources
SELECT s.source_id, s.index_revision, s.filename, s.content_type, s.origin_key,
       s.workspace_key, p.source_category, p.classification_origin, p.publisher,
       p.source_url, p.edition, p.published_at, p.acquired_at, p.geography, p.occupation_id,
       p.title, p.institution, p.issuing_unit, p.document_roles, p.applicability,
       p.applicability_status, COALESCE(p.metadata_revision, 0) AS metadata_revision
FROM sources s
LEFT JOIN source_provenance p ON p.source_id = s.source_id
WHERE s.collection_id = %(collection_id)s
  AND s.status = 'indexed'
  AND s.is_current
  AND (s.workspace_key IS NULL OR s.workspace_key = %(workspace_key)s)
  AND (%(source_ids)s::uuid[] IS NULL OR s.source_id = ANY(%(source_ids)s::uuid[]))
ORDER BY s.source_id;

-- Share-locks the sources a read touches. Reindex, supersession and removal all
-- update the source row before they change its chunks, so while the reader's
-- transaction holds these locks its revision check and content reads agree.
-- name: research_current_source_revisions
SELECT s.source_id, s.index_revision
FROM sources s
WHERE s.source_id = ANY(%(source_ids)s::uuid[])
  AND s.collection_id = %(collection_id)s
  AND s.status = 'indexed'
  AND s.is_current
  AND (s.workspace_key IS NULL OR s.workspace_key = %(workspace_key)s)
ORDER BY s.source_id
FOR SHARE OF s;

-- Programs whose binding names a source in the run's manifest. The caller keeps
-- only those bound to the manifest's exact revision; unbound projections never
-- appear, so their unscoped text cannot be read as evidence.
-- name: list_research_programs
SELECT program_id, title, kind, degree, hours, courses_required, department,
       catalog, source_id, source_index_revision, parsed_content_digest, binding_status
FROM programs
WHERE collection_id = %(collection_id)s
  AND is_active
  AND binding_status IN ('bound', 'evidence_unresolved')
  AND source_id = ANY(%(source_ids)s::uuid[])
ORDER BY kind, title, program_id;

-- name: research_chunks_by_ids
SELECT c.chunk_id, c.source_id, c.chunk_index, c.locator_id, l.label AS locator_label,
       c.text
FROM chunks c
JOIN locators l ON l.locator_id = c.locator_id
WHERE c.chunk_id = ANY(%(chunk_ids)s::uuid[])
  AND c.source_id = ANY(%(source_ids)s::uuid[]);

-- name: research_courses_by_codes
SELECT co.course_id, co.code, co.title, co.requisites_raw, co.parse_status,
       co.canonical_code, co.source_id, co.locator_id, co.lifecycle,
       hold.conflict_reason AS requirement_hold
FROM courses co
JOIN sources sc ON sc.source_id = co.source_id
LEFT JOIN atlas_requirement_holds hold
       ON hold.source_id = co.source_id
      AND hold.course_code = co.code
      AND hold.master_file_hash = sc.file_hash
      AND hold.status = 'active'
WHERE co.collection_id = %(collection_id)s
  AND co.code = ANY(%(codes)s::text[])
  AND co.source_id = ANY(%(source_ids)s::uuid[])
ORDER BY co.code;

-- name: research_course_offering_chunks
SELECT c.chunk_id, c.source_id, c.chunk_index, c.locator_id, l.label AS locator_label,
       c.text
FROM chunks c
JOIN locators l ON l.locator_id = c.locator_id
JOIN atlas_offering_snapshots s ON s.source_id = c.source_id
WHERE c.source_id = ANY(%(source_ids)s::uuid[])
  AND split_part(l.label, ' ', 1) || ' ' || split_part(l.label, ' ', 2) = %(code)s
ORDER BY split_part(s.term, ' ', 2) DESC,
         CASE split_part(s.term, ' ', 1) WHEN 'Fall' THEN 3 WHEN 'Summer' THEN 2 ELSE 1 END DESC,
         c.chunk_index
LIMIT 3;

-- name: research_courses_requiring
SELECT m.target_code AS code, array_agg(DISTINCT c.code ORDER BY c.code) AS required_by
FROM prereq_mentions m
JOIN courses c ON c.course_id = m.course_id
WHERE c.collection_id = %(collection_id)s AND m.kind = 'prerequisite'
  AND m.target_code = ANY(%(codes)s) AND c.lifecycle = 'current'
GROUP BY m.target_code;

-- name: research_programs_naming_courses
SELECT coalesce(c.code, m.target_code) AS code,
       array_agg(DISTINCT p.title ORDER BY p.title) AS programs
FROM program_course_mentions m
JOIN programs p ON p.program_id = m.program_id
LEFT JOIN courses c ON c.course_id = m.target_course_id
WHERE p.collection_id = %(collection_id)s AND p.is_active
  AND coalesce(c.code, m.target_code) = ANY(%(codes)s)
GROUP BY coalesce(c.code, m.target_code);

-- name: research_related_programs
-- Programs that name the same courses as one program, most shared first.
WITH mine AS (
    SELECT DISTINCT target_code FROM program_course_mentions WHERE program_id = %(program_id)s
)
SELECT m.program_id, count(DISTINCT m.target_code) AS shared,
       (SELECT count(DISTINCT x.target_code) FROM program_course_mentions x
         WHERE x.program_id = m.program_id) AS total,
       array_agg(DISTINCT m.target_code ORDER BY m.target_code) AS codes
FROM program_course_mentions m
WHERE m.program_id = ANY(%(program_ids)s) AND m.program_id <> %(program_id)s
  AND m.target_code IN (SELECT target_code FROM mine)
GROUP BY m.program_id
HAVING count(DISTINCT m.target_code) >= 3
ORDER BY shared DESC, total ASC, m.program_id;

-- name: research_program_lines_naming_courses
-- The requirement line itself, so "which majors need X" can say how each one uses X.
SELECT coalesce(c.code, m.target_code) AS code, p.title AS program, p.source_id,
       i.text AS line, i.choose,
       ARRAY(SELECT e.chunk_id FROM program_item_evidence e
             WHERE e.program_id = m.program_id AND e."position" = m.position
             ORDER BY e.ordinal) AS chunk_ids
FROM program_course_mentions m
JOIN programs p ON p.program_id = m.program_id
JOIN program_items i ON i.program_id = m.program_id AND i.position = m.position
LEFT JOIN courses c ON c.course_id = m.target_course_id
WHERE p.collection_id = %(collection_id)s AND p.is_active
  AND coalesce(c.code, m.target_code) = ANY(%(codes)s)
ORDER BY p.title, i.position;

-- name: research_course_offering_terms
SELECT DISTINCT r.raw_course_code AS code, s.term
FROM atlas_offering_rows r
JOIN atlas_offering_snapshots s USING (source_id, capture_set_hash)
JOIN sources src ON src.source_id = s.source_id
WHERE src.collection_id = %(collection_id)s AND src.is_current
  AND r.review_status = 'eligible' AND r.raw_course_code = ANY(%(codes)s)
ORDER BY s.term;

-- name: research_offering_terms_checked
SELECT DISTINCT s.term
FROM atlas_offering_snapshots s
JOIN sources src ON src.source_id = s.source_id
WHERE src.collection_id = %(collection_id)s AND src.is_current;

-- name: research_course_offering_variants
SELECT DISTINCT r.raw_course_code AS code
FROM atlas_offering_rows r
JOIN atlas_offering_snapshots s USING (source_id, capture_set_hash)
JOIN sources src ON src.source_id = s.source_id
WHERE src.collection_id = %(collection_id)s AND src.is_current
  AND r.review_status = 'eligible'
  AND regexp_replace(replace(r.raw_course_code, '_OX', ''), '[A-Z]+$', '') = ANY(%(stems)s)
ORDER BY code;

-- name: research_chunks_for_locators
SELECT c.chunk_id, c.source_id, c.chunk_index, c.locator_id, l.label AS locator_label,
       c.text
FROM chunks c
JOIN locators l ON l.locator_id = c.locator_id
WHERE c.locator_id = ANY(%(locator_ids)s::uuid[])
  AND c.source_id = ANY(%(source_ids)s::uuid[])
ORDER BY c.source_id, c.chunk_index;

-- name: research_document_sections
SELECT l.locator_id, l.ordinal, l.locator_type, l.label,
       min(c.chunk_index) AS first_chunk, count(c.chunk_id) AS chunk_count
FROM locators l
JOIN chunks c ON c.locator_id = l.locator_id
WHERE l.source_id = %(source_id)s
GROUP BY l.locator_id, l.ordinal, l.locator_type, l.label
ORDER BY l.ordinal;

-- name: research_document_chunks
SELECT c.chunk_id, c.source_id, c.chunk_index, c.locator_id, l.label AS locator_label,
       c.text
FROM chunks c
JOIN locators l ON l.locator_id = c.locator_id
WHERE c.source_id = %(source_id)s
  AND c.chunk_index >= %(from_chunk)s
ORDER BY c.chunk_index
LIMIT %(limit)s;

-- Research store transactions (research_store).

-- Serializes evidence-ID assignment and step ordinals for one run.
-- The lock leaves out the scope manifest (about 40 KB, fixed for the run);
-- `get_research_run_manifest` reads it once per run where a step needs it.
-- name: lock_research_run
SELECT run_id, workspace_key, collection_id, status, state_revision
FROM research_runs
WHERE run_id = %(run_id)s
FOR UPDATE;

-- name: get_research_run_manifest
SELECT scope_manifest FROM research_runs WHERE run_id = %(run_id)s;

-- Replay: the step a tool execution already recorded, with its issued IDs.
-- name: get_research_step_for_tool_execution
SELECT run_id, ordinal, tool_execution_id, issued_evidence_ids
FROM research_steps
WHERE run_id = %(run_id)s
  AND tool_execution_id = %(tool_execution_id)s;

-- name: next_research_step_ordinal
SELECT COALESCE(max(ordinal) + 1, 0) AS ordinal
FROM research_steps
WHERE run_id = %(run_id)s;

-- The distress tier the router saved on this conversation's previous run.
-- name: previous_route_distress
SELECT s.details->>'distress' AS distress
FROM research_runs r
JOIN research_steps s ON s.run_id = r.run_id AND s.action_kind = 'route'
WHERE r.conversation_id = %(conversation_id)s
  AND r.workspace_key = %(workspace_key)s
  AND r.conversation_request_id IS DISTINCT FROM %(request_id)s
ORDER BY r.created_at DESC, s.ordinal DESC LIMIT 1;

-- name: research_courses_with_requisite
-- Current, parsed courses whose prerequisite or corequisite tree names one of the
-- codes (a course and its campus equivalents): "what needs MATH 112?".
SELECT DISTINCT requiring.code
FROM prereq_nodes edge
JOIN courses requiring ON requiring.course_id = edge.course_id
WHERE requiring.collection_id = %(collection_id)s
  AND requiring.parse_status = 'parsed'
  AND requiring.lifecycle = 'current'
  AND edge.target_code = ANY(%(codes)s)
  AND edge.kind IN ('prerequisite', 'corequisite')
  AND edge.node_type = 'course'
ORDER BY requiring.code
LIMIT %(limit)s;
