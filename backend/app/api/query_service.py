"""The one answering path: research, shared by HTTP queries and saved turns."""

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException
from psycopg import Error as DatabaseError

from app.advising.research_repository import ScopeChanged, build_scope, verify_manifest
from app.advising.research_store import ResearchStore, RunClosed
from app.advising.research_types import WEB_KINDS, DecisionBlock, FinalDecision
from app.api import deps
from app.api.schemas import (
    AnswerResponse,
    ArtifactRequestInfo,
    ArtifactRevisesInfo,
    ClaimReviewUnit,
    QueryRequest,
    ResearchDecisionInfo,
)
from app.api.serialize import answer_response
from app.config import Settings
from app.connections.models import (
    ConnectionUnavailable,
    CredentialUnreadable,
    MissingCredential,
    required_data_scopes,
)
from app.connections.selection import StaleProfileSelection, resolve
from app.db import queries
from app.db.connection import connector, release_borrow, resolved_database_url
from app.embeddings.base import Embedder
from app.gaps.store import GapError, GapStore
from app.generation.controller import GenerationCancelled, ToolConversationError
from app.generation.evidence import persist_response, record_attempt
from app.generation.operation import GenerationOperation
from app.generation.question_router import (
    TIERS,
    Route,
    asks_immigration,
    combined,
    distress_tier,
    is_torn,
    load_router_config,
    load_support_replies,
    needs_steps,
    only_about_memory,
    only_immigration,
    only_out_of_scope,
    prefetch_searches,
    route_question,
    still_deciding,
    web_allowed,
)
from app.generation.research_controller import (
    CONTEXT_TOO_LONG,
    ResearchController,
    asks_for_advice,
    file_turn,
)
from app.generation.research_final import (
    RESEARCH_PROMPT_VERSION,
    RESEARCH_RENDER_VERSION,
    declined_decision,
    render_final,
)
from app.generation.research_tools import ResearchSession
from app.jobs.store import JobCancelled, LeaseLost
from app.llm.base import (
    DecisionProvider,
    Provider,
    ProviderError,
    Usage,
    WebSearchProvider,
    provider_failure_detail,
)
from app.operations.budget import OperationBudgetError, OperationLimits
from app.places import places_in
from app.retrieval.config import RetrievalConfig
from app.retrieval.trace import normalize_query, write_trace
from app.retrieval.types import RetrievalTrace, Retrieved
from app.tools.executions import ToolExecutionLedger, ToolLedgerError

logger = logging.getLogger(__name__)

# Blocks whose building names become map pins: the answer's own claims. A
# limitation or question ("ask the Emory Student Center desk") names a place it
# is not saying the thing is in, and a wrong pin sends a student to the wrong building.
PIN_BLOCKS = frozenset({"fact", "judgment", "assumption"})

FAILED_ANSWER = "The advisor couldn't answer that. Try again."


def _noop(*args):
    pass


def research_sampling(settings) -> dict[str, str]:
    """The sampling fields research sets, leaving a connection's own choice alone."""
    if (settings.research_reasoning_effort is None or settings.llm_reasoning_effort is not None
            or settings.llm_provider not in {"openai", "openai-compatible"}):
        return {}
    return {"llm_sampling_policy": "model_default",
            "llm_reasoning_effort": settings.research_reasoning_effort}


def advice_budget(settings):
    """A question asking for advice gets room to plan: more effort, rounds and time.

    Only raised, never lowered, so an operator's larger research limits stand.
    """
    return replace(
        settings,
        research_reasoning_effort=settings.research_advice_reasoning_effort,
        research_max_calls=max(settings.research_max_calls, settings.research_advice_max_calls),
        research_max_tool_calls=max(settings.research_max_tool_calls,
                                    settings.research_advice_max_tool_calls),
        research_operation_timeout_seconds=max(
            settings.research_operation_timeout_seconds,
            settings.research_advice_operation_timeout_seconds),
        research_operation_token_budget=max(settings.research_operation_token_budget,
                                            settings.research_advice_operation_token_budget))


def file_budget(settings):
    """A turn whose file code builds only introduces it: fewer rounds, less effort.

    Only lowered, never raised, so an operator's smaller research limits stand.
    """
    return replace(
        settings,
        research_reasoning_effort=settings.research_file_reasoning_effort,
        research_max_calls=min(settings.research_max_calls, settings.research_file_max_calls),
        research_max_tool_calls=min(settings.research_max_tool_calls,
                                    settings.research_file_max_tool_calls))


def _settle_usage(conn, workspace_key: str, trace_id: UUID, answer, settings) -> None:
    """Record measured usage after a call without retroactively denying the answer.

    The next request is denied by the bucket check; the current answer is already
    produced and is not thrown away because a post-call settlement crossed a cap.
    """
    from app.pricing.service import PricingService
    from app.quotas.service import QuotaService

    total = (answer.prompt_tokens or 0) + (answer.completion_tokens or 0)
    try:
        if total > 0:
            QuotaService.settle_generation(
                conn, workspace_key=workspace_key, request_id=trace_id,
                bucket_type="tokens", delta_count=total, enforce=False, settings=settings)
        _, cost, _ = PricingService.compute_call_cost(
            conn, provider=settings.llm_provider,
            model_id=answer.model_id or settings.llm_model_id or settings.hf_model_id,
            created_at=datetime.now(UTC), prompt_tokens=answer.prompt_tokens,
            completion_tokens=answer.completion_tokens,
            cached_prompt_tokens=answer.cached_prompt_tokens, usage_source=answer.usage_source)
        if cost is not None:
            QuotaService.settle_generation(
                conn, workspace_key=workspace_key, request_id=trace_id,
                bucket_type="cost_usd", delta_count=0, delta_amount=float(cost),
                enforce=False, settings=settings)
    except Exception:
        logger.exception("post-call quota settlement failed for %s", workspace_key)


def _observe_gap(conn, workspace_key, collection_id, body, trace, event_kind):
    """Track the question for the unanswered-questions list without undoing a published answer."""
    try:
        GapStore(conn, workspace_key).observe(
            collection_id=collection_id, query=body.query, source_ids=body.sourceIds,
            trace_id=trace.trace_id, event_kind=event_kind,
        )
    except (GapError, DatabaseError):
        conn.rollback()
        trace.warnings.append("Gap tracking is temporarily unavailable.")


def _fence_sources(conn, workspace_key, collection_id, body, source_snapshot):
    """The source IDs this query may read, checked against the workspace's current index state."""
    if source_snapshot is None and body.sourceIds is None:
        return None
    rows = conn.execute(queries.get("list_source_fences_for_workspace"),
                        {"collection_id": collection_id, "workspace_key": workspace_key}).fetchall()
    if source_snapshot is None:
        if not set(body.sourceIds) <= {row["source_id"] for row in rows}:
            raise HTTPException(status_code=404, detail="selected source not found in collection")
        return body.sourceIds
    current = {str(row["source_id"]): row for row in rows}
    for source_id, revision in source_snapshot.items():
        source = current.get(str(source_id))
        if (source is None or source["status"] != "indexed"
                or source["collection_id"] != collection_id
                or source["index_revision"] != revision):
            raise HTTPException(status_code=409, detail="selected source revision changed; refresh before generating")
    return [UUID(source_id) for source_id in source_snapshot]


class _AttemptAudit:
    """Records each provider attempt on the trace as it finishes, timed from the previous one."""

    def __init__(self, conn, outcome, operation, settings, selection):
        self.conn, self.outcome, self.operation = conn, outcome, operation
        self.settings, self.selection = settings, selection
        self._started = time.perf_counter()

    def record(self, result, error, request) -> None:
        record_attempt(self.conn, self.outcome.trace.trace_id, self.settings, result, error,
                       int((time.perf_counter() - self._started) * 1000),
                       operation_id=self.operation.operation_id, request=request,
                       selection=self.selection)
        self.conn.commit()
        self._started = time.perf_counter()


def _route_inputs(conn, workspace_key, conversation_id, request_id):
    """The turn before this one, for the router: the student's last message, the
    advisor's last reply, and the distress tier the last run saved."""
    if conversation_id is None:
        return None, None, "calm"
    rows = conn.execute(queries.get("router_previous_turns"), {
        "conversation_id": conversation_id, "request_id": request_id}).fetchall()
    row = conn.execute(queries.get("previous_route_distress"), {
        "conversation_id": conversation_id, "workspace_key": workspace_key,
        "request_id": request_id}).fetchone()
    conn.commit()
    student = next((r["text"] for r in rows if r["role"] == "user"), None)
    reply = next((r["text"] for r in rows if r["role"] == "assistant"), None)
    tier = row["distress"] if row and row["distress"] in TIERS else "calm"
    return student, reply, tier


def _routed(future, question) -> Route:
    """The router's answer; anything unexpected falls back to the strict route."""
    try:
        return future.result()
    except Exception:
        logger.exception("question router failed")
        from app.generation.question_router import route_by_rules
        return route_by_rules(question, source="fallback")


def _record_route_call(conn, route: Route, trace_id, settings, latency_ms: int) -> None:
    if route.model_id is None:
        return
    from app.pricing import PricingService

    with conn.transaction():
        PricingService.record_model_call(
            conn, provider="systemone", model_id=route.model_id,
            usage=route.usage or Usage(source="unknown"), created_at=datetime.now(UTC),
            trace_id=trace_id, status="completed" if route.usage else "failed",
            latency_ms=latency_ms,
            requested_timeout_seconds=settings.decision_timeout_seconds)


def _scope_and_trace(conn, settings, config, body, collection_id, workspace_key, source_ids,
                     source_snapshot):
    scope = build_scope(conn, collection_id=collection_id, workspace_key=workspace_key,
                        source_ids=source_ids, frozen_snapshot=source_snapshot)
    conn.commit()
    trace_id = write_trace(conn, collection_id=collection_id, query=body.query,
                           config_version=config.version, embed_model=settings.embedding_model_id,
                           refused=False, seams=[], contributions=[],
                           workspace_key=workspace_key)
    conn.commit()
    conn.execute(queries.get("mark_research_trace"), {"trace_id": trace_id})
    conn.commit()
    return scope, trace_id


def _select_connection(conn, settings, body, workspace_key, profiles, runtime):
    """The evaluated tools-capable connection that serves this query, or None for the default provider."""
    if not settings.routing_enabled:
        if workspace_key != "development":
            raise HTTPException(503, "Research advising has no authorized tools-capable connection.")
        return None
    try:
        return resolve(settings, conn, body.query, data_scope="institutional_corpus",
                       required_data_scopes=required_data_scopes(workspace_key),
                       required_capabilities=frozenset({"tools"}),
                       profiles=profiles, runtime=runtime)
    except (ConnectionUnavailable, CredentialUnreadable, MissingCredential) as exc:
        raise HTTPException(503, "Research advising has no authorized tools-capable connection.") from exc


def research_budget(settings, body, scope, route, history_context=None):
    """The research limits this turn gets, and its file turn if it is one.

    A file code builds from a named program: code reads the program before round
    one and the reply only introduces the file. An attached file is a revision.
    Otherwise a request for advice, or a question the router reads as a chain of
    steps (`multi_step`), gets the longer budget.
    """
    file = (None if getattr(body, "artifactReferences", None) else
            file_turn(body.query, getattr(body, "makeArtifact", None),
                      [pin.title for pin in scope.programs.values()]))
    if file is not None:
        settings = file_budget(settings)
    elif ("choice" in route.categories or asks_for_advice(body.query) or needs_steps(route)
          or is_torn(body.query, route) or still_deciding(body.query, history_context, route)):
        settings = advice_budget(settings)
    return settings, file


def _enriched_artifact_references(conn, settings, workspace_key: str, body) -> list[dict]:
    """The turn's attached artifacts, each with its saved spec when the caller sent none."""
    raw_refs = list(getattr(body, "artifactReferences", ()) or ())
    enriched_refs = []
    if raw_refs:
        from app.artifacts.storage import ArtifactStore

        artifact_store = ArtifactStore(conn, workspace_key=workspace_key, data_dir=settings.data_dir)
        for item in raw_refs:
            spec = getattr(item, "spec", None) if not isinstance(item, dict) else item.get("spec")
            aid = item["artifactId"] if isinstance(item, dict) else item.artifactId
            rid = item["revisionId"] if isinstance(item, dict) else item.revisionId
            if not isinstance(spec, dict):
                try:
                    record = artifact_store.get(UUID(str(aid)), revision_id=UUID(str(rid)))
                    spec = record.get("spec")
                except (HTTPException, ValueError):
                    spec = None
            enriched_refs.append({"artifactId": str(aid), "revisionId": str(rid),
                                  **({"spec": spec} if isinstance(spec, dict) else {})})
        conn.commit()
    return enriched_refs


def _apply_route(session, route, router_config, body, scope, file, replies,
                 history_context=None, web_search=None) -> None:
    """Give the session its route: the policy, the prefetched calls, the distress handling."""
    session.route = route
    session.deep = needs_steps(route)
    torn = file is None and (is_torn(body.query, route)
                             or still_deciding(body.query, history_context, route))
    session.route_policy = combined(route, pins_place=bool(places_in(body.query)), torn=torn)
    if file is None and web_search is not None and web_allowed(route, torn=torn):
        session.web = web_search
    session.prefetch = [("advisor_search", arguments) for arguments in
                        prefetch_searches(route, session.route_policy, router_config, body.query)]
    if file is None:
        session.prefetch.extend(session.term_plan_calls(body.query))
    if file is None and (check := session.student_plan_call(body.query)) is not None:
        session.prefetch.append(check)
    if file is not None:
        pins = {pin.title: pin for pin in scope.programs.values()}
        session.file_turn = file
        session.prefetch = [("advisor_read_program",
                             {"handle": session.handle("program", pins[title].program_id)})
                            for title in file[1]]
    if route.distress == "support":
        # Strong risk on its own reaches support without a check-in before it; the
        # escalation wording ("you've said more than once") would be untrue there.
        strong = distress_tier(route.distress_levels, router_config) == "support"
        session.support_first = replies.support_once if strong else replies.support
    if asks_immigration(route):
        session.support_last = replies.immigration
    # Before support, nothing in the reply points to counseling, even if the model
    # writes it: venting is answered, not referred.
    session.strip_contacts = route.distress in {"steady", "check_in", "support"}


def _title_sources(response) -> None:
    """Show students a source's reviewed title ("Emory Course Atlas — Fall 2023 to
    Spring 2027"), not its file name ("atlas-primary.jsonl"). The applicability notice
    already read each cited source's provenance; a source with no title keeps none."""
    if response.applicability is None:
        return
    names = {item.sourceId: item.sourceName for item in response.applicability.sources}
    for item in [*response.citations, *response.trace.contextBlock]:
        title = names.get(item.sourceId)
        if title and title not in {item.sourceName, "Untitled Source"}:
            item.sourceTitle = title


def query_response(
    body: QueryRequest, conn, settings: Settings, config: RetrievalConfig,
    embedder: Embedder, provider: Provider, *,
    check_cancelled: Callable[[], None] = _noop,
    on_progress: Callable[[dict], None] = _noop,
    on_profile_selection: Callable[[object], None] | None = None,
    on_operation_created: Callable[[UUID], None] | None = None,
    source_snapshot: dict[str, int] | None = None,
    workspace_key: str = "development",
    connection_profiles=None,
    connection_runtime=None,
    history_context: str | None = None,
    conversation_id: UUID | None = None,
    conversation_request_id: UUID | None = None,
    retry: bool = False,
    decider: DecisionProvider | None = None,
    web_search: WebSearchProvider | None = None,
) -> AnswerResponse:
    from app.auth.capabilities import EXECUTION_SETTINGS, execution_settings

    settings = execution_settings(conn, settings, workspace_key)
    admitted_settings = settings
    original_guard = check_cancelled

    def check_cancelled():
        original_guard()
        current = execution_settings(conn, admitted_settings, workspace_key)
        if any(getattr(admitted_settings, attr) and not getattr(current, attr)
               for attr in EXECUTION_SETTINGS):
            raise HTTPException(409, "feature access changed; refresh before starting new work")
        conn.commit()
        release_borrow(conn)

    check_cancelled()
    on_progress({"stage": "retrieving"})
    collection_id, _ = deps.resolve_collection(conn, settings, body.collectionId)
    source_ids = _fence_sources(conn, workspace_key, collection_id, body, source_snapshot)
    conn.commit()  # No read transaction across query embedding or generation.

    started = time.perf_counter()
    selection = _select_connection(conn, settings, body, workspace_key,
                                   connection_profiles, connection_runtime)
    if selection is not None:
        settings, provider = selection.settings, selection.provider
        if on_profile_selection:
            on_profile_selection(selection)
    if provider is None or not callable(getattr(provider, "generate", None)):
        raise HTTPException(503, "Research advising requires an available tools-capable connection.")
    # The router runs while the scope and trace are built: it needs only the
    # question and the turn before, and opens no database connection.
    router_config = load_router_config()
    previous_student, previous_reply, previous_tier = _route_inputs(
        conn, workspace_key, conversation_id, conversation_request_id)
    route_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="question-router") as routing:
        route_future = routing.submit(
            route_question, decider, body.query, config=router_config,
            previous_student=previous_student, previous_reply=previous_reply,
            previous_tier=previous_tier)
        scope, trace_id = _scope_and_trace(conn, settings, config, body, collection_id,
                                           workspace_key, source_ids, source_snapshot)
        route = _routed(route_future, body.query)
    _record_route_call(conn, route, trace_id, settings,
                       int((time.perf_counter() - route_started) * 1000))
    settings, file = research_budget(settings, body, scope, route, history_context)
    settings = replace(settings,
        llm_max_output_tokens=settings.research_max_output_tokens,
        **research_sampling(settings))
    # Rounds request the ordinary allowance; the per-call cap admits the larger
    # allowance a truncated round retries with (research_controller).
    operation = GenerationOperation(conn, settings, trace_id, workspace_key, limits=OperationLimits(
        active_budget_seconds=settings.research_operation_timeout_seconds,
        max_calls=settings.research_max_calls,
        total_token_budget=settings.research_operation_token_budget,
        per_call_output_cap=max(settings.llm_max_output_tokens,
                                settings.research_truncation_max_output_tokens),
        per_call_timeout_seconds=settings.llm_timeout_seconds,
    ))
    if on_operation_created:
        on_operation_created(operation.operation_id)
    store = ResearchStore(conn, workspace_key)
    run, created = store.start(scope, run_id=uuid4(), operation_id=operation.operation_id,
        root_trace_id=trace_id, prompt_version=RESEARCH_PROMPT_VERSION,
        config_version=str(config.version), conversation_id=conversation_id,
        request_id=conversation_request_id, retry=retry)
    if not created:
        raise HTTPException(409, "This conversation request already owns a research run; reconnect to it.")
    session = ResearchSession(
        conn, scope, store, run, settings=settings, config=config, embedder=embedder,
        artifact_references=_enriched_artifact_references(conn, settings, workspace_key, body),
    )
    store.record_action(run.run_id, action_kind="route", details=route.details())
    replies = load_support_replies()
    _apply_route(session, route, router_config, body, scope, file, replies, history_context,
                 web_search)
    outcome = Retrieved([], RetrievalTrace(trace_id, collection_id, body.query,
                        normalize_query(body.query), config.version, settings.embedding_model_id,
                        False, ()))
    audit = _AttemptAudit(conn, outcome, operation, settings, selection)
    def guard():
        check_cancelled()
        if selection:
            selection.assert_current(conn)
    ledger = ToolExecutionLedger(connector(settings, resolved_database_url(settings, conn), pool_name="tool_execution"),
                                 max_tool_calls=settings.research_max_tool_calls)
    try:
        guard()
        session.open_workspace(conversation_id)
        if (route.distress == "crisis" or only_out_of_scope(route) or only_immigration(route)
                or only_about_memory(route) and route.distress in {"calm", "steady"}):
            # Written by code: clear risk gets the support reply, an immigration ask
            # goes to ISSS, a request with no advising in it gets the decline. No
            # research runs for any of them.
            fixed = (replies.crisis if route.distress == "crisis"
                     else replies.immigration if only_immigration(route)
                     else replies.about_memory if only_about_memory(route) else None)
            decision = (FinalDecision(outcome="information", completeness="complete", blocks=(
                            DecisionBlock(kind="limitation", text=fixed),))
                        if fixed else
                        declined_decision(FinalDecision(outcome="declined", completeness="complete")))
            session.decision = decision
            usage, system, user, model = Usage(), "", "", None
        else:
            decision, usage, system, user, model = ResearchController().run(
                session, provider, operation, ledger=ledger, check_cancelled=guard,
                on_progress=on_progress, question=body.query, history_context=history_context,
                artifact_choice=getattr(body, "makeArtifact", None),
                persona=getattr(body, "persona", None),
                selection_identity={"profile": str(selection.profile_id),
                                    "revision": selection.profile_revision}
                if selection else {"provider": settings.llm_provider, "model": settings.llm_model_id},
                on_attempt=lambda prepared, result, error: audit.record(result, error, prepared),
                before_provider_call=lambda: release_borrow(conn))
        rendered = render_final(decision, store.evidence(run.run_id), system_prompt=system,
                                user_prompt=user, usage=usage, model_id=model)
        outcome = replace(outcome, chunks=rendered.chunks)
        claims = [{"text": b["text"], "citation_numbers": b["citationNumbers"]}
                  for b in rendered.blocks if b["kind"] == "fact"]
        guard()
        conn.commit()
        on_progress({"stage": "validating"})
        with conn.transaction():
            verify_manifest(conn, scope.manifest())
            if selection:
                selection.assert_current(conn, lock=True, commit=False)
            operation.assert_publishable()
            response_id = persist_response(conn, outcome, status="answer", answer=rendered.answer,
                                            prompt_version=RESEARCH_PROMPT_VERSION, claim_units=claims)
            store.record_decision(run.run_id, decision, render_version=RESEARCH_RENDER_VERSION,
                                  response_id=response_id, supplied=session.supplied, commit=False)
            # Saved-turn audit settles atomically with its assistant turn in the worker.
            if conversation_id is None:
                status = (decision.outcome if decision.outcome in {"clarification", "insufficient_evidence"}
                          else "partial" if decision.completeness == "partial" else "completed")
                store.finish(run.run_id, status, "advisor_finish", commit=False)
            operation.assert_publishable()
        _settle_usage(conn, workspace_key, trace_id, rendered.answer, settings)
        _observe_gap(conn, workspace_key, collection_id, body, outcome.trace,
                     "generation_withheld" if decision.outcome == "insufficient_evidence"
                     else "retrieval_success")
        response = answer_response(outcome, rendered.answer, settings=settings, trace_id=trace_id,
                                   latency_ms=int((time.perf_counter() - started) * 1000))
        response.claims = [ClaimReviewUnit(text=c["text"], citationChunkIds=[
            str(rendered.chunks[n - 1].chunk_id) for n in c["citation_numbers"]]) for c in claims]
        artifact = None
        if decision.artifact is not None:
            request = decision.artifact
            artifact = ArtifactRequestInfo(
                kind=request.kind, title=request.title, brief=request.brief,
                purpose=request.purpose, grounding=request.grounding,
                revises=ArtifactRevisesInfo(
                    artifactId=str(request.revises.artifact_id),
                    revisionId=str(request.revises.revision_id),
                ) if request.revises else None,
            )
        response.research = ResearchDecisionInfo(runId=str(run.run_id), outcome=decision.outcome,
            completeness=decision.completeness, blocks=rendered.blocks, artifact=artifact,
            unresolvedQuestions=list(decision.unresolved_questions),
            places=[] if route.distress == "crisis" else
            places_in(body.query, *(block["text"] for block in rendered.blocks
                                    if block["kind"] in PIN_BLOCKS)))
        web_pages = {record.source_id: record for record in store.evidence(run.run_id)
                     if record.source_kind in WEB_KINDS}
        cited_source_ids = sorted({
            UUID(str(item.source_id)) for item in rendered.answer.citations
            if item.source_id and str(item.source_id) not in web_pages
        })
        if cited_source_ids:
            from app.advising.applicability import evaluate_sources_applicability

            response.applicability = evaluate_sources_applicability(
                conn,
                cited_source_ids,
                declared_cohort=getattr(body, "studentCohort", None),
                query=body.query,
            )
            _title_sources(response)
        # A web page is shown by its title, with its address, and is no part of
        # the applicability notice: that speaks only for Emory's sources.
        for item in [*response.citations, *response.trace.contextBlock]:
            page = web_pages.get(item.sourceId)
            if page is not None:
                item.sourceTitle, item.sourceUrl = page.title or page.source_name, page.source_url
                item.sourceKind = page.source_kind
        on_progress({"stage": "validated"})
        return response
    except Exception as exc:
        conn.rollback()
        interrupted = not isinstance(exc, (ScopeChanged, StaleProfileSelection, OperationBudgetError,
                                           ProviderError, ToolConversationError, ToolLedgerError))
        reason = str(exc) if isinstance(exc, (ToolConversationError, OperationBudgetError)) else type(exc).__name__
        status = "cancelled" if isinstance(exc, (GenerationCancelled, JobCancelled)) else (
            "interrupted" if interrupted or isinstance(exc, LeaseLost) else "failed")
        try:
            store.finish(run.run_id, status, reason)
        except RunClosed:
            pass  # Concurrent abandonment already settled the run; preserve the original error.
        if isinstance(exc, (GenerationCancelled, JobCancelled, LeaseLost)):
            raise
        if isinstance(exc, (ScopeChanged, StaleProfileSelection)):
            raise HTTPException(409, "Research sources or model connection changed; refresh and retry.") from exc
        if isinstance(exc, ProviderError):
            raise HTTPException(503, provider_failure_detail(exc, "Research model")) from exc
        if isinstance(exc, (OperationBudgetError, ToolConversationError, ToolLedgerError)):
            message = str(exc)
            if isinstance(exc, OperationBudgetError) and exc.code == "deadline_exceeded":
                detail = "The question took too long to answer. Try a shorter version."
            elif message in {FAILED_ANSWER, CONTEXT_TOO_LONG,
                             "The question took too long to answer. Try a shorter version."}:
                detail = message
            else:
                detail = "Research could not finish safely: " + message
            raise HTTPException(422, detail) from exc
        raise
