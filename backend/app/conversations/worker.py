"""Worker for durable conversation turns; a busy model is retried, nothing else."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from fastapi import HTTPException

from app.api.schemas import QueryRequest
from app.conversations.store import ConversationStore
from app.db import queries
from app.db.connection import release_borrow
from app.debug.registry import OverrideError, validate_retrieval, validate_settings
from app.jobs.store import JobCancelled, SafeJobError
from app.jobs.types import Job
from app.jobs.worker import JobContext
from app.llm.base import RateLimitError, TransientProviderError
from app.operations.budget import fence_violation

logger = logging.getLogger(__name__)

PROGRESS_STAGES = frozenset({"planning", "retrieving", "routing", "generating", "using_tools",
                             "validating", "validated", "researching", "comparing", "finalizing",
                             "outlining", "writing", "checking", "repairing"})
_TOOL_PROGRESS_EVENTS = frozenset({"tool_started", "tool_replayed", "tool_completed",
                                   "tool_failed", "tool_unknown"})


@dataclass(frozen=True)
class ConversationTurnResult:
    response: dict[str, Any]
    source_snapshot: dict[str, int]
    collection_id: UUID
    operation_id: UUID | None
    profile_selections: tuple[tuple[UUID, int], ...]
    job_store: Any = None
    settings: Any = None
    # The name the turn resolved its collection from; artifact runs resolve by name.
    collection_name: str | None = None
    # The student's turn text, so an artifact can tell a plan request from prose.
    request_text: str = ""


def _request_ids(job: Job) -> tuple[UUID, UUID]:
    try:
        return UUID(job.payload["conversationId"]), UUID(job.payload["requestId"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SafeJobError("invalid_job", "Conversation request could not be loaded.") from exc


class _TurnGuard:
    """Raises unless this job still owns its pending request over unchanged source revisions."""

    def __init__(self, conn, context, job, conversation_id, request_id, collection_id, source_snapshot):
        self.conn, self.context, self.job = conn, context, job
        self.conversation_id, self.request_id = conversation_id, request_id
        self.collection_id, self.source_snapshot = collection_id, source_snapshot

    def __call__(self) -> None:
        conn, job = self.conn, self.job
        self.context.check_cancelled()
        current = conn.execute(queries.get("get_conversation"), {
            "conversation_id": self.conversation_id, "workspace_key": job.scope_key,
        }).fetchone()
        conn.commit()
        if current is None or current["pending_request_id"] != self.request_id:
            raise JobCancelled(str(job.job_id))
        rows = conn.execute(queries.get("list_source_fences_for_workspace"), {
            "collection_id": self.collection_id, "workspace_key": job.scope_key,
        }).fetchall()
        revisions = {str(item["source_id"]): item for item in rows}
        for source_id, revision in self.source_snapshot.items():
            source = revisions.get(source_id)
            if (source is None or source["status"] != "indexed"
                    or source["collection_id"] != self.collection_id
                    or source["index_revision"] != revision):
                raise HTTPException(409, "selected source revision changed; refresh before generating")
        conn.commit()
        # Return the borrow so the execution pool stays free between checks.
        release_borrow(conn)


def _report_stage(context, event) -> None:
    stage = event.get("stage") if isinstance(event, dict) else None
    if stage in _TOOL_PROGRESS_EVENTS:
        stage = "using_tools"
    if stage in PROGRESS_STAGES:
        context.progress({"kind": "stage", "stage": stage})


def _history_context(snapshot: dict, effective: dict) -> str:
    references = json.dumps(
        effective.get("artifactPromptReferences",
                      effective.get("artifactReferences", [])),
        ensure_ascii=False, separators=(",", ":"))
    return (snapshot.get("context", {}).get("historyContext", "")
            + "\nExact referenced artifact revisions:\n" + references)


BUSY_REASON = "The advisor is busy right now. Try again in a minute."


class ConversationTurnExecutor:
    """Execute one leased conversation request and publish only after validation."""

    # A turn is retried only when the model was busy (rate-limited or a
    # transient outage). Anything else fails the turn on its first attempt.
    retryable_codes = frozenset({"provider_busy"})

    def __init__(self, *, settings, config, embedder, provider, connection_profiles,
                 connection_runtime, connect, job_store=None, decider=None,
                 web_search=None):
        self.settings = settings
        self.config = config
        self.embedder = embedder
        self.provider = provider
        self.connection_profiles = connection_profiles
        self.connection_runtime = connection_runtime
        self.connect = connect
        self.job_store = job_store
        self.decider = decider
        self.web_search = web_search

    def __call__(self, job: Job, context: JobContext) -> ConversationTurnResult:
        if job.kind != "conversation.turn":
            raise SafeJobError("unsupported_job", "This work item is not a conversation turn.")
        conversation_id, request_id = _request_ids(job)
        conn = self.connect()
        try:
            store = ConversationStore(conn, job.scope_key)
            request_row = store.request_for_owner(conversation_id, request_id)
            if request_row["job_id"] != job.job_id or request_row["state"] != "pending":
                raise JobCancelled(str(job.job_id))
            snapshot = request_row["input_snapshot"]
            effective = snapshot.get("effective", {})
            debug = snapshot.get("debug") or {}
            try:
                settings = validate_settings(self.settings, debug.get("settings") or {})
                config = validate_retrieval(self.config, debug.get("retrieval") or {})
            except OverrideError as exc:
                raise SafeJobError("invalid_debug_overrides", str(exc)) from None
            from app.auth.capabilities import execution_settings

            settings = execution_settings(conn, settings, job.scope_key, ceilings=self.settings)
            collection_id = UUID(effective["collectionUuid"])
            source_snapshot = {str(key): int(value) for key, value in
                               effective.get("sourceSnapshot", {}).items()}
            request_data = snapshot.get("request", {})
            query_request = QueryRequest(
                query=request_data.get("query", snapshot.get("query", "")),
                collectionId=effective.get("collectionId"),
                sourceIds=effective.get("sourceIds"),
                artifactReferences=effective.get("artifactReferences"),
                makeArtifact=request_data.get("makeArtifact"),
                persona=request_data.get("persona"),
            )
            selected_profiles: dict[tuple[UUID, int], None] = {}
            operation_ids: list[UUID] = []

            def selected_profile(value):
                profile_id = getattr(value, "profile_id", None)
                revision = getattr(value, "profile_revision", None)
                if isinstance(profile_id, UUID) and isinstance(revision, int):
                    selected_profiles[(profile_id, revision)] = None

            guard = _TurnGuard(conn, context, job, conversation_id, request_id,
                               collection_id, source_snapshot)
            guard()
            from app.api.query_service import query_response

            try:
                response = query_response(
                    query_request, conn, settings, config, self.embedder, self.provider,
                    check_cancelled=guard, on_progress=lambda event: _report_stage(context, event),
                    on_profile_selection=selected_profile,
                    on_operation_created=operation_ids.append,
                    source_snapshot=source_snapshot,
                    workspace_key=job.scope_key, connection_profiles=self.connection_profiles,
                    connection_runtime=self.connection_runtime,
                    history_context=_history_context(snapshot, effective),
                    conversation_id=conversation_id, conversation_request_id=request_id,
                    retry=job.attempt_count > 1,
                    decider=self.decider,
                    web_search=self.web_search,
                )
            except HTTPException as exc:
                cause = exc.__cause__
                if exc.status_code == 503 and isinstance(
                        cause, (RateLimitError, TransientProviderError)):
                    raise SafeJobError("provider_busy", str(exc.detail), retryable=True,
                                       retry_after=getattr(cause, "retry_after", None)) from exc
                raise
            guard()
            return ConversationTurnResult(
                response.model_dump(mode="json"), source_snapshot, collection_id,
                operation_ids[-1] if operation_ids else None, tuple(selected_profiles),
                job_store=self.job_store, settings=self.settings,
                collection_name=effective.get("collectionId"),
                request_text=query_request.query,
            )
        finally:
            conn.close()

    @classmethod
    def on_failure(cls, conn, job: Job, exc: Exception) -> None:
        """Settle the conversation request when its only job attempt fails.

        Without this, `pending_request_id` stays set forever and every later
        turn is rejected with 409 until the student manually abandons it.
        """
        busy = isinstance(exc, SafeJobError) and exc.code == "provider_busy"
        cls._settle(conn, job, state="failed", reason=(
            BUSY_REASON if busy else "The advisor couldn't answer that. Try again."
        ))

    @classmethod
    def on_cancelled(cls, conn, job: Job, exc: Exception) -> None:
        """Settle a cancelled streamed turn without publishing a partial answer."""
        cls._settle(conn, job, state="abandoned", reason=(
            "The request was cancelled. Any already-started provider call may "
            "still incur usage; its result cannot replace this turn."
        ))

    @classmethod
    def _settle(cls, conn, job: Job, *, state: str, reason: str) -> None:
        conversation_id, request_id = _request_ids(job)
        try:
            store = ConversationStore(conn, job.scope_key)
            result = {"type": state, "reason": reason}
            if conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                store.finish(conversation_id, request_id, result, state=state)
            else:
                # The job worker invokes hooks inside its settlement
                # transaction; committing here would abort that transaction.
                store.finish_uncommitted(conversation_id, request_id, result, state=state)
        except HTTPException:
            # The request was already settled or abandoned concurrently.
            pass
        except Exception:
            logger.exception("conversation cleanup did not settle %s", request_id)

    @classmethod
    def _queue_turn_artifact(cls, conn, job: Job, value: ConversationTurnResult,
                             artifact: dict[str, Any], conversation_id: UUID,
                             request_id: UUID, sequence: int) -> None:
        if value.job_store is None or value.settings is None:
            raise RuntimeError("artifact admission is unavailable")
        purpose = artifact.get("purpose") or "create"
        title = str(artifact.get("title") or "Advising artifact")
        if purpose == "summary":
            kind = "document"
            inputs: dict[str, Any] = {
                "prompt": title,
                "conversationId": str(conversation_id),
                "throughSequence": sequence,
            }
        else:
            kind = artifact.get("kind")
            if kind not in {"document", "workbook", "html"}:
                raise ValueError("artifact kind is invalid")
            answer = str(value.response.get("answer") or value.response.get("reason") or "")
            brief = str(artifact.get("brief") or "").strip()
            if not brief:
                raise ValueError("artifact brief is empty")
            student_turns = [row["text"] for row in conn.execute(
                queries.get("student_turn_texts"),
                {"conversation_id": conversation_id, "sequence": sequence})]
            inputs = {
                "prompt": brief + "\n\nPublished answer:\n" + answer,
                "requestText": value.request_text,
                # The latest turns win when the whole history is too long.
                "studentText": "\n\n".join(student_turns)[-20_000:] or value.request_text,
                # Only a page or sheet can hold the student's own text without
                # citations. A document always stays grounded in the corpus.
                "mode": ("authoring" if artifact.get("grounding") == "authoring"
                         and kind in {"html", "workbook"} else "grounded"),
                "sourceIds": sorted(value.source_snapshot),
                "collectionId": value.collection_name,
            }
            if purpose == "revise":
                revises = artifact.get("revises")
                if not isinstance(revises, dict):
                    raise ValueError("artifact revision is missing")
                inputs["artifactId"] = revises["artifactId"]
                inputs["expectedRevisionId"] = revises["revisionId"]
            research_run_id = (value.response.get("research") or {}).get("runId")
            if research_run_id:
                inputs["researchRunId"] = research_run_id
        from app.generation.artifacts import ArtifactGenerationInput
        from app.jobs.artifact_runs import admit_artifact_run

        validated = ArtifactGenerationInput.model_validate(inputs).model_dump(
            mode="json", exclude_none=True)
        run = admit_artifact_run(
            value.job_store, conn=conn, kind=kind, inputs=validated,
            scope_key=job.scope_key,
            idempotency_key=f"turn-artifact:{conversation_id}:{request_id}",
            settings=value.settings,
        )
        value.response["artifactRun"] = {
            "runId": str(run.job_id), "kind": kind, "title": title, "purpose": purpose,
        }

    @classmethod
    def publish_success(cls, conn, job: Job, value: ConversationTurnResult) -> dict[str, Any]:
        if not isinstance(value, ConversationTurnResult):
            raise SafeJobError("invalid_result", "Conversation answer failed validation.")
        from app.auth.capabilities import require_workspace_execution

        try:
            require_workspace_execution(conn, job.scope_key, lock=True)
        except HTTPException as exc:
            raise SafeJobError("access_changed", "Workspace access changed; output was withheld.",
                               retryable=False) from exc
        conversation_id, request_id = _request_ids(job)
        request_row = conn.execute(queries.get("get_conversation_request"), {
            "conversation_id": conversation_id, "request_id": request_id,
        }).fetchone()
        if (request_row is None or request_row["job_id"] != job.job_id
                or request_row["state"] != "pending"):
            raise JobCancelled(str(job.job_id))

        def check_sources():
            current_by_id = {
                str(row["source_id"]): row
                for row in conn.execute(queries.get("lock_source_fences_for_workspace"), {
                    "source_ids": [UUID(source_id) for source_id in value.source_snapshot],
                    "workspace_key": job.scope_key,
                }).fetchall()
            }
            for source_id, revision in value.source_snapshot.items():
                current = current_by_id.get(str(UUID(source_id)))
                if (current is None or current["status"] != "indexed"
                        or current["collection_id"] != value.collection_id
                        or current["index_revision"] != revision):
                    raise SafeJobError("stale_source", "A source changed during generation; answer was withheld.")

        def check_profiles():
            for profile_id, profile_revision in value.profile_selections:
                current = conn.execute(queries.get("get_connection_profile_revision_for_share"), {
                    "profile_id": profile_id,
                }).fetchone()
                if current is None or not current["enabled"] or current["revision"] != profile_revision:
                    raise SafeJobError("stale_connection", "The selected model connection changed; answer was withheld.")

        check_sources()
        check_profiles()
        if value.operation_id is not None:
            cls._assert_operation_publishable(conn, value.operation_id, job.scope_key)
        store = ConversationStore(conn, job.scope_key)
        artifact = (value.response.get("research") or {}).get("artifact")
        if artifact:
            # The answer is published as the conversation's next turn.
            sequence = store.get(conversation_id, lock=True)["last_sequence"] + 1
            try:
                with conn.transaction():
                    cls._queue_turn_artifact(
                        conn, job, value, artifact, conversation_id, request_id, sequence)
            except Exception:  # noqa: BLE001 - artifact admission is best-effort
                # The answer is still the primary result. A failed artifact
                # admission must not undo a validated turn.
                value.response["artifactNotice"] = (
                    "The answer is saved, but the artifact could not be started."
                )
        result = store.finish_uncommitted(
            conversation_id, request_id, value.response)
        # Recheck after the conversation write while all source, profile, and
        # operation rows remain locked in the job publication transaction.
        if value.operation_id is not None:
            cls._assert_operation_publishable(conn, value.operation_id, job.scope_key)
        check_profiles()
        check_sources()
        return {"conversationId": result["conversationId"], "requestId": str(request_id),
                "sequence": result["sequence"], "type": result["type"]}

    @staticmethod
    def _assert_operation_publishable(conn, operation_id: UUID, workspace_key: str) -> None:
        row = conn.execute(queries.get("get_operation_budget_for_update"), {
            "operation_id": operation_id,
        }).fetchone()
        if fence_violation(row, workspace_key) is not None:
            raise SafeJobError("operation_fence", "The answer operation no longer satisfies its publication budget.")
