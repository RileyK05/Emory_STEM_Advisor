"""Progressive, scoped advising reads. Discovery never issues citations."""

import json
import logging
import re
import tomllib
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path
from typing import Annotated, Any, Literal, get_args
from uuid import uuid5
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field, ValidationError, field_validator, model_validator

from app.advising.audit_engine import audit_reported_courses
from app.advising.catalog import load_advising_context, load_campus_equivalents
from app.advising.comparison import compare_mentions, match_reported_courses
from app.advising.research_repository import (
    MAX_COURSE_CODES,
    NotInScope,
    exact_chunks,
    read_courses,
    read_document,
    read_program,
    verify_sources,
)
from app.advising.research_store import (
    Acquired,
    EvidenceLimit,
    InvalidResearchRecord,
    StateConflict,
    WebPassage,
)
from app.advising.research_types import (
    MAX_DECISION_TEXT_BYTES,
    MAX_DECISION_WORDS,
    WEB_KINDS,
    BlockKind,
    DecisionBlock,
    FinalDecision,
    ResearchState,
)
from app.advising.research_workspace import ConversationWorkspace
from app.advising.sequence import (
    GRADE_CONDITION,
    CourseRequirement,
    check_terms,
    plan_sequence,
    reachable_courses,
)
from app.advising.term_plan import (
    MAX_PLAN_TERMS,
    PlanLine,
    fit_terms,
    longest_chain,
    program_picks,
    requirement_coverage,
    slot_candidates,
    slot_label,
    stated_credits,
)
from app.atlas.authority import MIN_OFFERING_TERMS, term_order
from app.atlas.designations import caveat_sentence, course_designation
from app.atlas.equivalence import is_oxford
from app.atlas.records import SUBJECT_RENAMES, normalize_code
from app.atlas.requisites import AllOf, AnyOf, CourseRef, canonical_codes_in
from app.db import queries
from app.generation.answer_checks.perspective import perspective_problems
from app.generation.answer_checks.policy_facts import (
    disclose_retired_courses,
    disclose_special_courses,
)
from app.generation.question_router import Policy
from app.generation.research_final import (
    DecisionRejected,
    attach_course_records,
    declined_decision,
    normalize_decision,
    order_blocks,
    plain_text,
    validate_final,
    with_follow_ups,
    with_support_text,
)
from app.generation.student_request import (
    asks_term_away,
    asks_term_fit,
    away_terms_from_text,
    compares_timelines,
    completed_codes_written,
    completed_from_text,
    first_planned_season,
    names_other_school,
    on_time_terms,
    plan_from_text,
    requested_course_cap,
    requested_credit_cap,
    requested_first_season,
    requested_terms,
)
from app.llm.base import ProviderError
from app.programs.naming import programs_named_by_subject, programs_named_in
from app.programs.rules import RuleValidationError
from app.retrieval.retrieve import retrieve
from app.retrieval.seams.keyword import expand_program_names
from app.retrieval.seams.prereq import course_codes_in_query, is_reverse_query
from app.retrieval.types import CitedChunk
from app.simgraph.walk import recommend
from app.tools.registry import (
    ToolCapability,
    ToolInputError,
    ToolInputModel,
    ToolOutputModel,
    ToolPermissionDenied,
    ToolRegistry,
    ToolScope,
    ToolSpec,
    repair_arguments,
)
from app.util.digest import json_digest

RESEARCH_TOOLS_VERSION = "36"

logger = logging.getLogger(__name__)


def _course_code(value: str) -> str:
    code = normalize_code(value)
    if code is None:
        raise ValueError("invalid atlas course code")
    return code


_COURSE_CODE_TEXT = re.compile(r"[A-Z][A-Z_]{1,11} \d{3}[A-Z]{0,3}")
_FIELD_SLOT = re.compile(r"\b(?:substantive|field|concentration|track|area)\w*\b", re.IGNORECASE)
CourseCode = Annotated[str, Field(min_length=1, max_length=32), AfterValidator(_course_code)]


_CONFLICTS_PATH = Path(__file__).resolve().parents[2] / "configs" / "source_conflicts.toml"


@lru_cache(maxsize=1)
def _load_conflicts() -> tuple[dict, ...]:
    with _CONFLICTS_PATH.open("rb") as handle:
        return tuple({**entry, "pattern": re.compile(entry["question"])}
                     for entry in tomllib.load(handle)["conflict"])


def source_conflicts(question: str | None) -> list[dict]:
    """The known disagreements between Emory sources that a question runs into."""
    return [entry for entry in _load_conflicts() if entry["pattern"].search(question or "")]


class SearchInput(ToolInputModel):
    query: str = Field(min_length=1, max_length=300)
    kind: Literal["program", "course", "document", "policy", "career_reference", "any"] = "any"
    department: str | None = Field(default=None, max_length=100)
    cursor: str | None = Field(default=None, max_length=128)


class WebSearchInput(ToolInputModel):
    query: str = Field(min_length=3, max_length=120)


# Pages one web search reads, and how much of each becomes evidence.
WEB_RESULTS = 4
WEB_PASSAGES_PER_PAGE = 2
WEB_PASSAGE_CHARS = 1_200
_WEB_QUERY_WORDS = 12


def web_query_problem(query: str, question: str | None) -> str | None:
    """Why a web query may not be sent, if it may not.

    A search leaves the system, so it carries a topic and nothing of the student:
    a few words the model wrote, not their message, an address or a long number.
    """
    words = query.split()
    asked = " ".join((question or "").casefold().split())
    if len(words) > _WEB_QUERY_WORDS:
        return f"a web query is a short topic, at most {_WEB_QUERY_WORDS} words"
    if "@" in query or re.search(r"\d{5,}", query):
        return "a web query carries no address, ID or other personal detail"
    if len(words) > 4 and " ".join(query.casefold().split()) in asked:
        return "write the web query in your own words; never send the student's message"
    return None


def web_passages(content: str, query: str) -> list[str]:
    """The parts of a page that speak to the query, in page order.

    A page runs to tens of kilobytes; the windows sharing the most words with the
    query are kept, or the opening when none shares any.
    """
    windows, current = [], ""
    for line in (line.strip() for line in content.splitlines()):
        if not line:
            continue
        if current and len(current) + len(line) + 1 > WEB_PASSAGE_CHARS:
            windows.append(current)
            current = ""
        current = (current + "\n" + line).strip()[:WEB_PASSAGE_CHARS]
    if current:
        windows.append(current)
    wanted = _discovery_words(query)
    scored = sorted(((len(wanted & _discovery_words(window)), -index, index)
                     for index, window in enumerate(windows)), reverse=True)
    best = sorted(index for score, _order, index in scored[:WEB_PASSAGES_PER_PAGE] if score)
    return [windows[index] for index in best] or windows[:1]


class BrowseInput(ToolInputModel):
    kind: Literal["major", "minor"] | None = None
    department: str | None = Field(default=None, max_length=100)
    cursor: str | None = Field(default=None, max_length=128)


class ReadInput(ToolInputModel):
    handle: str = Field(min_length=1, max_length=128)
    cursor: str | None = Field(default=None, max_length=128)


# A read takes a queue: the first MAX_COURSE_CODES now, the rest handed back.
MAX_QUEUED_COURSES = 24
# Codes one grouping call sorts when given a list, and when given a subject range.
MAX_GROUPED_COURSES = 24
MAX_SUBJECT_COURSES = 40


class CoursesInput(ToolInputModel):
    course_codes: list[CourseCode] = Field(default_factory=list, max_length=MAX_QUEUED_COURSES)
    handles: list[str] = Field(default_factory=list, max_length=MAX_QUEUED_COURSES,
        description="Only course handles from this run. For earlier-memory handles, use advisor_recall with handles only; exact course codes can be passed in course_codes without handles.")


class CompareInput(ToolInputModel):
    handles: list[str] = Field(min_length=2, max_length=4)


class PreparationInput(ToolInputModel):
    selected_codes: list[CourseCode] = Field(min_length=1, max_length=30)
    completed_codes: list[CourseCode] = Field(max_length=30)


class AuditInput(ToolInputModel):
    handle: str = Field(min_length=1, max_length=128)
    completed_codes: list[CourseCode] = Field(max_length=60)


class TermPlanInput(ToolInputModel):
    handles: list[str] = Field(min_length=1, max_length=3, description=(
        "Program handles: the major, plus any second major or minor the student named."))
    completed_codes: list[CourseCode] = Field(default_factory=list, max_length=60, description=(
        "Only courses the student said they finished; [] when they named none."))
    extra_codes: list[CourseCode] = Field(default_factory=list, max_length=20, description=(
        "Courses you picked, from records you read, for program lines that name no course "
        "(advanced electives, a concentration or substantive field). Empty counts those lines "
        "as unnamed slots."))
    terms: int = Field(ge=1, le=MAX_PLAN_TERMS, description=(
        "Fall and spring terms to test: 3 for 'fewer than four semesters', 8 for 'four years'."))
    max_credits: float | None = Field(default=None, ge=6, le=24, description=(
        "Credit cap per term when the student gave one; default 16."))
    max_courses: int | None = Field(default=None, ge=1, le=8, description=(
        "Course cap per term when the student gave one; default 5."))
    track: str | None = Field(default=None, max_length=200, description=(
        "For a program that lists tracks side by side, the section name of the one to plan; "
        "default: the one the student named, else the first."))
    away_terms: list[int] | None = Field(default=None, max_length=4, description=(
        "Terms the student spends away (study abroad, a semester off, a co-op), numbered "
        "like the plan's terms: 1 is the next term, then alternating fall and spring. "
        "Default: the ones the question names, read by code; [] plans with none."))


class PlannedTerm(ToolInputModel):
    season: Literal["Fall", "Spring", "Summer"] | None = Field(default=None, description=(
        "Default: alternating fall and spring from the next term."))
    courses: list[CourseCode] = Field(max_length=8)


class PlanCheckInput(ToolInputModel):
    terms: list[PlannedTerm] = Field(min_length=1, max_length=MAX_PLAN_TERMS, description=(
        "The schedule to test, term by term in order: the student's own, or one you wrote "
        "(a term plan's terms with your changes)."))
    completed_codes: list[CourseCode] = Field(default_factory=list, max_length=60, description=(
        "Only courses the student said they finished; [] when they named none."))
    handles: list[str] = Field(default_factory=list, max_length=3, description=(
        "Program handles to check the schedule covers; [] checks order and load only."))
    max_credits: float | None = Field(default=None, ge=6, le=24, description=(
        "Credit cap per term when the student gave one; default 16."))
    max_courses: int | None = Field(default=None, ge=1, le=8, description=(
        "Course cap per term when the student gave one; default 5."))
    track: str | None = Field(default=None, max_length=200, description=(
        "For a program that lists tracks side by side, the section name to check against."))


class UnlockInput(ToolInputModel):
    completed_codes: list[CourseCode] = Field(default_factory=list, max_length=60, description=(
        "Only courses the student said they finished; [] when they named none."))
    subject: str | None = Field(default=None, min_length=2, max_length=12, description=(
        "A subject code (CS, MATH) to list its courses; with min_level/max_level."))
    min_level: int = Field(default=100, ge=100, le=999)
    max_level: int = Field(default=499, ge=100, le=999)
    needs_code: CourseCode | None = Field(default=None, description=(
        "For 'what needs X' or 'what does failing X delay': the courses whose requisites "
        "name X, each marked required (every route needs X) or one_option."))


class SuggestInput(ToolInputModel):
    goal: str = Field(min_length=1, max_length=300)


class GroupInput(ToolInputModel):
    course_codes: list[CourseCode] = Field(default_factory=list, max_length=MAX_GROUPED_COURSES)
    subject: str | None = Field(default=None, pattern=r"^[A-Z][A-Z_]{1,11}$", description=(
        "Instead of course_codes: a subject such as CS, for a program line that names "
        "a level (\"three 300-level CS courses\") rather than courses."))
    min_level: int = Field(default=100, ge=100, le=999)
    max_level: int = Field(default=999, ge=100, le=999)

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.course_codes) == bool(self.subject):
            raise ValueError("give course_codes or a subject, not both")
        if self.min_level > self.max_level:
            raise ValueError("min_level is above max_level")
        return self


class RecallInput(ToolInputModel):
    query: str = Field(default="", max_length=300,
        description="Search mode only: omit handles. New search when cursor is absent; a cursor preserves its original query.")
    handles: list[str] = Field(default_factory=list, max_length=4,
        description="Reopen memory handles only: supply handles alone and omit query and cursor. Do not pass memory handles to course or source readers.")
    cursor: str | None = Field(default=None, max_length=128,
        description="Continue a prior recall search using its original query, even if query is reworded.")


class ConversationInput(ToolInputModel):
    query: str = Field(default="", max_length=300,
        description="New search when cursor is absent; a cursor preserves its original query.")
    cursor: str | None = Field(default=None, max_length=128,
        description="Continue the original query's next page, including within a long turn. Omit cursor to start a different search.")


def _loads_closing(text: str):
    """Parse JSON, closing brackets left open at the very end ('{"blocks": [...]').

    Models writing a decision as a JSON string sometimes drop the last brace.
    Only missing closers are appended, outside any string; text that fails to
    parse after that is returned unparsed for validation to reject.
    """
    try:
        return json.loads(text)
    except ValueError:
        pass
    stack, in_string, escaped = [], False, False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            stack.append("}" if char == "{" else "]")
        elif char in "}]" and (not stack or stack.pop() != char):
            return text
    if in_string or not stack:
        return text
    try:
        return json.loads(text + "".join(reversed(stack)))
    except ValueError:
        return text


# The near-miss decision shapes smaller models send (round 8: gemma4, gpt-oss,
# glm, mistral). Each maps onto the one decision it can mean.
_BLOCK_LIST_KINDS = {f"{kind}{plural}": kind for kind in get_args(BlockKind)
                     for plural in ("", "s")}
_BLOCK_TEXT_ALIASES = ("statement", "value", "content", "fact")
_ANSWER_KEYS = ("answer", "response")


def _repair_block(block, kind=None):
    """One block from a near-miss item, or None when it is not clearly one block."""
    if isinstance(block, str):
        return {"kind": kind, "text": block} if kind and block.strip() else None
    if not isinstance(block, dict):
        return None
    block = dict(block)
    if "kind" not in block:
        if block.get("type") in get_args(BlockKind):
            block["kind"] = block.pop("type")
        elif kind:
            block["kind"] = kind
    if "text" not in block:
        aliases = [key for key in _BLOCK_TEXT_ALIASES if isinstance(block.get(key), str)]
        if len(aliases) == 1:
            block["text"] = block.pop(aliases[0])
    if isinstance(block.get("evidence_ids"), str) and block["evidence_ids"].strip():
        block["evidence_ids"] = [block["evidence_ids"]]
    return block if "text" in block and set(block) <= set(DecisionBlock.model_fields) else None


def repair_decision_shape(value):
    """Read a decision sent in a near-miss shape as the decision it names.

    Smaller models put the right content under the wrong keys: ``facts: [...]``
    for blocks of kind fact, ``statement`` for ``text``, a bare ``answer``
    string, ``blocks`` as a JSON string, or no ``outcome`` or ``completeness``.
    Text and citations are never invented. Unlabeled text becomes a fact, the
    kind validation checks hardest; a missing completeness is partial exactly
    when the answer has a limitation, a question or an unresolved question,
    and a missing outcome is information (clarification for questions alone).
    A shape that is not clearly one decision is returned unchanged, so
    validation names the problem to the model as before.
    """
    if not isinstance(value, dict):
        return value
    original, value = value, dict(value)
    # outcome "partial" is completeness in the wrong field: an information answer.
    if value.get("outcome") in {"partial", "complete"}:
        value.setdefault("completeness", value["outcome"])
        value["outcome"] = "information"
    for key in _ANSWER_KEYS:  # An answer object nested once: {"answer": {"blocks": [...]}}.
        inner = value.get(key)
        if (isinstance(inner, dict) and "blocks" in inner
                and set(inner) <= set(FinalDecision.model_fields)):
            del value[key]
            for field, item in inner.items():
                value.setdefault(field, item)
    if isinstance(value.get("blocks"), str):
        value["blocks"] = _loads_closing(value["blocks"])
    if "blocks" not in value:
        blocks = []
        for key in [key for key in value if key in _BLOCK_LIST_KINDS]:
            items = value.pop(key)
            items = _loads_closing(items) if isinstance(items, str) and items[:1] == "[" else items
            for item in items if isinstance(items, (list, tuple)) else [items]:
                block = _repair_block(item, _BLOCK_LIST_KINDS[key])
                if block is None:
                    return original
                blocks.append(block)
        answers = [key for key in _ANSWER_KEYS if isinstance(value.get(key), str)]
        if not blocks and len(answers) == 1:
            blocks = [{"kind": "fact", "text": value.pop(answers[0])}]
        if not blocks:
            return original
        # One block and one citation list beside it: the citation is that block's.
        if len(blocks) == 1 and "evidence_ids" not in blocks[0] and "evidence_ids" in value:
            blocks[0]["evidence_ids"] = value.pop("evidence_ids")
        value["blocks"] = blocks
    elif isinstance(value["blocks"], (list, tuple)):
        blocks = [_repair_block(block) if isinstance(block, dict) else block
                  for block in value["blocks"]]
        if any(block is None for block in blocks):
            return original
        value["blocks"] = blocks
    blocks = value.get("blocks")
    if not isinstance(blocks, (list, tuple)) or not blocks:
        return original
    kinds = {block.get("kind") for block in blocks if isinstance(block, dict)}
    value.setdefault("outcome", "clarification" if kinds == {"question"} else "information")
    value.setdefault("completeness", "partial" if (
        kinds & {"limitation", "question"} or value.get("unresolved_questions")) else "complete")
    return value


def _coerce_embedded_json(value, model, *, unwrap_key: str):
    """Validate a tool argument that may arrive as a JSON-encoded string (EMO-006).

    Some OpenAI-compatible providers (MiMo) send an object field as a JSON string
    and occasionally wrap it once more as ``{"<unwrap_key>": {...}}``. Accept all
    three shapes so a valid decision is not rejected for serialization style.
    """
    if isinstance(value, str):
        value = _loads_closing(value) if model is FinalDecision else json.loads(value)
    if isinstance(value, dict) and set(value) == {unwrap_key}:
        value = value[unwrap_key]
        if isinstance(value, str):
            value = _loads_closing(value) if model is FinalDecision else json.loads(value)
    value = repair_arguments(value, model)
    if model is FinalDecision:
        value = repair_arguments(repair_decision_shape(value), model)
    # Route through JSON parsing: the strict models require tuple fields, and
    # strict JSON input accepts an array for a tuple where `model_validate`
    # would not.
    return model.model_validate_json(json.dumps(value))


class StateInput(ToolInputModel):
    # A provider may omit the optimistic revision; only the model writes its own
    # run state, so the current revision is what it last saw. Default to it rather
    # than rejecting the update and stranding its candidates.
    expected_revision: int | None = Field(default=None, ge=0)
    state: ResearchState

    @field_validator("state", mode="before")
    @classmethod
    def from_json(cls, value):
        return _coerce_embedded_json(value, ResearchState, unwrap_key="state")


class FinishInput(ToolInputModel):
    decision: FinalDecision

    @model_validator(mode="before")
    @classmethod
    def gather_decision(cls, data):
        """Decision fields sent beside ``decision``, or instead of it, belong inside it."""
        if not isinstance(data, dict):
            return data
        names = set(FinalDecision.model_fields) | set(_BLOCK_LIST_KINDS) | set(_ANSWER_KEYS)
        loose = {key: item for key, item in data.items() if key != "decision" and key in names}
        if not loose:
            return data
        rest = {key: item for key, item in data.items() if key not in loose}
        inner = rest.get("decision", {})
        if isinstance(inner, str):
            inner = _loads_closing(inner)
        if not isinstance(inner, dict) or any(
                key in inner and inner[key] != item for key, item in loose.items()):
            return data
        return {**rest, "decision": {**inner, **loose}}

    @field_validator("decision", mode="before")
    @classmethod
    def from_json(cls, value):
        return _coerce_embedded_json(value, FinalDecision, unwrap_key="decision")


class ResearchResult(ToolOutputModel):
    status: Literal["ok", "not_found", "incomplete", "conflict"] = "ok"
    data: dict[str, Any] = Field(default_factory=dict)
    next_cursor: str | None = None
    limitations: list[str] = Field(default_factory=list)


def _discovery_words(text):
    return set(re.findall(r"[\w]+", text.casefold())) - {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "i", "in",
        "is", "it", "of", "on", "or", "that", "the", "this", "to", "what", "which", "with",
    }


def _query_snippet(text: str, query: str, limit: int = 400) -> str:
    """Show the query-dense part of a long passage, not always its opening."""
    words = {word for word in re.findall(r"\w+", query.casefold()) if len(word) > 2}
    if not words or len(text) <= limit:
        return text[:limit]
    lower = text.casefold()
    best_start, best_score = 0, -1
    for start in range(0, len(text) - limit + 1, 80):
        window = lower[start:start + limit]
        score = sum(1 for word in words if word in window)
        if score > best_score:
            best_start, best_score = start, score
    snippet = text[best_start:best_start + limit]
    return (("…" if best_start else "") + snippet
            + ("…" if best_start + limit < len(text) else ""))


def _document_matches(sources, query):
    """Rank scoped metadata as discovery leads; matches establish no facts."""
    words = _discovery_words(query)
    ranked = []
    for pin in sources:
        title = _discovery_words(pin.title or "")
        labels = _discovery_words(" ".join((pin.filename, pin.publisher or "",
            pin.institution or "", pin.issuing_unit or "", pin.edition or "",
            *pin.document_roles, *(label for values in pin.applicability.values()
                                  for label in values))))
        score = 3 * len(words & title) + len(words & labels)
        if score:
            ranked.append((-score, pin.filename, str(pin.source_id), pin))
    return [entry[-1] for entry in sorted(ranked)]


def _source_metadata(pin, *, compact=False):
    """Verified discovery metadata, including explicit unknown applicability."""
    metadata = {
        "source_kind": pin.source_kind, "filename": pin.filename, "source_title": pin.title,
        "publisher": pin.publisher, "institution": pin.institution, "issuing_unit": pin.issuing_unit,
        "source_url": pin.source_url, "edition": pin.edition, "published_at": pin.published_at,
        "acquired_at": pin.acquired_at, "geography": pin.geography, "occupation_id": pin.occupation_id,
        "document_roles": list(pin.document_roles),
        "applicability": {key: list(values) for key, values in pin.applicability.items()},
        "applicability_status": pin.applicability_status, "metadata_revision": pin.metadata_revision,
    }
    if not compact:
        return metadata
    omitted = set()
    for name, limit in {"filename": 180, "source_title": 180, "publisher": 180,
                        "institution": 120, "issuing_unit": 120, "source_url": 240,
                        "edition": 120, "geography": 120, "occupation_id": 100}.items():
        value = metadata[name]
        if value is not None and len(value.encode("utf-8")) > limit:
            metadata[name] = value.encode("utf-8")[:limit - 3].decode("utf-8", errors="ignore") + "…"
            omitted.add(name)
    # Keep whole short labels: cutting a restriction midway could change its meaning.
    roles = [role for role in metadata["document_roles"]
             if len(role.encode("utf-8")) <= 120][:3]
    if roles != metadata["document_roles"]:
        omitted.add("document_roles")
    metadata["document_roles"] = roles
    short_labels = {dimension: [label for label in labels if len(label.encode("utf-8")) <= 120][:2]
                    for dimension, labels in metadata["applicability"].items()}
    applicability = {dimension: labels for dimension, labels in short_labels.items() if labels}
    applicability = dict(list(applicability.items())[:3])
    if applicability != metadata["applicability"]:
        omitted.add("applicability")
    metadata["applicability"] = applicability
    # 30 browse leads must fit the tool's 64 KiB envelope, including their handles.
    secondary = iter(("source_url", "source_title", "issuing_unit", "institution",
                      "applicability", "document_roles", "published_at", "acquired_at",
                      "geography", "occupation_id"))
    while True:
        metadata["metadata_truncated"] = bool(omitted)
        metadata["metadata_omitted_fields"] = sorted(omitted)
        if omitted:
            metadata["metadata_note"] = "Read this handle for complete source metadata."
        if len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) <= 1536:
            return metadata
        name = next(secondary)
        metadata.pop(name)
        omitted.add(name)


def plain_problems(terms) -> list[str]:
    """A checked schedule's problems as sentences a student reads."""
    sentences = []
    for term in terms:
        number = term["term"]
        for problem in term.get("problems", ()):
            if problem["kind"] == "over_credit_cap":
                sentences.append(f"Term {number} has {problem['credits']:g} credits, over the "
                                 f"{problem['cap']:g}-credit load")
            elif problem["kind"] == "over_course_cap":
                sentences.append(f"Term {number} has {problem['courses']} courses, over the "
                                 f"{problem['cap']}-course load")
        for course in term["courses"]:
            code = course["code"]
            for problem in course.get("problems", ()):
                kind = problem["kind"]
                if problem.get("not_in_schedule"):
                    absent = ", ".join(problem["not_in_schedule"])
                    sentences.append(f"{code} needs {absent}, which the schedule does not include")
                elif problem.get("too_late"):
                    late = ", ".join(f"{c} (term {t})" for c, t in problem["too_late"].items())
                    sentences.append(f"{code} in term {number} needs {late} first")
                elif kind == "not_offered":
                    sentences.append(f"{code} is not offered in {problem['season']}; it runs in "
                                     + " and ".join(problem.get("offered_in", ())))
                elif kind == "already_completed":
                    sentences.append(f"{code} is already done")
                elif kind == "repeated":
                    sentences.append(f"{code} appears twice")
                elif kind in {"not_a_course", "retired"}:
                    sentences.append(f"{code} is not a current course")
    return sentences


def plan_problem_labels(terms) -> list[str]:
    """One line per problem in a checked schedule: "DATASCI 210 in term 1: ..."."""
    labels = []
    for term in terms:
        labels += [f"term {term['term']}: {p['kind'].replace('_', ' ')}"
                   for p in term.get("problems", ())]
        for course in term["courses"]:
            for problem in course.get("problems", ()):
                detail = ""
                if problem.get("too_late"):
                    detail += " (" + ", ".join(f"{code} is in term {when}" for code, when
                                               in problem["too_late"].items()) + ")"
                if problem.get("not_in_schedule"):
                    detail += " (not in the schedule: " + ", ".join(
                        problem["not_in_schedule"]) + ")"
                if problem.get("offered_in"):
                    detail += " (offered " + "/".join(problem["offered_in"]) + ")"
                labels.append(f"{course['code']} in term {term['term']}: "
                              f"{problem['kind'].replace('_', ' ')}{detail}")
    return labels


class ResearchRegistry(ToolRegistry):
    """Recoverable, bounded schema feedback without echoing model argument values."""

    def __init__(self, specs, session):
        super().__init__(specs)
        self.session = session

    def invoke(self, tool_id, arguments, scope):
        try:
            return super().invoke(tool_id, arguments, scope)
        except ToolPermissionDenied:
            return ResearchResult(status="not_found")
        except ToolInputError as exc:
            cause = exc.__cause__
            problems = ["Arguments failed schema validation."]
            if isinstance(cause, ValidationError):
                errors = sorted(cause.errors(include_input=False, include_context=False, include_url=False),
                                key=lambda e: len(e["loc"]))
                problems = [".".join(map(str, e["loc"])) + ": " + e["msg"] for e in errors[:8]]
            self.session.validation_hint = "; ".join(problems)[:2000]
            self.session.store.record_action(self.session.run.run_id, action_kind="invalid_tool_arguments",
                                             details={"tool": tool_id, "problems": problems})
            # Marked so the controller counts a malformed call as a format slip,
            # not as one of the corrections an answer's content gets.
            return ResearchResult(status="conflict", data={"schema_error": True},
                                  limitations=problems)


#: What the server read about a course that no evidence passage holds.
COURSE_FACT_FIELDS = ("title", "required_by", "named_by_programs", "offering_note", "requirement_hold",
                      "special_course")
COURSE_FACT_TERMS = 4
COURSE_FACT_COURSES = 20
#: The most one evidence step may read.
MAX_READ_BYTES = 48_000
#: Requirement items in one program read.
PROGRAM_PAGE_ITEMS = 30
#: Programs listed on one course record.
MAX_NAMING_PROGRAMS = 40
#: Program lines a course read carries, and how much of each line.
MAX_PROGRAM_LINES = 30
MAX_PROGRAM_LINE_CHARS = 160
_PROGRAM_QUESTION_RE = re.compile(r"\b(?:majors?|minors?|programs?|degrees?)\b", re.IGNORECASE)
# A line match names a course; it never shows a degree requirement is done.
_REQUIREMENT_MET_RE = re.compile(
    r"\b(?:satisf(?:y|ies|ied|ying)|fulfil+(?:s|ed|ling)?|meets?|met|completed?|finish(?:es|ed)?)\b"
    r"[^.;\n]{0,60}\b(?:requirements?|lines?)\b", re.IGNORECASE)
_NEGATED_RE = re.compile(r"\b(?:not|never|cannot|can't|isn't|aren't|whether)\b[^.;\n]{0,30}$",
                         re.IGNORECASE)
# "Which majors need MATH 221": program_lines is already the whole answer.
_WHICH_PROGRAMS_RE = re.compile(
    r"\b(?:which|what|any)\b.*\b(?:majors?|minors?|programs?|degrees?)\b.*"
    r"\b(?:need|needs|require|requires|use|uses|include|includes)\b", re.IGNORECASE)
#: Courses opened for the model in one step; the evidence register has its own limit.
MAX_AUTO_READ_COURSES = 12
#: Topic groups and courses per group a suggestion returns, closest to the goal first.
MAX_SUGGESTED_GROUPS = 3
MAX_SUGGESTED_COURSES = 12


def course_stem(code: str) -> str:
    """Subject and number without the campus mark or suffix: ENG_OX 341W is ENG 341."""
    return re.sub(r"[A-Z]+$", "", code.replace("_OX", ""))


_FORMER_SUBJECTS = {new: old for old, new in SUBJECT_RENAMES.items()}


def _former_code(code: str) -> str | None:
    """The code a renamed subject's course had before: DATASCI 190 was QTM 190."""
    subject, _, rest = code.partition(" ")
    return f"{_FORMER_SUBJECTS[subject]} {rest}" if subject in _FORMER_SUBJECTS and rest else None


def _current_code(code: str) -> str:
    """A term listing's printed code under its subject's current name."""
    subject, _, rest = code.partition(" ")
    return f"{SUBJECT_RENAMES[subject]} {rest}" if subject in SUBJECT_RENAMES and rest else code


def _identity_stem(code: str) -> str:
    """The stem under a subject's current name: QTM_OX 100 and DATASCI_OX 100 share one."""
    return _current_code(course_stem(code))


def offering_note(code: str, checked: list[str], variants: list[str]) -> str:
    """Say what the Atlas terms show for a course that none of them list."""
    span = f"{checked[0]} to {checked[-1]}"
    if variants:
        return (f"{code} is in no Course Atlas term from {span}, but {', '.join(variants)} "
                "is. Advise from that code.")
    return (f"{code} is in no Course Atlas term from {span}. It is no longer offered, even "
            "though a catalog record or a requisite may still name it.")


# A grading-basis question, and a program line that states a grading rule.
_GRADING_ASKED = re.compile(
    r"(?<![a-z])s[/-]u(?![a-z])|pass[/-]fail|letter[- ]grade|satisfactory|grading basis",
    re.IGNORECASE)
_GRADING_LINE = re.compile(r"letter grade|(?<![A-Za-z])S/U(?![A-Za-z])|pass/fail|satisfactory",
                           re.IGNORECASE)
MAX_GRADING_ITEMS = 6

_DEGREE_NAMED = re.compile(r"\b(?:b\.?a\.?|b\.?s\.?|bachelor)\b", re.IGNORECASE)


def other_degrees(pin, programs) -> list:
    """The same subject and kind under another degree: Computer Science (BA) for its BS."""
    subject = _program_subject(pin.title)
    return [other for other in programs if other.program_id != pin.program_id
            and other.kind == pin.kind and other.degree != pin.degree
            and _program_subject(other.title) == subject]


RELATED_PROGRAMS = 6
# Psychology (BS) names 131 courses and shares five with Mathematics (BA); a
# neighbour shares a real part of its own list.
_RELATED_MIN_SHARE = 0.15


def related_programs(conn, pin, programs) -> list:
    """Majors and minors that name the most of the same courses as this one.

    Mathematics (BA) gives Economics and Mathematics, Applied Mathematics and
    Statistics, Computer Science: the neighbours a student early in a subject may
    like more. From the parsed requirement lines; one entry per subject.
    """
    by_id = {other.program_id: other for other in programs}
    rows = conn.execute(queries.get("research_related_programs"), {
        "program_id": pin.program_id, "program_ids": list(by_id)}).fetchall()
    seen, found = {_program_subject(pin.title)}, []
    for row in rows:
        other = by_id[row["program_id"]]
        subject = _program_subject(other.title)
        if subject in seen or row["shared"] / row["total"] < _RELATED_MIN_SHARE:
            continue
        seen.add(subject)
        found.append((other, list(row["codes"])))
        if len(found) == RELATED_PROGRAMS:
            break
    return found


_SMALL_TITLE_WORDS = {"and", "of", "the", "in", "for", "on", "with", "to"}


def _display_title(title: str) -> str:
    """'COMPUTER SCIENCE (BS)' as a sentence names it: 'Computer Science (BS)'."""
    name, paren, rest = title.partition(" (")
    words = [word if not word.isupper() else
             word.lower() if index and word.lower() in _SMALL_TITLE_WORDS else word.capitalize()
             for index, word in enumerate(name.split())]
    return " ".join(words) + (paren + rest if paren else "")


def _program_subject(title: str) -> str:
    return re.sub(r"\s*\(.*$", "", title).casefold()


def _term_offerings(pin) -> bool:
    return "course_offerings" in pin.document_roles


def _course_records(pin) -> bool:
    """The course master: thousands of course descriptions, read through course search."""
    return "course_catalog" in pin.document_roles


def _opened_chunks(reads):
    """A course opened in bulk is its record: cards would crowd out the other courses."""
    return [c for r in reads for c in r.chunks[:1]]


def _within_read_limit(chunks):
    """Chunks in order, without repeats, up to what one evidence step may read."""
    kept, size = {}, 0
    for chunk in chunks:
        length = len(chunk.text.encode())
        if chunk.chunk_id not in kept and size + length <= MAX_READ_BYTES:
            kept[chunk.chunk_id] = chunk
            size += length
    return list(kept.values())


def subject_level_codes(conn, *, collection_id, subject, min_level, max_level) -> list[str]:
    """Current course codes of one subject within a level range, in code order."""
    return [row["code"] for row in conn.execute(queries.get("subject_level_codes"), {
        "collection_id": collection_id, "subject": subject, "min_level": min_level,
        "max_level": max_level, "limit": MAX_SUBJECT_COURSES})]


def group_courses(conn, *, collection_id, codes) -> dict:
    """Sort exact course codes into their deepest learned topic groups.

    The grouping is data from the current topic build, never a model's guess;
    a code the build places in no topic is reported as ungrouped.
    """
    normalized = list(dict.fromkeys(
        code for value in codes if (code := normalize_code(value)) is not None))
    rows = conn.execute(queries.get("course_topics"), {
        "collection_id": collection_id, "codes": normalized}).fetchall() if normalized else []
    members: dict[str, list] = {}
    topics: dict[str, tuple[int, str, str]] = {}
    for row in rows:
        cluster = str(row["cluster_id"])
        members.setdefault(cluster, []).append({"code": row["code"], "title": row["title"]})
        topics[cluster] = (row["level"], row["label"], cluster)
    # Deepest topics first, then by label: two builds group the same courses the
    # same way, and a shallower department name never hides a specific topic.
    ordered = sorted(members, key=lambda cluster: (
        -topics[cluster][0], topics[cluster][1], cluster))
    groups = [{"topic": topics[cluster][1],
               "courses": sorted(members[cluster], key=lambda course: course["code"])}
              for cluster in ordered]
    grouped = {course["code"] for group in groups for course in group["courses"]}
    return {"groups": groups, "ungrouped": [code for code in normalized if code not in grouped]}


@dataclass
class _CourseBook:
    """Course records and requirements read for one plan or plan check."""

    courses: dict = dataclass_field(default_factory=dict)
    records: dict = dataclass_field(default_factory=dict)
    credits: dict = dataclass_field(default_factory=dict)
    assumed_grades: list = dataclass_field(default_factory=list)


class ResearchSession:
    def __init__(self, conn, scope, store, run, *, settings, config, embedder,
                 artifact_references=()):
        self.conn, self.scope, self.store, self.run = conn, scope, store, run
        self.settings, self.config, self.embedder = settings, config, embedder
        # Tuples, not model objects: the pure validator only needs exact identities.
        refs: list[tuple[str, str]] = []
        details: dict[tuple[str, str], tuple[str, str]] = {}
        for item in artifact_references or ():
            if isinstance(item, (tuple, list)):
                key = (str(item[0]), str(item[1]))
            elif isinstance(item, dict):
                key = (str(item["artifactId"]), str(item["revisionId"]))
                spec = item.get("spec")
                if isinstance(spec, dict) and spec.get("kind") in {"document", "workbook", "html"}:
                    details[key] = (spec["kind"], str(spec.get("title") or "Artifact")[:200])
            else:
                key = (str(item.artifactId), str(item.revisionId))
                spec = getattr(item, "spec", None)
                if isinstance(spec, dict) and spec.get("kind") in {"document", "workbook", "html"}:
                    details[key] = (spec["kind"], str(spec.get("title") or "Artifact")[:200])
            refs.append(key)
        self.artifact_references = set(refs)
        self.artifact_reference_list = tuple(dict.fromkeys(refs))
        self.artifact_reference_details = details
        self.handles: dict[str, tuple[str, Any]] = {}
        self.cursors: dict[str, tuple[str, Any]] = {}
        self.program_reads = {}
        self.program_positions = {}
        self.program_sizes = {}
        self.program_cursors = {}
        self.pending_policy_reads: tuple[str, ...] = ()
        # Public web search, set by query_service only on a turn the route allows it.
        self.web = None
        self.web_calls = 0
        self._course_codes: frozenset[str] | None = None
        self._master_codes: frozenset[str] = frozenset()
        self._retired_codes: frozenset[str] | None = None
        self.actions = []
        # The question router's route (set by query_service); without one, no
        # general advice is allowed and nothing extra must be searched.
        self.route = None
        self.route_policy = Policy()
        self.prefetch: list[dict] = []
        # The distress tier's fixed text, written by code around the answer.
        self.support_first: str | None = None
        self.support_last: str | None = None
        self.strip_contacts = False
        self.checks: dict[str, dict] = {}
        self.unavailable_preparation_check_ids: set[str] = set()
        # Term plans the server ran this turn, by check id.
        self.term_plans: dict[str, dict] = {}
        self.plan_checks: dict[str, dict] = {}
        self.corrective_calls = 0
        self.unlock_results: list[dict] = []
        self.grading_rules: list[tuple[str, str, str]] = []
        self.entity_evidence: dict[str, set[str]] = {}
        self.active: list[str] = []
        self.supplied: set[str] = set()
        self.decision = None
        self.rejected_decision = None
        self.question = None
        # The advisor's fixed instructions, so a reply that repeats them is refused.
        self.instructions = None
        # The student asked for something to keep; a reply must not call it ready.
        self.artifact_requested = False
        self.history_context = None
        self.execution_id = None
        self.new_evidence = 0
        self.read_count = 0
        self.course_facts: dict[str, dict] = {}
        self.follow_on_codes: set[str] = set()
        # Set when the server already holds the whole answer, so the next step is writing it.
        self.answer_in_hand = ""
        self.must_name: set[str] = set()
        self.must_name_degrees: set[str] = set()
        self.other_degree_titles: dict[str, str] = {}
        self.line_facts: dict[str, list] = {}
        self.audit_matched_lines_only = False
        self.read_keys: set[tuple] = set()
        self.discovery_count = 0
        self.state = None
        self.validation_hint = ""
        self.remaining_limits = {}
        self.workspace = None
        self.prior_workspace = None
        self.recall_page = None
        self.conversation_page = None

    def open_workspace(self, conversation_id):
        if conversation_id is None:
            return
        self.workspace = ConversationWorkspace(self.conn, self.scope, self.store, conversation_id)
        self.prior_workspace = self.workspace.checkpoint(
            self.handle, max_bytes=self.config.research.max_state_bytes)
        self.recall_page = self.recall(RecallInput(), None).model_dump(mode="json")
        self.store.record_action(self.run.run_id, action_kind="workspace_opened", details={
            "checkpoint_run_id": self.prior_workspace.get("run_id") if self.prior_workspace else None,
            "recall_handles": [item["handle"] for item in self.recall_page["data"]["references"]]})

    def recall(self, value, _scope):
        if self.workspace is None:
            return ResearchResult(status="not_found")
        if value.handles:
            if value.cursor or value.query:
                return ResearchResult(status="conflict", limitations=[
                    ("Handle mode accepts memory handles only; omit query and cursor. "
                     "Use query without handles to search, or cursor without handles to page.")])
            for handle in value.handles:
                found = self.handles.get(handle)
                if found is not None and found[0] != "memory":
                    tool = "advisor_read_courses" if found[0] == "course" else (
                        "advisor_read_program" if found[0] == "program" else "advisor_read_document")
                    return ResearchResult(status="conflict", limitations=[
                        f"This is a {found[0]} handle, not a memory handle; use {tool} with it."])
            identities = [self.resolve(h, "memory") for h in value.handles]
            sources = {source for source, _chunk in identities}
            with self.conn.transaction():
                verify_sources(self.conn, self.scope, sources)
                chunks = exact_chunks(
                    self.conn,
                    {s: self.scope.sources[s].index_revision for s in sources if s in self.scope.sources},
                    [chunk for _source, chunk in identities],
                )
            self.conn.commit()
            # Reopening memory must restore entity refs so recommendations /
            # identity checks still see the course or program that was read.
            prior_refs = {
                e.chunk_id: e.entity_refs
                for e in self.store.evidence(self.run.run_id) if e.entity_refs
            }
            refs = {}
            for chunk in chunks.values():
                key = str(chunk.chunk_id)
                if key in prior_refs:
                    refs[chunk.chunk_id] = prior_refs[key]
                    continue
                codes = tuple(canonical_codes_in(chunk.locator_label or ""))
                if codes:
                    refs[chunk.chunk_id] = codes
            ids = self.acquire(list(chunks.values()), refs=refs, action="recall_evidence")
            missing = [h for h, (_s, chunk) in zip(value.handles, identities, strict=True)
                       if chunk not in chunks]
            return ResearchResult(status="incomplete" if missing else "ok", data={
                "evidence_ids": ids, "unavailable_handles": missing},
                limitations=["Some earlier chunks are no longer indexed; search current sources."]
                if missing else [])
        query, key, offset = self._workspace_position(value, "recall:", 0)
        rows, next_offset = self.workspace.references(query, offset)
        references = [{"handle": self.handle("memory", (r["source_id"], r["chunk_id"])),
                       "source_name": r["filename"][:180], "locator_label": (r["locator_label"] or "")[:180],
                       "discovery_only": True} for r in rows]
        cursor = self._workspace_cursor(key, next_offset) if next_offset is not None else None
        result = ResearchResult(data={"references": references, "discovery_only": True, "query": query}, next_cursor=cursor)
        self.recall_page = result.model_dump(mode="json")
        return result

    def conversation(self, value, _scope):
        if self.workspace is None:
            return ResearchResult(status="not_found")
        query, key, (sequence, offset) = self._workspace_position(value, "conversation:", (1, 0))
        turns, next_position = self.workspace.turns(query, sequence=sequence, offset=offset)
        cursor = self._workspace_cursor(key, next_position) if next_position is not None else None
        result = ResearchResult(data={"turns_untrusted": turns, "is_source_evidence": False, "query": query},
                                next_cursor=cursor, limitations=[
                                    "No conversation turns matched. Use query='' without a cursor to browse saved turns."]
                                if not turns and query else [])
        self.conversation_page = result.model_dump(mode="json")
        self.store.record_action(self.run.run_id, action_kind="read_conversation", details={
            "query": query, "turn_spans": [{"sequence": t["sequence"],
                "text_offset": t["text_offset"], "text_characters": len(t["text"]),
                "complete": t["complete"]} for t in turns], "next_cursor": cursor})
        return result

    def _workspace_position(self, value, prefix, default):
        if value.cursor:
            issued = self.cursors.get(value.cursor)
            if issued is None or not issued[0].startswith(prefix):
                raise NotInScope(value.cursor)
            key, position = issued
            return key[len(prefix):], key, position
        key = prefix + value.query
        return value.query, key, default

    def _workspace_cursor(self, key, position):
        cursor = "c_" + uuid5(self.run.run_id, f"{key}:{position}").hex
        self.cursors[cursor] = (key, position)
        return cursor

    def tool_scope(self, check_cancelled):
        return ToolScope(self.scope.workspace_key,
                         frozenset({ToolCapability.CORPUS_RESEARCH, ToolCapability.SOURCE_READ}),
                         frozenset(self.handles), check_cancelled)

    def handle(self, kind, identity):
        handle = "h_" + uuid5(self.run.run_id, f"{kind}:{identity}").hex
        if handle not in self.handles:
            self.discovery_count += 1
        self.handles[handle] = (kind, identity)
        return handle

    def resolve(self, handle, kind):
        found = self.handles.get(handle)
        if not found or found[0] != kind:
            raise NotInScope(handle)
        return found[1]

    def offset(self, cursor, key):
        if cursor is None:
            return 0
        found = self.cursors.get(cursor)
        if found is None or found[0] != key:
            raise NotInScope(cursor)
        return found[1]

    def page(self, rows, value, size, tool):
        key = json_digest({"tool": tool, "args": value.model_dump(exclude={"cursor"}),
                           "scope": self.scope.digest})
        offset = self.offset(value.cursor, key)
        next_cursor = None
        if offset + size < len(rows):
            next_cursor = "c_" + uuid5(self.run.run_id, f"{key}:{offset + size}").hex
            self.cursors[next_cursor] = (key, offset + size)
        return rows[offset:offset + size], next_cursor

    def acquire(self, chunks, *, refs=(), complete=True, action="read", progress_key=None):
        before = len(self.store.evidence(self.run.run_id))
        read_bytes = sum(len(c.text.encode()) for c in chunks)
        existing = self.store.evidence(self.run.run_id)
        known = {(e.source_id, e.source_revision, e.chunk_id) for e in existing}
        added = [c for c in chunks if (str(c.source_id), c.source_revision, str(c.chunk_id)) not in known]
        if (len(existing) + len(added) > self.config.research.max_evidence_items
                or sum(len(e.exact_text.encode()) for e in existing)
                + sum(len(c.text.encode()) for c in added) > self.config.research.max_evidence_bytes):
            raise EvidenceLimit("configured evidence register limit reached")
        if read_bytes > MAX_READ_BYTES:
            raise EvidenceLimit("read is too large; use a smaller source page")
        result = self.store.acquire(self.run.run_id, [
            Acquired(c, self.scope.sources[c.source_id],
                     tuple(refs.get(c.chunk_id, ())) if isinstance(refs, dict) else tuple(refs),
                     complete) for c in chunks
        ], action_kind=action, summary=action, tool_execution_id=self.execution_id)
        # A reread must bring its exact evidence back into the next bounded
        # request, rather than leave it behind older chunks that already filled it.
        self.active = list(dict.fromkeys([*result.evidence_ids, *self.active]))
        self.new_evidence += len(self.store.evidence(self.run.run_id)) - before
        records = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        for chunk in chunks:
            entities = refs.get(chunk.chunk_id, ()) if isinstance(refs, dict) else refs
            for entity in entities:
                self.entity_evidence.setdefault(entity, set()).add(records[str(chunk.chunk_id)])
        key = progress_key if progress_key is not None else (action,)
        if key not in self.read_keys:
            self.read_keys.add(key)
            self.read_count += bool(added)
        return list(result.evidence_ids)

    def web_search(self, value, _scope):
        """Read public web pages for a topic Emory's records cannot answer."""
        if self.web is None:
            raise NotInScope
        if self.web_calls >= self.settings.web_search_max_calls:
            raise InvalidResearchRecord(
                ["This turn's web searches are used up; answer from what you have."])
        problem = web_query_problem(value.query, self.question)
        if problem:
            raise InvalidResearchRecord([problem])
        self.web_calls += 1
        try:
            pages = self.web.search(value.query, limit=WEB_RESULTS)
        except ProviderError:
            return ResearchResult(status="incomplete", limitations=[(
                "Web search is unavailable right now; answer from Emory records and say "
                "what you could not look up.")])
        passages = [WebPassage(page.title, page.url, text)
                    for page in pages for text in web_passages(page.content, value.query)]
        if not passages:
            return ResearchResult(status="not_found",
                                  limitations=["The web search found nothing readable."])
        before = len(self.store.evidence(self.run.run_id))
        result = self.store.acquire_web(self.run.run_id, passages, query=value.query,
                                        tool_execution_id=self.execution_id)
        records = {e.evidence_id: e for e in self.store.evidence(self.run.run_id)}
        self.active = list(dict.fromkeys([*result.evidence_ids, *self.active]))
        self.new_evidence += len(records) - before
        self.read_count += 1
        found: dict[str, dict] = {}
        for evidence_id in result.evidence_ids:
            record = records[evidence_id]
            page = found.setdefault(record.source_id, {
                "title": record.title, "site": record.publisher,
                "source_kind": record.source_kind, "evidence_ids": []})
            page["evidence_ids"].append(evidence_id)
        return ResearchResult(
            data={"evidence_ids": list(result.evidence_ids), "pages": list(found.values())},
            limitations=[
                ("Web pages are not Emory records: cite them in blocks of their own, with no "
                 "course code or Emory rule in the block."),
                *([("Pages with source_kind=word_of_mouth are what other people say, "
                    "unverified: only a perspective block may cite them.")]
                  if any(page["source_kind"] == "word_of_mouth" for page in found.values())
                  else [])])

    def browse(self, value, _scope):
        from app.advising.research_repository import list_programs

        pins = list_programs(self.scope, kind=value.kind, department=value.department)
        page, cursor = self.page(pins, value, 30, "browse")
        verify_sources(self.conn, self.scope, {pin.source_id for pin in page})
        self.conn.commit()
        return ResearchResult(data={"programs": [
            {"handle": self.handle("program", p.program_id), "title": p.title,
             "kind": p.kind, "binding_status": p.binding_status,
             **_source_metadata(self.scope.sources[p.source_id], compact=True)} for p in page
        ]}, next_cursor=cursor)

    def search(self, value, _scope):
        if value.kind == "any" and self.route_policy.search_kind:
            # The route narrows a plain search; a named kind is the model's choice.
            value = value.model_copy(update={"kind": self.route_policy.search_kind})
        policy_kinds = {"institutional_policy", "institutional_catalog",
                        "institutional_department", "institutional_publication"}
        # A policy search reads rules and guidance. Course descriptions share the
        # catalog category but would crowd them out ("ATTENTION!: Reading,
        # Focusing" above academic coaching); courses have their own search kind.
        sources = [s.source_id for s in self.scope.sources.values() if
                   (value.kind != "policy" or s.source_kind in policy_kinds)
                   and (value.kind != "career_reference" or s.source_kind == "career_reference")
                   and not (value.kind in {"policy", "document"} and _term_offerings(s))
                   and not (value.kind == "policy" and _course_records(s))]
        verify_sources(self.conn, self.scope, sources)
        self.conn.commit()
        outcome = retrieve(self.conn, collection_id=self.scope.collection_id, query=value.query,
                           config=replace(self.config, fusion=replace(
                               self.config.fusion, cited_set_size=24)), embedder=self.embedder,
                           embed_model=self.settings.embedding_model_id, source_ids=sources,
                           workspace_key=self.scope.workspace_key)
        self.conn.commit()
        chunks = getattr(outcome, "chunks", [])
        leads = []
        if value.kind in {"any", "program"}:
            terms = [word for word in re.findall(r"\w+", expand_program_names(value.query))
                     if len(word) > 2]
            patterns = [f"%{word}%" for word in terms]
            found = self.conn.execute(queries.get("research_search_programs"), {
                "collection_id": self.scope.collection_id, "source_ids": sources,
                "patterns": patterns, "query": " OR ".join(terms)}).fetchall()
            ranks = {r["program_id"]: float(r["score"]) for r in found}
            supported = self.conn.execute(queries.get("research_programs_for_chunks"), {
                "chunk_ids": [c.chunk_id for c in chunks]}).fetchall()
            scores = {c.chunk_id: c.normalized_score for c in chunks}
            for row in supported:
                ranks.setdefault(row["program_id"], scores[row["chunk_id"]] * 0.05)
            # A program named in the student's own words outranks every partial match, and
            # the longest name wins: "religion and anthropology" is not "anthropology".
            asked = f"{value.query} {self.question or ''}".casefold()
            for pin in self.scope.programs.values():
                subject = _program_subject(pin.title)
                if subject in asked:
                    ranks[pin.program_id] = 1_000.0 + len(subject)
            for pin in sorted(self.scope.programs.values(), key=lambda p: (-ranks.get(p.program_id, -1), p.title)):
                if pin.program_id in ranks and (not value.department or
                        value.department.casefold() in (pin.department or "").casefold()):
                    leads.append({"kind": "program", "_identity": pin.program_id,
                                  "title": pin.title,
                                  **_source_metadata(self.scope.sources[pin.source_id], compact=True)})
        if value.kind in {"any", "course"}:
            locators = [c.locator_id for c in self._lead_chunks(chunks)]
            courses = self.conn.execute(queries.get("research_lead_courses"), {
                "collection_id": self.scope.collection_id, "source_ids": sources,
                "locator_ids": locators}).fetchall()
            # A title in the student's own words is the course, whatever the passages found.
            titled = self.conn.execute(queries.get("research_courses_titled_in"), {
                "collection_id": self.scope.collection_id, "source_ids": sources,
                "text": f"{value.query} {self.question or ''}".casefold()}).fetchall()
            seen = set()
            for row in [*titled, *courses]:
                if row["canonical_code"] not in seen:
                    seen.add(row["canonical_code"])
                    leads.append({"kind": "course", "_identity": row["code"],
                                  "code": row["code"], "title": row["title"],
                                  **_source_metadata(self.scope.sources[row["source_id"]], compact=True)})
        if value.kind not in {"course", "program"}:
            lexical = next((run.candidates for run in outcome.trace.seams if run.name == "keyword"), [])
            lexical_rank = {candidate.chunk_id: i for i, candidate in enumerate(lexical)}
            section_chunks = sorted(chunks, key=lambda c: lexical_rank.get(c.chunk_id, len(lexical)))
            snippets: dict[Any, str] = {}
            for chunk in section_chunks:
                snippets.setdefault(chunk.source_id, _query_snippet(chunk.text, value.query))
            seen = set()
            matches = _document_matches((self.scope.sources[s] for s in sources), value.query)
            exact_names = [pin for pin in matches if pin.filename.casefold() in value.query.casefold()
                           or pin.title and pin.title.casefold() in value.query.casefold()]
            grounded = [self.scope.sources[c.source_id] for c in section_chunks
                        if c.chunk_id in lexical_rank]
            for pin in [*exact_names, *grounded, *matches,
                        *(self.scope.sources[c.source_id] for c in chunks)]:
                if pin.source_id in seen or _term_offerings(pin):
                    continue
                seen.add(pin.source_id)
                metadata = _source_metadata(pin, compact=True)
                leads.append({"kind": "document", "_identity": pin.source_id,
                              "title": metadata.get("source_title") or metadata["filename"], **metadata,
                              "snippet": snippets.get(pin.source_id, ""), "discovery_only": True,
                              "matching_sections": [{
                                  "handle": self.handle("section", (chunk.source_id, chunk.chunk_index)),
                                  "title": chunk.locator_label,
                              } for chunk in section_chunks if chunk.source_id == pin.source_id][:4]})
        if value.kind == "any":
            # Every discovery kind gets room on the first page. Otherwise a broad
            # program match can hide the admissions or checklist document entirely.
            groups = [[lead for lead in leads if lead["kind"] == kind]
                      for kind in ("program", "document", "course")]
            leads = [lead for row in zip_longest(*groups) for lead in row if lead is not None]
        self.conn.commit()
        page, cursor = self.page(leads, value, 12, "search")
        self.pending_policy_reads = ()
        for lead in page:
            identity = lead.pop("_identity")
            lead["handle"] = self.handle(lead["kind"], identity)
            if lead["kind"] == "document" and lead.get("matching_sections"):
                # Keep the lead on the matching section. The document-start
                # handle is returned by the read itself, after the model has
                # seen what the section contains.
                lead["handle"] = lead["matching_sections"][0]["handle"]
                lead["read_scope"] = "matching_section"
                if value.kind == "policy" and not self.pending_policy_reads:
                    # The model must read the policy before searching again, but
                    # it must be able to reach every section the search
                    # matched. Pinning it to the first matched section - which
                    # the keyword seam ranks, not the retrieval score - makes
                    # the rule unreachable when a different section of the same
                    # document holds it.
                    self.pending_policy_reads = tuple(
                        section["handle"] for section in lead["matching_sections"])
        requirement_documents = []
        if value.kind == "program":
            # A verified checklist need not have a parsed program projection.
            # Keep it discoverable when a program-only search misses that record.
            eligible = (self.scope.sources[s] for s in sources
                        if self.scope.sources[s].source_kind in policy_kinds
                        and {"requirements", "checklist"} & set(self.scope.sources[s].document_roles))
            for pin in _document_matches(eligible, value.query)[:3]:
                matching = next((c for c in chunks if c.source_id == pin.source_id), None)
                handle = (self.handle("section", (pin.source_id, matching.chunk_index)) if matching
                          else self.handle("document", pin.source_id))
                requirement_documents.append({"handle": handle, "kind": "document",
                    **_source_metadata(pin, compact=True), "discovery_only": True})
        self.store.record_action(self.run.run_id, action_kind="search", details={
            "query": value.query, "kind": value.kind, "leads": page,
            "requirement_documents": requirement_documents},
            child_trace_id=outcome.trace.trace_id)
        return ResearchResult(data={"leads": page, "requirement_documents": requirement_documents,
                                    "discovery_only": True}, next_cursor=cursor)

    def _exact_chunks(self, chunk_ids, sources):
        with self.conn.transaction():
            verify_sources(self.conn, self.scope, sources)
            found = exact_chunks(
                self.conn, {s: p.index_revision for s, p in self.scope.sources.items()}, chunk_ids)
        self.conn.commit()
        return found

    def _lead_chunks(self, chunks):
        from app.advising.research_repository import exact_chunks

        with self.conn.transaction():
            verify_sources(self.conn, self.scope, {c.source_id for c in chunks})
            result = exact_chunks(self.conn, {s: p.index_revision for s, p in self.scope.sources.items()},
                                  [c.chunk_id for c in chunks])
        self.conn.commit()
        return list(result.values())

    def program(self, value, _scope):
        pid = self.resolve(value.handle, "program")
        read = read_program(self.conn, self.scope, pid)
        self.conn.commit()
        try:
            items, cursor = self.page(list(read.items), value, PROGRAM_PAGE_ITEMS, "program")
        except NotInScope:
            raise InvalidResearchRecord([
                ("This cursor belongs to a different program handle. Use the handle "
                 "returned with that cursor; cursors cannot be transferred.")
            ]) from None
        if _GRADING_ASKED.search(self.question or ""):
            # The program's own grading rule outranks the College default, so it
            # is read with the first page wherever the program lists it.
            shown = {i.position for i in items}
            items = [*items, *[i for i in read.items if i.position not in shown
                               and _GRADING_LINE.search(i.line.text)][:MAX_GRADING_ITEMS]]
        chunks = {c.chunk_id: c for supported in [*read.fields.values(), *(i.line for i in items)]
                  for c, _start, _end in supported.support}
        ids = self.acquire(list(chunks.values()), refs=(value.handle,), action="read_program",
                           progress_key=("read_program", value.handle, value.cursor))
        records = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        def evidence(supported):
            return list(dict.fromkeys(records[str(c.chunk_id)] for c, _s, _e in supported.support))
        for item in items:
            if _GRADING_LINE.search(item.line.text):
                ids = evidence(item.line)
                if ids:
                    rule = (read.pin.title, item.line.text, ids[0])
                    if rule not in self.grading_rules:
                        self.grading_rules.append(rule)
        for field in read.fields.values():
            if _GRADING_LINE.search(field.text):
                ids = evidence(field)
                if ids:
                    rule = (read.pin.title, field.text, ids[0])
                    if rule not in self.grading_rules:
                        self.grading_rules.append(rule)
        positions = self.program_positions.setdefault(value.handle, set())
        self.program_sizes[value.handle] = len(read.items)
        self.program_cursors[value.handle] = cursor
        positions.update(i.position for i in items)
        self.program_reads[value.handle] = replace(read, items=tuple(
            i for i in read.items if i.position in positions))
        unsupported_fields = [name for name, field in read.fields.items() if not field.cited]
        limitations = (["Unread requirement items remain."] if cursor else [])
        if unsupported_fields:
            limitations.append("Program fields without evidence are discovery only: "
                               + ", ".join(sorted(unsupported_fields)) + ".")
        renamed = {old: new for old, new in SUBJECT_RENAMES.items()
                   if any(re.search(rf"\b{old}\b", i.line.text) for i in items)}
        others = other_degrees(read.pin, self.scope.programs.values())
        degrees = [{"title": other.title, "handle": self.handle("program", other.program_id)}
                   for other in others]
        if not _DEGREE_NAMED.search(self.question or ""):
            self.must_name_degrees |= {other.degree for other in others if other.degree}
            self.other_degree_titles.update(
                {other.degree: _display_title(other.title) for other in others if other.degree})
        related = [] if value.cursor else [
            {"title": _display_title(other.title), "handle": self.handle("program", other.program_id),
             "shared_courses": codes[:8]}
            for other, codes in related_programs(self.conn, read.pin, self.scope.programs.values())]
        self.conn.commit()
        return ResearchResult(data={"title": read.pin.title, "handle": value.handle,
            "binding_status": read.pin.binding_status,
            **({"renamed_subjects": renamed} if renamed else {}),
            **({"other_degrees": degrees} if degrees else {}),
            **({"related_programs": related} if related else {}),
            **_source_metadata(self.scope.sources[read.pin.source_id]),
            "fields": {k: {"text": v.text, "evidence_ids": evidence(v),
                           "discovery_only": not v.cited} for k, v in read.fields.items()},
            "sections": list(dict.fromkeys(i.section for i in read.items)),
            "items": [{"position": i.position, "text": i.line.text, "choose": i.choose,
                       "mentioned_codes": list(i.mentioned_course_codes),
                       "evidence_ids": evidence(i.line), "discovery_only": not i.line.cited} for i in items],
            "evidence_ids": ids}, next_cursor=cursor,
            limitations=limitations)

    def courses(self, value, _scope):
        handle_codes = []
        for handle in value.handles:
            found = self.handles.get(handle)
            if found is not None and found[0] != "course":
                if found[0] == "memory":
                    instruction = ("This is a memory handle. Use advisor_recall with handles only "
                                   "(omit query and cursor) to reopen it, or pass exact course codes "
                                   "in course_codes without handles.")
                else:
                    tool = "advisor_read_program" if found[0] == "program" else "advisor_read_document"
                    instruction = f"This is a {found[0]} handle; use {tool} with it."
                return ResearchResult(status="conflict", limitations=[instruction])
            handle_codes.append(self.resolve(handle, "course"))
        codes = list(dict.fromkeys([*value.course_codes, *handle_codes]))
        if not codes:
            return ResearchResult(status="conflict", limitations=["Name at least one course."])
        # The order asked is the priority. Each read holds one batch, so a long
        # list never crowds earlier reads out of the prompt; the rest come back
        # unread, and the model decides whether it needs them.
        codes, queued = codes[:MAX_COURSE_CODES], codes[MAX_COURSE_CODES:]
        reads = read_courses(self.conn, self.scope, codes)
        self.conn.commit()
        required_by = {row["code"]: row["required_by"][:24] for row in self.conn.execute(
            queries.get("research_courses_requiring"), {
                "collection_id": self.scope.collection_id, "codes": [r.code for r in reads]})}
        # A program names one campus's code; the course a student read may be the other's.
        equivalents = self._equivalents()
        sharing = {code: r.code for r in reads
                   for code in (r.code, *equivalents.get(r.code, ()))}
        named_by: dict[str, list] = {}
        for row in self.conn.execute(queries.get("research_programs_naming_courses"), {
                "collection_id": self.scope.collection_id, "codes": list(sharing)}):
            titles = named_by.setdefault(sharing[row["code"]], [])
            titles.extend(title for title in row["programs"] if title not in titles)
        named_by = {code: titles[:MAX_NAMING_PROGRAMS] for code, titles in named_by.items()}
        program_lines: dict[str, list] = {}
        if self.question and _PROGRAM_QUESTION_RE.search(self.question):
            for row in self.conn.execute(queries.get("research_program_lines_naming_courses"), {
                    "collection_id": self.scope.collection_id, "codes": list(sharing)}):
                if row["source_id"] in self.scope.sources:
                    program_lines.setdefault(sharing[row["code"]], []).append(row)
        self.conn.commit()
        program_lines = {code: rows[:MAX_PROGRAM_LINES] for code, rows in program_lines.items()}
        if program_lines and self.question and _WHICH_PROGRAMS_RE.search(self.question):
            self.answer_in_hand = (
                "program_lines is every program line naming this course. List every program "
                "from it, quote how its line uses the course, say so when a line offers it as "
                "one option, and cite each line's evidence_ids.")
        # "What can I take after X?" is answered by the graph. Open the courses it
        # names here, so the answer rests on them instead of on what a search finds.
        follow_ons = []
        if self.question and is_reverse_query(self.question):
            wanted = sorted({code for r in reads if r.code not in self.follow_on_codes
                             for code in required_by.get(r.code, ())} - set(codes))
            for start in range(0, min(len(wanted), MAX_AUTO_READ_COURSES), MAX_COURSE_CODES):
                follow_ons.extend(read_courses(self.conn, self.scope,
                                               wanted[start:start + MAX_COURSE_CODES]))
                self.conn.commit()
        self.follow_on_codes.update(r.code for r in follow_ons)
        if follow_ons:
            self.answer_in_hand = (
                "required_by is every course naming this one, and follow_on_courses holds their "
                "records. List every one, say which other prerequisites each still needs, and "
                "cite each record.")
        everything = [*reads, *follow_ons]
        # A which-programs answer needs each course's record, not its term listings.
        course_chunks = [*(_opened_chunks(reads) if self.answer_in_hand
                           else (c for r in reads for c in r.chunks)),
                         *_opened_chunks(follow_ons)]
        refs = {c.chunk_id: (r.code, r.canonical_code) for r in everything for c in r.chunks}
        # The program lines arrive with their passages, so an answer can cite a
        # line without opening every program that names the course.
        rows = [row for lines in program_lines.values() for row in lines]
        line_chunks = list(self._exact_chunks({cid for row in rows for cid in row["chunk_ids"]},
                                              {row["source_id"] for row in rows}).values())
        progress = ("read_courses", tuple(sorted(codes)))
        try:
            ids = self.acquire(_within_read_limit([*course_chunks, *line_chunks]), refs=refs,
                               action="read_courses", progress_key=progress)
        except EvidenceLimit:
            ids = self.acquire(_within_read_limit(course_chunks), refs=refs,
                               action="read_courses", progress_key=progress)
        records = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        terms, checked, variants = self._offerings([r.code for r in everything])
        self.must_name |= {r.code for r in follow_ons if r.code in terms}

        def record(r):
            data = {"code": r.code, "title": r.title, "requisites_raw": r.requisites_raw,
                    "parse_status": r.parse_status, "canonical_code": r.canonical_code,
                    "offered_terms": terms.get(r.code, []),
                    "required_by": required_by.get(r.code, []),
                    "named_by_programs": named_by.get(r.code, [])}
            if r.code in program_lines:
                data["program_lines"] = [{
                    "program": row["program"], "line": row["line"][:MAX_PROGRAM_LINE_CHARS],
                    "choose": row["choose"],
                    "evidence_ids": [records[str(cid)] for cid in row["chunk_ids"]
                                     if str(cid) in records],
                } for row in program_lines[r.code]]
                if self.answer_in_hand:
                    self.line_facts[r.code] = data["program_lines"]
            running = variants.get(course_stem(r.code), [])
            # A master row the Atlas import keeps current is offered, even when
            # no listing matches its code; it is never called retired.
            if r.code not in terms and len(checked) >= MIN_OFFERING_TERMS and (
                    running or r.lifecycle != "current"):
                data["offering_note"] = offering_note(r.code, checked, running)
            if r.requirement_hold:
                data["requirement_hold"] = r.requirement_hold
            if designation := course_designation(r.title):
                data["special_course"] = caveat_sentence(r.code, designation)
            self.course_facts.pop(r.code, None)  # The newest reads stay in a full prompt.
            self.course_facts[r.code] = {key: data[key] for key in COURSE_FACT_FIELDS if data.get(key)}
            self.course_facts[r.code]["offered_terms"] = sorted(
                data["offered_terms"], key=term_order)[-COURSE_FACT_TERMS:]
            self.course_facts[r.code]["evidence_ids"] = sorted(self.entity_evidence.get(r.code, ()))
            return data

        data = {"courses": [record(r) for r in reads],
                "follow_on_courses": [record(r) for r in follow_ons], "terms_checked": checked,
                "evidence_ids": ids, "missing_codes": sorted(set(codes) - {r.code for r in reads})}
        limitations = []
        if queued:
            data["queued_codes"] = queued
            limitations.append(f"Read the first {MAX_COURSE_CODES}. queued_codes are still "
                               "unread: read them only if you still need them.")
        return ResearchResult(data=data, status="ok" if reads else "not_found",
                              limitations=limitations)

    def _offerings(self, codes):
        """Each course's Atlas terms, every term checked, and running variants by stem.

        A listing keeps the code the Atlas printed that term, so a course under a
        renamed subject is asked for under both: Fall 2025 lists QTM 190, which
        is DATASCI 190.
        """
        former = {old: code for code in codes if (old := _former_code(code))}
        found: dict[str, dict[str, None]] = {}
        for row in self.conn.execute(queries.get("research_course_offering_terms"), {
                "collection_id": self.scope.collection_id, "codes": [*codes, *former]}):
            found.setdefault(former.get(row["code"], row["code"]), {})[row["term"]] = None
        terms = {code: list(listed) for code, listed in found.items()}
        checked = sorted((row["term"] for row in self.conn.execute(
            queries.get("research_offering_terms_checked"),
            {"collection_id": self.scope.collection_id})), key=term_order)
        variants: dict[str, list[str]] = {}
        unlisted = [code for code in codes if code not in terms]
        stems = {course_stem(code) for code in unlisted}
        stems |= {course_stem(old) for code in unlisted if (old := _former_code(code))}
        for row in self.conn.execute(queries.get("research_course_offering_variants"), {
                "collection_id": self.scope.collection_id, "stems": sorted(stems)}):
            code = _current_code(row["code"])
            listed = variants.setdefault(course_stem(code), [])
            if code not in listed:
                listed.append(code)
        self.conn.commit()
        return terms, checked, variants

    def _retired_courses(self, decision) -> frozenset[str]:
        """Courses an answer names that no checked Atlas term shows, under any code.

        Taken from the answer, not from what the run read, so skipping the read
        cannot hide one.
        """
        candidates = {candidate.id: candidate for candidate in (
            self.state.candidates if self.state else ())}
        named = {code for block in decision.blocks for code in canonical_codes_in(block.text)}
        named |= {normalize_code(code) for code in decision.recommended_course_codes}
        named |= {code for cid in decision.candidate_ids if cid in candidates
                  for code in candidates[cid].course_codes}
        if named:
            named &= self._known_course_codes() | self._retired_course_codes()
        if not named:
            return frozenset()
        terms, checked, variants = self._offerings(sorted(named))
        return frozenset(code for code in named
                         if self._not_offered(code, terms, checked, variants))

    def _special_courses(self, decision, retired) -> dict:
        """Current courses the answer names whose Atlas title marks a special kind."""
        if decision.outcome == "declined":
            return {}
        named = list(dict.fromkeys(
            code for block in decision.blocks if block.kind != "question"
            for code in canonical_codes_in(block.text) if code not in retired))
        if not named:
            return {}
        rows = self.conn.execute(queries.get("list_course_titles"), {
            "collection_id": self.scope.collection_id, "codes": named}).fetchall()
        self.conn.commit()
        titles = {row["code"]: row["title"] for row in rows}
        return {code: designation for code in named
                if (designation := course_designation(titles.get(code)))}

    def _not_offered(self, code, terms, checked, variants) -> bool:
        """No checked term shows the course or a variant, and its master row is not current.

        The Atlas import keeps a master row current only when a term showed it.
        A code with no master row (an Oxford alternative a requisite names) is
        judged by the listings alone.
        """
        self._known_course_codes()
        return (len(checked) >= MIN_OFFERING_TERMS and code not in terms
                and course_stem(code) not in variants and code not in self._master_codes)

    def _retired_course_codes(self) -> frozenset[str]:
        """Master rows the Atlas import retired: real courses, no longer offered."""
        if self._retired_codes is None:
            self._retired_codes = frozenset(row["code"] for row in self.conn.execute(
                queries.get("list_collection_retired_course_codes"),
                {"collection_id": self.scope.collection_id}))
            self.conn.commit()
        return self._retired_codes

    def document(self, value, _scope):
        kind, identity = self.handles.get(value.handle, (None, None))
        if kind not in {"document", "section"}:
            raise NotInScope(value.handle)
        source, start = (identity, 0) if kind == "document" else identity
        key = "document:" + value.handle
        offset = self.offset(value.cursor, key) if value.cursor else start
        page = read_document(self.conn, self.scope, source, from_chunk=offset)
        self.conn.commit()
        if value.handle in self.pending_policy_reads:
            self.pending_policy_reads = ()
        ids = self.acquire(page.chunks, complete=not page.incomplete, action="read_document",
                           progress_key=("read_document", value.handle, value.cursor, offset))
        cursor = None
        if page.next_chunk is not None:
            cursor = "c_" + uuid5(self.run.run_id, f"{key}:{page.next_chunk}").hex
            self.cursors[cursor] = (key, page.next_chunk)
        limits = list(page.limitations)
        if offset:
            limits.append(f"This read starts at chunk {offset}; preceding chunks are not part of this read.")
        return ResearchResult(status="incomplete" if page.incomplete else "ok", data={
            **_source_metadata(page.source), "title": page.source.title or page.source.filename,
            "read_from_chunk": offset, "earlier_chunks_unread_by_this_read": bool(offset),
            "beginning_handle": self.handle("section", (source, 0)),
            "evidence_ids": ids,
            "sections": [{"handle": self.handle("section", (source, s.first_chunk)),
                          "title": s.label, "chunk_count": s.chunk_count} for s in page.sections[:80]]},
            next_cursor=cursor, limitations=limits)

    def compare(self, value, _scope):
        handles = list(dict.fromkeys(value.handles))
        if len(handles) != len(value.handles) or not 2 <= len(handles) <= 4:
            return ResearchResult(
                status="conflict",
                limitations=["Compare two to four distinct programs."],
            )
        if any(h not in self.program_reads for h in handles):
            return ResearchResult(status="conflict", limitations=["Read each program first."])
        result = compare_mentions([self.program_reads[h] for h in handles])
        data = asdict(result)
        # Bound by dropping whole codes, never by shortening a code's refs into
        # a stronger claim than the omitted lines supported.
        data["shared"] = {
            code: list(refs) for code, refs in list(data["shared"].items())[:12]
        }
        data["unique"] = {
            str(pid): {code: list(refs) for code, refs in list(codes.items())[:12]}
            for pid, codes in data["unique"].items()
        }
        data["unresolved_positions"] = {str(pid): positions for pid, positions
                                        in data["unresolved_positions"].items()}
        incomplete = any(len(self.program_positions[h]) < len(read_program(
            self.conn, self.scope, self.resolve(h, "program")).items) for h in handles)
        self.conn.commit()
        incomplete = incomplete or len(result.shared) > 12 or any(
            len(codes) > 12 for codes in result.unique.values())
        # Remove whole comparison entries, never shorten a restriction into a
        # stronger claim. The read evidence remains available for a narrower comparison.
        while len(json.dumps(data, default=str).encode()) > 24_000:
            if data["shared"]:
                data["shared"].pop(next(reversed(data["shared"])))
            else:
                remaining = next((v for v in data["unique"].values() if v), None)
                if remaining is None:
                    break
                remaining.pop(next(reversed(remaining)))
            incomplete = True
        return ResearchResult(status="incomplete" if incomplete else "ok", data={
            "comparison": json.loads(json.dumps(data, default=str)),
            "shared_mention_count": len(result.shared)},
            limitations=["Compares read requirement items only; shared mentions establish no credit savings."]
            + (["Additional comparison entries were omitted to fit the page."] if incomplete else []))

    def _unstated_completed(self, codes) -> list[str]:
        """Completed courses the student never named, in this question or earlier turns.

        An eligibility answer may count only what the student reported. A course
        that a stated course itself required is still unstated: the student may
        hold the stated one through transfer credit or a waiver.
        """
        if not codes:
            return []
        said = set(course_codes_in_query(f"{self.question or ''}\n{self.history_context or ''}"))
        equivalents = self._equivalents()
        said |= {other for code in said for other in equivalents.get(code, ())}
        return [code for code in codes
                if (normal := normalize_code(code)) is not None and normal not in said]

    def preparation(self, value, _scope):
        unstated = self._unstated_completed(value.completed_codes)
        if unstated:
            raise InvalidResearchRecord([(
                "completed_codes may hold only courses the student said they completed; they "
                f"did not name {', '.join(unstated)}. Check with what they said and tell them "
                "what else the course needs, rather than assuming it is done")])
        pending = list(value.selected_codes)
        visited, all_chunks, refs = set(), {}, {}
        context = {"courses": []}
        while pending and len(visited) < 30:
            count = min(4, 30 - len(visited))
            codes, pending = pending[:count], pending[count:]
            visited.update(codes)
            reads = read_courses(self.conn, self.scope, codes)
            for read in reads:
                all_chunks.update({c.chunk_id: c for c in read.chunks})
                refs.update({c.chunk_id: (read.code, read.canonical_code) for c in read.chunks})
            cited = [CitedChunk(c.chunk_id, c.source_id, c.chunk_index,
                               self.scope.sources[c.source_id].filename, c.locator_label,
                               c.text, (), 0, 0, i + 1) for i, c in enumerate(all_chunks.values())]
            context = load_advising_context(self.conn, collection_id=self.scope.collection_id,
                                           chunks=cited)
            self.conn.commit()
            def deps(node):
                if isinstance(node, CourseRef):
                    return [node.code]
                if isinstance(node, (AllOf, AnyOf)):
                    return [c for child in node.items for c in deps(child)]
                return []
            for course in context["courses"]:
                for code in [*deps(course["prerequisites"]), *deps(course["corequisites"])]:
                    if code not in visited and code not in pending and code not in value.completed_codes:
                        pending.append(code)
        ids = self.acquire(list(all_chunks.values()), refs=refs, action="check_preparation",
                           progress_key=("check_preparation", tuple(value.selected_codes),
                                         tuple(value.completed_codes)))
        courses = {c["code"]: CourseRequirement(c["code"], c["title"],
                   c["parse_status"] if c["requirements_evidence_complete"] else "unparsed",
                   c["prerequisites"], c["corequisites"], c["requisites_raw"])
                   for c in context["courses"]}
        # Discovery follows all prerequisite references so the answer can cite
        # their alternatives. Discovery does not mean the student selected each
        # alternative; only their explicit selections belong in the plan.
        plan = plan_sequence(courses, value.selected_codes, value.completed_codes,
                             self._equivalents())
        requirement_blockers = {
            course["code"]: course["blocker_reason"] for course in context["courses"]
        }
        blockers = []
        for blocker in plan.blockers:
            reason = blocker.reason
            if reason == "requirements_unparsed" and blocker.code in requirement_blockers:
                reason = requirement_blockers[blocker.code] or reason
            blockers.append({"code": blocker.code, "reason": reason,
                             "alternatives": list(blocker.alternatives),
                             "alternative_groups": [list(group) for group in blocker.alternative_groups],
                             "alternative_groups_truncated": blocker.alternative_groups_truncated})
        check_id = "p_" + json_digest(value.model_dump())[:24]
        result = {"check_id": check_id, "selected_codes": value.selected_codes,
                  "completed_codes": value.completed_codes, "stages": list(plan.stages),
                  "blockers": blockers, "complete": plan.complete,
                  "conclusion": "dependency_order" if plan.complete else "blocked",
                  "evidence_ids": ids, "unexplored_codes": pending,
                  "enrollment_eligibility_verified": False, "scope": "prerequisite_order_only"}
        self.checks[check_id] = result
        self.store.record_action(self.run.run_id, action_kind="preparation_check", details=result)
        return ResearchResult(status="ok" if result["complete"] else "incomplete", data=result)

    def audit(self, value, _scope):
        self.resolve(value.handle, "program")
        read = self.program_reads.get(value.handle)
        if read is None or self.program_cursors[value.handle]:
            return ResearchResult(status="conflict", limitations=[
                "Read the whole program first, following every cursor."])
        equivalents = self._equivalents()
        release = self.conn.execute(queries.get("get_current_rule_release"),
                                    {"program_id": read.pin.program_id}).fetchone()
        self.conn.commit()
        records = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        evidence = {item.position: list(dict.fromkeys(
            records[str(c.chunk_id)] for c, _s, _e in item.line.support)) for item in read.items}
        cited = list(dict.fromkeys(i for ids in evidence.values() for i in ids))
        self.active = list(dict.fromkeys([*cited, *self.active]))
        base = {"program": read.pin.title, "handle": value.handle,
                "completed_codes": value.completed_codes, "evidence_ids": cited}
        if release is None:
            self.audit_matched_lines_only = True
            matches, unmatched = match_reported_courses(
                read.items, value.completed_codes, equivalents)
            return ResearchResult(status="incomplete", data={
                **base, "reviewed_rules": False, "unmatched_codes": list(unmatched),
                "lines": [{"position": m.item.position, "text": m.item.line.text,
                           "choose": m.item.choose, "state": m.state,
                           "reported_codes": list(m.reported),
                           "evidence_ids": evidence[m.item.position]} for m in matches]},
                limitations=[("No staff-reviewed rules exist for this program. Lines show where "
                              "reported courses are named, not that a requirement is met.")])
        try:
            result = audit_reported_courses(
                release["rules_tree"], value.completed_codes, equivalents=equivalents,
                rules_digest=release["rules_digest"],
                max_search_states=self.settings.audit_max_search_states)
        except (RuleValidationError, ValueError) as exc:
            return ResearchResult(status="conflict", limitations=[f"Unsupported audit: {exc}"])
        return ResearchResult(data={
            **base, "reviewed_rules": True, "overall_status": result.overall_status,
            "blockers": result.blockers,
            "rules": [{"title": row.title, "status": row.status,
                       "required_count": row.required_count,
                       "satisfied_count": row.satisfied_count,
                       "unresolved_reason": row.unresolved_reason,
                       "evidence_ids": evidence.get(row.raw_position, [])}
                      for row in result.rule_evaluations if row.status != "not_selected"]},
            limitations=[("Uses the student's report, not a transcript: grades, credit hours and "
                          "transfer rules are unverified.")])

    def courses_unlocked(self, value, _scope):
        """What the student can take now, and what a course leads to, from the graph."""
        unstated = self._unstated_completed(value.completed_codes)
        if unstated:
            raise InvalidResearchRecord([(
                "completed_codes may hold only courses the student said they completed; they "
                f"did not name {', '.join(unstated)}")])
        if value.subject is None and value.needs_code is None:
            raise InvalidResearchRecord(["give a subject (with levels) or needs_code"])
        equivalents = self._equivalents()
        retired = self._retired_course_codes()
        target = normalize_code(value.needs_code) if value.needs_code else None
        if target is not None:
            codes = [row["code"] for row in self.conn.execute(
                queries.get("research_courses_with_requisite"),
                {"collection_id": self.scope.collection_id,
                 "codes": sorted({target, *equivalents.get(target, ())}), "limit": 60})]
            self.conn.commit()
            if value.subject:
                subject = value.subject.upper()
                codes = [c for c in codes if c.split(" ", 1)[0] == subject]
        else:
            codes = subject_level_codes(self.conn, collection_id=self.scope.collection_id,
                                        subject=value.subject.upper(),
                                        min_level=value.min_level, max_level=value.max_level)
        codes = [c for c in codes if c not in retired and not is_oxford(c)][:48]
        completed = list(dict.fromkeys(normalize_code(c) or c for c in value.completed_codes))
        book = _CourseBook()
        self._gather_courses(book, codes)
        reached = reachable_courses(codes, courses=book.courses, completed=completed,
                                    campus_equivalents=equivalents, target=target)
        order = {"open": 0, "one_away": 1, "condition": 2, "further": 3, "unreadable": 4}
        reached = sorted(reached, key=lambda r: (order[r.status], r.code))
        shown = reached[:24]
        records = book.records
        chunks = {records[r.code].chunk_id: records[r.code] for r in shown if r.code in records}
        refs = {records[r.code].chunk_id: (r.code,) for r in shown if r.code in records}
        ids = self.acquire(list(chunks.values()), refs=refs, action="courses_unlocked",
                           progress_key=("courses_unlocked", value.subject, value.min_level,
                                         value.max_level, target, tuple(completed)))
        by_chunk = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        rows = []
        for r in shown:
            row = {"code": r.code, "title": book.courses[r.code].title, "status": r.status}
            if r.uses:
                row["uses_completed"] = list(r.uses)
            if r.missing:
                row["still_needs"] = list(r.missing)
            if r.corequisites:
                row["take_with"] = list(r.corequisites)
            if r.conditions:
                row["conditions"] = list(r.conditions)
            if r.target:
                row["needs_" + target.replace(" ", "_")] = r.target
            if r.code in records and str(records[r.code].chunk_id) in by_chunk:
                row["evidence_id"] = by_chunk[str(records[r.code].chunk_id)]
            rows.append(row)
        result = {
            "completed_codes": completed, **({"needs_code": target} if target else {}),
            **({"subject": value.subject.upper(), "levels": [value.min_level, value.max_level]}
               if value.subject else {}),
            "courses": rows, "evidence_ids": ids,
            "counts": {status: sum(r.status == status for r in reached) for status in order},
            **({"not_shown": len(reached) - len(shown)} if len(reached) > len(shown) else {}),
            "scope": ("From the parsed prerequisite graph and what the student said they took. "
                      "open = every prerequisite met (seats, permissions and grades are not "
                      "checked); still_needs = the courses the closest route lacks. Topics, "
                      "research and honors courses may need a sponsor; say so when naming one."),
        }
        self.store.record_action(self.run.run_id, action_kind="courses_unlocked", details=result)
        self.unlock_results.append(result)
        return ResearchResult(data=result)

    def plan_terms(self, value, _scope):
        unstated = self._unstated_completed(value.completed_codes)
        if unstated:
            raise InvalidResearchRecord([(
                "completed_codes may hold only courses the student said they completed; they "
                f"did not name {', '.join(unstated)}")])
        result = self._term_plan(value.handles, value.completed_codes, value.extra_codes,
                                 value.terms, value.max_credits, value.max_courses, value.track,
                                 value.away_terms)
        return ResearchResult(data=result)

    def _term_plan(self, handles, completed_codes, extra_codes, terms, max_credits=None,
                   max_courses=None, track=None, away_terms=None) -> dict:
        """Lay the programs' courses into fall and spring terms, from the parsed graph only.

        The program lines pick the courses (one per choice, one track), the prerequisite
        graph adds what they need first, `plan_sequence` orders them and `fit_terms`
        packs them under the load. A slot that names a subject and level takes the real
        courses of that kind the graph reaches soonest; other slots are counted.
        """
        equivalents = self._equivalents()
        retired = self._retired_course_codes()
        known = self._known_course_codes()
        def current(code):
            return code in known and code not in retired
        completed = list(dict.fromkeys(normalize_code(c) or c for c in completed_codes))
        # "I took CHEM 150" almost always means its lab too; the reply states the assumption.
        assumed_labs = [f"{code}L" for code in completed
                        if f"{code}L" in known and f"{code}L" not in completed]
        completed.extend(assumed_labs)
        done = set(completed) | {o for code in completed for o in equivalents.get(code, ())}
        extra = list(dict.fromkeys(normalize_code(c) or c for c in extra_codes))
        unknown = [code for code in extra if not current(code)]
        if unknown:
            raise InvalidResearchRecord([(
                "extra_codes must be current courses: " + ", ".join(unknown))])
        picked: list[str] = []
        slots = []
        per_program: dict[str, list[str]] = {}
        programs, tracks = [], []
        line_chunks: dict = {}
        for handle in dict.fromkeys(handles):
            read = read_program(self.conn, self.scope, self.resolve(handle, "program"))
            self.conn.commit()
            lines = [PlanLine(i.position, i.section, i.line.text, i.choose,
                              tuple(i.mentioned_course_codes)) for i in read.items]
            picks = program_picks(lines, current, [*completed, *extra], track=track,
                                  track_text=self.question or "")
            picked.extend(code for code in picks.codes if code not in picked)
            slots.extend((read.pin.title, slot) for slot in picks.slots)
            per_program[read.pin.title] = [*picks.codes, *(
                f"{slot.subject} slot" for slot in picks.slots if slot.subject
                for _ in range(slot.count))]
            programs.append(read.pin.title)
            if picks.track:
                tracks.append({"program": read.pin.title, "track": picks.track,
                               "other_tracks": list(picks.other_tracks)})
            used = {*picks.lines.values(), *(slot.position for slot in picks.slots)}
            for item in read.items:
                if item.position in used:
                    for chunk, _start, _end in item.line.support:
                        line_chunks[chunk.chunk_id] = (chunk, handle)
        # A second major is the student's field: "six to nine courses in a substantive
        # field" in one program is met by the other's courses, not left as empty slots.
        field_slots = []
        unnamed = []
        for title, slot in slots:
            others = [code for other, codes in per_program.items() if other != title
                      for code in codes]
            if slot.subject is None and others and _FIELD_SLOT.search(slot.text):
                field_slots.append({"line": slot.text, "count": slot.count,
                                    "met_by": [t for t in per_program if t != title]})
                continue
            unnamed.append(slot)
        slots = unnamed

        def wanted(code):
            return code not in done and not (equivalents.get(code, frozenset()) & done)
        selected = [code for code in dict.fromkeys([*picked, *extra]) if wanted(code)]
        book = _CourseBook()
        courses, records, credits = book.courses, book.records, book.credits
        assumed_grades = book.assumed_grades
        unverified: list[str] = []

        def gather(codes):
            self._gather_courses(book, codes)

        def first_route(blocker):
            """The prerequisite a blocked course still needs: the first route the graph lists."""
            groups = [list(group) for group in blocker.alternative_groups] or [
                [code] for code in blocker.alternatives]
            routes = []
            for group in groups:
                codes = [normalize_code(code) or code for code in group]
                if codes and all(current(code) for code in codes):
                    routes.append(codes)
            # An Atlanta student takes the Atlanta course; Oxford codes come last.
            routes.sort(key=lambda codes: any(is_oxford(code) for code in codes))
            return routes[0] if routes else []

        def settle():
            """Plan the selection, adding the prerequisites the graph says it still needs.

            A course whose requirements cannot be read still has to be taken: it is
            planned with no known prerequisites and reported as order_unverified.
            """
            plan = plan_sequence(courses, selected, completed, equivalents)
            for _round in range(8):
                needed, unreadable = [], []
                for blocker in plan.blockers:
                    if blocker.reason in {"missing_prerequisite", "alternative_required"}:
                        needed.extend(code for code in first_route(blocker)
                                      if code not in selected and wanted(code))
                    elif (blocker.reason in {"requirements_unparsed", "requirements_invalid",
                                             "unresolved_condition"}
                          and blocker.code in courses and blocker.code not in unverified):
                        unreadable.append(blocker.code)
                needed = list(dict.fromkeys(needed))[:12]
                if len(selected) + len(needed) > 45:
                    needed = []
                for code in unreadable:
                    course = courses[code]
                    courses[code] = CourseRequirement(code, course.title, "none",
                                                      lifecycle=course.lifecycle)
                    unverified.append(code)
                if not needed and not unreadable:
                    break
                selected.extend(needed)
                gather(needed)
                plan = plan_sequence(courses, selected, completed, equivalents)
            return plan

        gather(selected)
        plan = settle()
        # The model's own picks fill the slots they fit first.
        spare = [code for code in extra if code not in picked]
        placeholders, slot_fills = [], []
        for slot in slots:
            fit_extra = [code for code in spare if slot.subject is None
                         or slot_candidates(slot, [code], set())]
            used = fit_extra[:slot.count]
            spare = [code for code in spare if code not in used]
            open_count = slot.count - len(used)
            if open_count and slot.subject is not None:
                candidates = slot_candidates(slot, known - retired,
                                             {*selected, *done, *extra})[:24]
                gather(candidates)
                # Topics, directed study and research courses change or need a sponsor,
                # so a plan does not count on them.
                candidates = [code for code in candidates if code in courses
                              and course_designation(courses[code].title) is None]
                def soonest(code):
                    trial = plan_sequence(courses, [*selected, code], completed, equivalents)
                    stage = next((index for index, stage in enumerate(trial.stages)
                                  if code in stage), 99)
                    return (any(b.code == code for b in trial.blockers), stage)
                chosen = sorted(candidates, key=lambda code: (*soonest(code), code))[:open_count]
                selected.extend(chosen)
                slot_fills.append({"line": slot.text, "courses": chosen})
                open_count -= len(chosen)
                plan = settle()
            placeholders.extend(slot_label(slot, index) for index in range(1, open_count + 1))
        today = datetime.now(ZoneInfo("America/New_York")).date()
        cap_credits = float(max_credits or requested_credit_cap(self.question or ""))
        cap_courses = int(max_courses or requested_course_cap(self.question or ""))
        away = sorted({int(t) for t in (away_terms if away_terms is not None
                                        else away_terms_from_text(self.question or "", today))
                       if 1 <= int(t) <= MAX_PLAN_TERMS})
        fit_options = {
            "asked_terms": terms, "placeholders": placeholders, "credits": credits,
            "seasons": self._plan_seasons(sorted(courses)), "completed": completed,
            "max_credits": cap_credits, "max_courses": cap_courses,
            # Planning in the fall plans from spring; planning in the spring, from fall,
            # unless the student said when they start.
            "first_season": first_planned_season(self.question or "", today)}
        fit = fit_terms(plan, away=away, **fit_options)
        # What the term away costs: the same plan with every term on campus.
        stay = fit_terms(plan, **fit_options) if away else None
        staged = [code for stage in plan.stages for code in stage]
        chunks = {records[code].chunk_id: records[code] for code in staged if code in records}
        refs = {records[code].chunk_id: (code,) for code in staged if code in records}
        for chunk_id, (chunk, handle) in line_chunks.items():
            chunks.setdefault(chunk_id, chunk)
            refs.setdefault(chunk_id, (handle,))
        ids = self.acquire(list(chunks.values()), refs=refs, action="plan_terms",
                           progress_key=("plan_terms", tuple(handles), tuple(completed),
                                         tuple(extra), terms, track, tuple(away)))
        by_chunk = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        course_evidence = {code: by_chunk[str(records[code].chunk_id)]
                           for code in staged if code in records}
        line_evidence = list(dict.fromkeys(by_chunk[str(chunk_id)] for chunk_id in line_chunks))
        chain = list(fit.chain)
        examples = {code for fill in slot_fills for code in fill["courses"]}
        first = fit.packing.terms[0] if fit.packing.terms else ()

        def needs(node):
            if isinstance(node, CourseRef):
                return [normalize_code(node.code) or node.code]
            if isinstance(node, (AllOf, AnyOf)):
                return [code for child in node.items for code in needs(child)]
            return []
        # What each first-term course builds on that the student already has, so the
        # reply can say "CS 171 needs CS 170, which you have" where it names the course.
        first_needs = {code: sorted({c for c in needs(courses[code].prerequisites) if c in done})
                       for code in first if code in courses}
        away_report = {}
        if stay is not None:
            def term_of(packing):
                return {code: index + 1 for index, codes in enumerate(packing.terms)
                        for code in codes}
            before, after = term_of(stay.packing), term_of(fit.packing)
            offered = fit_options["seasons"]
            away_seasons = {fit_options["first_season"] if (t - 1) % 2 == 0 else
                            ("Spring" if fit_options["first_season"] == "Fall" else "Fall")
                            for t in away}
            delayed = []
            for code in staged:
                if code in before and code in after and after[code] > before[code]:
                    only = sorted(offered.get(code, ()))
                    delayed.append({
                        "code": code, "term_without_away": before[code],
                        "term_with_away": after[code],
                        **({"offered_only": [s.title() for s in only]}
                           if only and {s.title() for s in only} <= away_seasons else {})})
            away_report = {
                "away_terms": away,
                **({"away_terms_from_question": True} if away_terms is None else {}),
                "without_away": {"fits": stay.fits, "minimum_terms": stay.minimum_terms},
                "delayed_by_away": delayed,
            }
        result = {
            "check_id": "t_" + json_digest({"handles": list(handles), "completed": completed,
                                            "extra": extra, "terms": terms,
                                            "track": track,
                                            **({"away": away} if away else {})})[:24],
            "programs": programs, **({"tracks": tracks} if tracks else {}),
            "asked_terms": terms, "fits": fit.fits,
            "conclusion": "fits" if fit.fits else "does_not_fit",
            "minimum_terms": fit.minimum_terms,
            "load": {"max_credits": cap_credits, "max_courses": cap_courses},
            **away_report,
            "terms": [{"term": index + 1, "season": fit.seasons[index],
                       **({"away": True} if index + 1 in away else {}),
                       "courses": [code for code in codes if code not in examples],
                       **({"example_electives": [code for code in codes if code in examples]}
                          if any(code in examples for code in codes) else {}),
                       "credits": fit.packing.credits[index]}
                      for index, codes in enumerate(fit.packing.terms)],
            "unscheduled": list(fit.packing.unscheduled),
            "first_term_needs": {code: codes for code, codes in first_needs.items() if codes},
            "asked": ("compare" if compares_timelines(self.question or "") and len(
                          self.program_handles_named()) > 1
                      else "how_many" if requested_terms(self.question or "") is None
                      and on_time_terms(self.question or "", today) is None else "fit"),
            "longest_prerequisite_chain": chain,
            "chain_evidence_ids": [course_evidence[c] for c in chain if c in course_evidence],
            "completed_codes": [code for code in completed if code not in assumed_labs],
            "assumed_labs_done": assumed_labs, "extra_codes": extra,
            "slot_examples": slot_fills,
            **({"field_slots_met_by_other_program": field_slots} if field_slots else {}),
            "unnamed_slots": [{"line": slot.text, "count": slot.count} for slot in slots
                              if slot.subject is None],
            "order_unverified": sorted(unverified),
            "blocked": [{"code": b.code, "reason": b.reason} for b in plan.blockers],
            "assumed_grade_requirements_met": sorted(set(assumed_grades)),
            "course_evidence_ids": course_evidence, "program_line_evidence_ids": line_evidence,
            "evidence_ids": ids,
            "scope": ("These programs' courses (one track, one course per choice), the "
                      "prerequisites they need, in fall and spring terms at this load. "
                      "slot_examples are the soonest-reachable courses that fit a line, to "
                      "test timing, not recommendations; unnamed_slots take room but carry no "
                      "prerequisites. order_unverified courses have requirements that could "
                      "not be read. Not general education, the College's total hours to "
                      "graduate, AP or transfer credit, summer terms or seats. A term away "
                      "holds no Emory courses; credit earned there is not counted toward any "
                      "named course here."),
        }
        self.term_plans[result["check_id"]] = result
        self.store.record_action(self.run.run_id, action_kind="term_plan", details=result)
        return result

    def _gather_courses(self, book, codes) -> None:
        """Read courses' records and parsed requirements into `book`, four at a time.

        The status logic mirrors the artifact pipeline's. A grade condition is
        stripped, and the course listed in assumed_grades: a plan assumes the
        student earns the grade, and the reply says so.
        """
        courses, records, credits = book.courses, book.records, book.credits
        assumed_grades = book.assumed_grades
        codes = [code for code in dict.fromkeys(codes) if code not in courses]
        for start in range(0, len(codes), 4):
            reads = read_courses(self.conn, self.scope, codes[start:start + 4])
            self.conn.commit()
            lifecycle = {read.code: read.lifecycle for read in reads}
            chunks = []
            for read in reads:
                header = f"{read.code}: {read.title}"
                record = next((c for c in read.chunks
                               if c.text.partition("\n")[0] == header), None)
                if record is not None:
                    records[read.code] = record
                    credits[read.code] = stated_credits(record.text) or 3.0
                chunks.extend(read.chunks)
            cited = [CitedChunk(c.chunk_id, c.source_id, c.chunk_index,
                                self.scope.sources[c.source_id].filename, c.locator_label,
                                c.text, (), 0, 0, i + 1) for i, c in enumerate(chunks)]
            context = load_advising_context(self.conn, collection_id=self.scope.collection_id,
                                            chunks=cited)
            self.conn.commit()
            for course in context["courses"]:
                stored = course.get("stored_parse_status")
                if (course.get("blocker_reason") == "description_requirement_unparsed"
                        and stored in {"none", "parsed"}):
                    status = stored
                elif course["requirements_evidence_complete"]:
                    status = course["parse_status"]
                else:
                    status = "unparsed"
                raw = course["requisites_raw"]
                if raw and GRADE_CONDITION.search(raw):
                    # The plan assumes the student earns the grade; the reply says so.
                    raw = GRADE_CONDITION.sub(" ", raw)
                    assumed_grades.append(course["code"])
                courses[course["code"]] = CourseRequirement(
                    course["code"], course["title"], status, course["prerequisites"],
                    course["corequisites"], raw, lifecycle.get(course["code"], "current"))

    def check_plan(self, value, _scope):
        unstated = self._unstated_completed(value.completed_codes)
        if unstated:
            raise InvalidResearchRecord([(
                "completed_codes may hold only courses the student said they completed; they "
                f"did not name {', '.join(unstated)}")])
        result = self._check_plan([list(term.courses) for term in value.terms],
                                  [term.season for term in value.terms], value.completed_codes,
                                  value.handles, value.max_credits, value.max_courses,
                                  value.track)
        return ResearchResult(data=result)

    def _check_plan(self, terms, seasons, completed_codes, handles=(), max_credits=None,
                    max_courses=None, track=None, *, origin=None) -> dict:
        """Test a written-out schedule against the parsed graph: the model's workspace.

        Where `_term_plan` builds a schedule, this checks one the student wrote or
        the model drafted, course by course: what each builds on and where, and
        what breaks (a prerequisite too late or missing, a season it is not
        offered, a term over the load, a course taken twice). The model can change
        the schedule and check again; the reply presents only a schedule that
        passed.
        """
        equivalents = self._equivalents()
        known = self._known_course_codes()
        retired = self._retired_course_codes()
        terms = [list(dict.fromkeys(normalize_code(c) or c for c in term)) for term in terms]
        completed = list(dict.fromkeys(normalize_code(c) or c for c in completed_codes))
        planned = list(dict.fromkeys(code for term in terms for code in term))
        assumed_labs = [f"{code}L" for code in completed if f"{code}L" in known
                        and f"{code}L" not in completed and f"{code}L" not in planned]
        completed.extend(assumed_labs)
        book = _CourseBook()
        self._gather_courses(book, [code for code in planned if code in known])
        for code in planned:
            if code in retired and code in book.courses:
                book.courses[code] = replace(book.courses[code], lifecycle="retired")
        month = datetime.now(ZoneInfo("America/New_York")).month
        filled: list[str] = []
        for season in seasons:
            if season is None:
                previous = filled[-1] if filled else None
                season = ((requested_first_season(self.question or "")
                           or ("Spring" if month >= 8 else "Fall")) if previous is None
                          else "Spring" if previous == "Fall" else "Fall")
            filled.append(season)
        cap_credits = float(max_credits or requested_credit_cap(self.question or ""))
        cap_courses = int(max_courses or requested_course_cap(self.question or ""))
        check = check_terms(terms, filled, courses=book.courses, completed=completed,
                            campus_equivalents=equivalents, credits=book.credits,
                            offered=self._plan_seasons(planned), max_credits=cap_credits,
                            max_courses=cap_courses)

        def current(code):
            return code in known and code not in retired
        programs = []
        line_chunks: dict = {}
        for handle in dict.fromkeys(handles):
            read = read_program(self.conn, self.scope, self.resolve(handle, "program"))
            self.conn.commit()
            lines = [PlanLine(i.position, i.section, i.line.text, i.choose,
                              tuple(i.mentioned_course_codes)) for i in read.items]
            coverage = requirement_coverage(lines, current, planned, completed,
                                            equivalents=equivalents, track=track,
                                            track_text=self.question or "")
            used = set(coverage.pop("positions"))
            programs.append({"program": read.pin.title, **coverage})
            for item in read.items:
                if item.position in used:
                    for chunk, _start, _end in item.line.support:
                        line_chunks[chunk.chunk_id] = (chunk, handle)
        records = book.records
        chunks = {records[c].chunk_id: records[c] for c in planned if c in records}
        refs = {records[c].chunk_id: (c,) for c in planned if c in records}
        for chunk_id, (chunk, handle) in line_chunks.items():
            chunks.setdefault(chunk_id, chunk)
            refs.setdefault(chunk_id, (handle,))
        digest = json_digest({"terms": terms, "seasons": filled, "completed": completed,
                              "handles": list(handles), "track": track,
                              "load": [cap_credits, cap_courses]})[:24]
        # A reply's own schedule is checked at finish, where no new evidence is issued.
        ids = [] if origin == "reply" else self.acquire(
            list(chunks.values()), refs=refs, action="check_plan",
            progress_key=("check_plan", digest))
        by_chunk = {e.chunk_id: e.evidence_id for e in self.store.evidence(self.run.run_id)}
        course_evidence = {c: by_chunk[str(records[c].chunk_id)] for c in planned
                           if c in records and str(records[c].chunk_id) in by_chunk}
        line_evidence = list(dict.fromkeys(by_chunk[str(chunk_id)] for chunk_id in line_chunks
                                           if str(chunk_id) in by_chunk))

        def where(term):
            return "completed" if term == 0 else f"term {term}"
        rows = []
        for index, term in enumerate(check.terms, 1):
            row = {"term": index, "season": term.season, "credits": term.credits, "courses": [
                {"code": c.code, "ok": not c.problems,
                 **({"builds_on": [f"{code} ({where(t)})" for code, t in c.builds_on]}
                    if c.builds_on else {}),
                 **({"problems": list(c.problems)} if c.problems else {}),
                 **({"cautions": list(c.cautions)} if c.cautions else {})}
                for c in term.courses]}
            if term.problems:
                row["problems"] = list(term.problems)
            if term.cautions:
                row["cautions"] = list(term.cautions)
            rows.append(row)
        chain = longest_chain(check.prerequisites, set(planned))
        verdict = ("has_problems" if check.problem_count else
                   "works_with_cautions" if check.caution_count else "works")
        # What the first term's courses need and the schedule never takes is what the
        # student may have done before it starts. "If you took CS 171 and MATH 111,
        # only CS 350 is a problem" is the useful answer, so the check is run once
        # more with those counted as taken. A later term's gap (CS 350 needs
        # CS 255) stays a problem: it belongs inside the schedule.
        before = list(dict.fromkeys(
            code for course in (check.terms[0].courses if check.terms else ())
            for problem in course.problems
            for code in problem.get("not_in_schedule", ()) if _COURSE_CODE_TEXT.fullmatch(code)))
        if_taken = None
        if before:
            again = check_terms(terms, filled, courses=book.courses,
                                completed=[*completed, *before], campus_equivalents=equivalents,
                                credits=book.credits, offered=self._plan_seasons(planned),
                                max_credits=cap_credits, max_courses=cap_courses)
            again_rows = [{"term": i, "courses": [
                {"code": c.code, "problems": list(c.problems)} for c in t.courses],
                "problems": list(t.problems)} for i, t in enumerate(again.terms, 1)]
            if_taken = {"courses": before,
                        "schedule_verdict": "has_problems" if again.problem_count else "works",
                        "problems": plan_problem_labels(again_rows)}
        student = plan_from_text(self.question or "")
        origin = origin or ("student" if student and [codes for _s, codes in student] == terms
                            else "model")
        result = {
            "check_id": "p_" + digest, "origin": origin,
            "schedule_verdict": verdict,
            "problem_count": check.problem_count, "caution_count": check.caution_count,
            **({"if_already_taken": if_taken} if if_taken else {}),
            **({"program_verdict": ("covered" if all(p["verdict"] == "covered"
                                                     for p in programs) else "incomplete"),
                "programs": programs} if programs else {}),
            "load": {"max_credits": cap_credits, "max_courses": cap_courses},
            "terms": rows,
            "longest_prerequisite_chain": chain,
            "chain_evidence_ids": [course_evidence[c] for c in chain if c in course_evidence],
            "completed_codes": [code for code in completed if code not in assumed_labs],
            "assumed_labs_done": assumed_labs,
            "assumed_grade_requirements_met": sorted(set(book.assumed_grades) & set(planned)),
            "course_evidence_ids": course_evidence, "program_line_evidence_ids": line_evidence,
            "evidence_ids": ids,
            "scope": ("Order against the parsed prerequisites, seasons from the terms checked, "
                      "and the load. builds_on is what each course needs and where the "
                      "schedule has it. Cautions are what could not be confirmed (unreadable "
                      "requirements, conditions, a summer course not seen in a captured "
                      "summer). programs reads the lines the way the term planner does; "
                      "unchecked lines name no course. Not "
                      "general education, total hours, AP or transfer credit, or seats."),
        }
        self.plan_checks[result["check_id"]] = result
        self.store.record_action(self.run.run_id, action_kind="plan_check", details=result)
        return result

    def program_handles_named(self) -> list[str]:
        """The programs the student's question names (none when it names none)."""
        return self._named_program_titles(self.question or "")

    def _named_program_titles(self, question: str) -> list[str]:
        """Programs a question names, with or without a degree word."""
        pins = {pin.title: pin for pin in self.scope.programs.values()}
        named = programs_named_in(question, list(pins))
        if not named:
            # "applied math and statistics", "my math major": no degree named. Where a
            # subject has a BS and a BA, the BS is planned; the reply names the other.
            by_subject: dict[str, str] = {}
            for title in programs_named_by_subject(question, list(pins)):
                subject = re.sub(r"\s*\((?:bs|ba|bba)\)\s*$", "", title,
                                 flags=re.IGNORECASE).casefold()
                if subject not in by_subject or "(bs)" in title.casefold():
                    by_subject[subject] = title
            named = list(by_subject.values())
        # "the biology BS and chem minor": "chem" names a minor, not Chemistry (BS).
        minors = re.findall(r"\b([a-z]{3,})\s+minor\b", question.lower())
        return [title for title in named if "minor" in title.lower() or not any(
            part.startswith(word) for word in minors
            for part in re.findall(r"[a-z]+", title.lower()))]

    def student_plan_call(self, question: str) -> tuple[str, dict] | None:
        """The check to run before round one on a schedule the student wrote out.

        "Fall: MATH 111, DATASCI 210; spring: MATH 210, DATASCI 220, does that work?"
        is answered from the check of those exact terms, so the reply starts from
        what each course builds on and what breaks, not from a reading of prose.
        """
        terms = plan_from_text(question)
        if not terms:
            return None
        known = self._known_course_codes()
        if not all(code in known for _season, codes in terms for code in codes):
            return None
        pins = {pin.title: pin for pin in self.scope.programs.values()}
        completed = completed_from_text(question, known, self._equivalents())
        planned = {code for _season, codes in terms for code in codes}
        return ("advisor_check_plan", {
            "terms": [{"season": season, "courses": codes} for season, codes in terms][
                :MAX_PLAN_TERMS],
            "completed_codes": [code for code in completed if code not in planned][:60],
            "handles": [self.handle("program", pins[title].program_id)
                        for title in self._named_program_titles(question)[:3]]})

    def term_plan_calls(self, question: str) -> list[tuple[str, dict]]:
        """The term plans to run before round one: one for the programs together, or,
        when the question weighs them against each other, one per program."""
        call = self.term_plan_call(question)
        if call is None:
            return []
        handles = call[1]["handles"]
        if len(handles) > 1 and compares_timelines(question):
            return [(call[0], {**call[1], "handles": [handle]}) for handle in handles]
        return [call]

    def term_plan_call(self, question: str) -> tuple[str, dict] | None:
        """The term plan to run before round one, or None.

        A question asking whether a program it names fits in some number of terms
        ("can I graduate in fewer than four semesters with the Data Science BS?")
        gets the plan computed before the model writes a word, so the answer starts
        from the laid-out terms rather than from arithmetic in prose.
        """
        if not (asks_term_fit(question) or asks_term_away(question)):
            return None
        pins = {pin.title: pin for pin in self.scope.programs.values()}
        named = self._named_program_titles(question)
        if not named:
            return None
        completed = completed_from_text(question, self._known_course_codes(), self._equivalents())
        return ("advisor_plan_terms", {
            "handles": [self.handle("program", pins[title].program_id) for title in named[:3]],
            "completed_codes": list(completed)[:60], "terms": self._asked_terms(question)})

    def _answer_plans(self) -> tuple[dict, ...]:
        """The term plans, the one that answers the question last.

        A model may explore ("and with five terms?"), but "can I graduate on time with
        a semester off" is answered by the plan for the terms the student has, with
        that term away: rerunning with more terms until it fits does not change it.
        """
        plans = list(getattr(self, "term_plans", {}).values())
        question = self.question or ""
        today = datetime.now(ZoneInfo("America/New_York")).date()
        stated = requested_terms(question) or on_time_terms(question, today)
        if stated is None:
            return tuple(plans)
        away = away_terms_from_text(question, today)

        def answers(plan):
            return (plan.get("asked_terms") == stated
                    and (not away or plan.get("away_terms", []) == away))
        return tuple(sorted(plans, key=answers))

    def _asked_terms(self, question: str) -> int:
        """The terms a timeline question tests: the count it names, else the terms left
        to graduate on time from the standing it gives, else four years."""
        today = datetime.now(ZoneInfo("America/New_York")).date()
        return requested_terms(question) or on_time_terms(question, today) or 8

    def ensure_term_plan(self, question: str) -> None:
        """Run the term plan once for a timeline question whose program was read but
        not planned: a reply that has the program but no laid-out terms can only guess."""
        if (getattr(self, "term_plans", None) or getattr(self, "term_plan_tried", False)
                or not self.program_reads
                or not (asks_term_fit(question or "") or asks_term_away(question or ""))):
            return
        self.term_plan_tried = True
        majors = [h for h, read in self.program_reads.items()
                  if "minor" not in read.pin.title.casefold()]
        handles = (majors or list(self.program_reads))[:1]
        completed = completed_from_text(question, self._known_course_codes(), self._equivalents())
        previous, self.execution_id = self.execution_id, None
        try:
            self._term_plan(handles, list(completed)[:60], [], self._asked_terms(question))
        except (NotInScope, InvalidResearchRecord, EvidenceLimit, ValueError):
            logger.info("term plan could not run for this turn", exc_info=True)
        finally:
            self.execution_id = previous

    def _plan_seasons(self, codes) -> dict[str, frozenset[str]]:
        seasons: dict[str, frozenset[str]] = {}
        if not codes:
            return seasons
        for row in self.conn.execute(queries.get("research_course_offering_terms"),
                                     {"collection_id": self.scope.collection_id,
                                      "codes": list(codes)}).fetchall():
            season = str(row["term"] or "").split(" ", 1)[0].casefold()
            if season:
                seasons[row["code"]] = seasons.get(row["code"], frozenset()) | {season}
        self.conn.commit()
        return seasons

    def suggest(self, value, _scope):
        groups = recommend(self.conn, collection_id=self.scope.collection_id,
                           query_vec=self.embedder.embed_query(value.goal),
                           simgraph=self.config.simgraph)[:MAX_SUGGESTED_GROUPS]
        self.conn.commit()
        terms, checked, variants = self._offerings(
            [code for group in groups for _id, code, _title in group.courses])

        def current(code):
            return not self._not_offered(code, terms, checked, variants)

        suggestions = [{"topic": " > ".join(group.path), "courses": [
            {"code": code, "title": title} for _id, code, title in group.courses
            if current(code)][:MAX_SUGGESTED_COURSES]} for group in groups]
        suggestions = [group for group in suggestions if group["courses"]]
        return ResearchResult(
            status="ok" if suggestions else "not_found",
            data={"suggestions": suggestions, "discovery_only": True},
            limitations=[("Suggestions come from topic similarity. They are not requirements "
                          "and do not show that a course counts toward any program.")])

    def group(self, value, _scope):
        if value.subject:
            codes = subject_level_codes(self.conn, collection_id=self.scope.collection_id,
                                        subject=value.subject, min_level=value.min_level,
                                        max_level=value.max_level)
        else:
            codes = list(dict.fromkeys(
                code for raw in value.course_codes if (code := normalize_code(raw)) is not None))
        # As with suggestions, a course no checked Atlas term shows is not an
        # option to organize; it is reported apart so it is never advised.
        terms, checked, variants = self._offerings(codes)
        retired = [code for code in codes if self._not_offered(code, terms, checked, variants)]
        grouped = group_courses(self.conn, collection_id=self.scope.collection_id,
                                codes=[code for code in codes if code not in retired])
        self.conn.commit()
        limitations = [("Topics are similarity groups from course descriptions, not "
                        "requirements; read a course before describing it.")]
        if retired:
            limitations.append("not_offered courses appear in no checked Course Atlas term; "
                               "do not recommend them.")
        return ResearchResult(
            status="ok" if grouped["groups"] else "not_found",
            data={**grouped, "not_offered": retired, "discovery_only": True},
            limitations=limitations)

    def update(self, value, _scope):
        state = value.state
        if len(state.candidates) > self.config.research.max_candidates:
            raise InvalidResearchRecord(["configured candidate limit exceeded"])
        if len(state.model_dump_json().encode()) > self.config.research.max_state_bytes:
            raise InvalidResearchRecord(["configured state limit exceeded"])
        if len({c.id for c in state.candidates}) != len(state.candidates):
            raise InvalidResearchRecord(["candidate IDs must be unique"])
        records = {e.evidence_id: e for e in self.store.evidence(self.run.run_id)}
        if any(criterion.basis == "career_evidence" and not any(
                records[eid].source_kind == "career_reference" for eid in criterion.evidence_ids
                if eid in records) for criterion in state.criteria):
            raise InvalidResearchRecord(["career_evidence criteria need a read career reference; otherwise label an assumption"])
        try:
            for candidate in state.candidates:
                for h in candidate.program_handles:
                    self.resolve(h, "program")
        except NotInScope:
            self.validation_hint = (
                "program_handles must use program handles issued in this run, never document or section "
                "handles. For a factual document lookup, use candidates=[] and keep active_evidence_ids.")
            raise InvalidResearchRecord([self.validation_hint]) from None
        self.state = self.store.update_state(
            self.run.run_id, state,
            expected_revision=(value.expected_revision if value.expected_revision is not None
                               else (self.state.revision if self.state is not None else 0)))
        self.validation_hint = ""
        self.active = list(self.state.active_evidence_ids)
        # A course the model is weighing will be recommended or dropped; opening
        # it now saves the rejected finish that would otherwise ask for the read.
        self._open_courses(code for candidate in state.candidates
                           for code in candidate.course_codes)
        return ResearchResult(data={"state_revision": self.state.revision})

    def _verify_written_schedules(self, decision) -> None:
        """Check every term-by-term schedule a reply lays out before it is accepted.

        The model may draft a schedule in prose instead of calling advisor_check_plan.
        The server checks it here, the same way: one that passes stands, one that
        breaks is refused with each course's problem so the model can fix it. The
        student's own schedule, quoted back, and a term plan's layout are not
        re-checked: their verdicts are already in the reply's context.
        """
        known = self._known_course_codes()
        student = [codes for _season, codes in plan_from_text(self.question or "")]
        laid_out = [[[*term.get("courses", ()), *term.get("example_electives", ())]
                     for term in plan.get("terms", ())]
                    for plan in getattr(self, "term_plans", {}).values()]

        def from_plan(codes):
            return any(len(codes) <= len(plan) and all(set(mine) <= set(theirs)
                       for mine, theirs in zip(codes, plan, strict=False)) for plan in laid_out)
        for block in decision.blocks:
            terms = plan_from_text(block.text, written=True)
            # A paragraph may quote the student's schedule before its own: the quoted
            # terms are theirs, already checked, and not part of the reply's schedule.
            for start in range(len(terms) - len(student) + 1) if student else ():
                if [codes for _s, codes in terms[start:start + len(student)]] == student:
                    terms = terms[:start] + terms[start + len(student):]
                    break
            codes = [list(term_codes) for _season, term_codes in terms]
            if (len(codes) < 2 or codes == student or from_plan(codes)
                    or not all(code in known for term in codes for code in term)):
                continue
            completed = completed_from_text(self.question or "", known, self._equivalents())
            try:
                result = self._check_plan(codes, [season for season, _codes in terms],
                                          [c for c in completed if not any(c in t for t in codes)],
                                          origin="reply")
            except (NotInScope, InvalidResearchRecord, EvidenceLimit, ValueError):
                logger.info("a reply's schedule could not be checked", exc_info=True)
                continue
            if result["schedule_verdict"] != "has_problems":
                continue
            labels = plan_problem_labels(result["terms"])
            raise DecisionRejected(
                "the term-by-term schedule you wrote was checked against the prerequisites and "
                "breaks: " + "; ".join(labels[:8]) + ". Move each course after what it needs "
                "(add the missing ones), or leave the schedule out")

    def finish(self, value, _scope):
        if value.decision.outcome == "declined":
            self.decision = declined_decision(value.decision)
            return ResearchResult(data={"accepted": True})
        finishable_checks = {check_id: check for check_id, check in self.checks.items()
                             if check_id not in self.unavailable_preparation_check_ids}
        records = {e.evidence_id: e for e in self.store.evidence(self.run.run_id)}
        value = value.model_copy(update={"decision": self._disclose(attach_course_records(
            normalize_decision(value.decision, self.supplied), records, self.supplied))})
        self.rejected_decision = value.decision
        try:
            if self.audit_matched_lines_only:
                self._refuse_met_claims(value.decision)
            written = " ".join(block.text for block in value.decision.blocks)
            for conflict in source_conflicts(self.question):
                if not all(term in written for term in conflict["must_mention"]):
                    raise DecisionRejected(conflict["note"])
            named = {code for block in value.decision.blocks
                     for code in canonical_codes_in(block.text)}
            if self.must_name - named:
                raise DecisionRejected(
                    "the prerequisite graph lists these too; name each one and what else it "
                    f"needs: {', '.join(sorted(self.must_name - named))}")
            unknown = self.unknown_question_codes()
            unnamed = {code for code, near in unknown.items() if not near} - named
            # A code the student reports finishing is on their record, maybe from a
            # retired course the master no longer carries: the reply says the plan cannot
            # count it, not that the student made it up, and still answers the rest.
            if unnamed and names_other_school(self.question or ""):
                # Another school's course: Emory's Atlas cannot list it, which says
                # nothing about whether it exists.
                raise DecisionRejected(
                    "the student named a course from another school; say it is that school's "
                    "course, that Emory's Course Atlas does not list other schools' courses, do "
                    "not say it does not exist or describe it, and answer the rest: "
                    f"{', '.join(sorted(unnamed))}")
            reported = unnamed & set(completed_codes_written(self.question or ""))
            if unnamed - reported:
                raise DecisionRejected(
                    "the student asked about a course that does not exist; say so plainly, "
                    f"naming it: {', '.join(sorted(unnamed - reported))}")
            if reported:
                raise DecisionRejected(
                    "the student reports finishing a course the Course Atlas does not list; name "
                    "it once, say it is not in the Course Atlas so this answer cannot count it and "
                    "their advisor can check it, do not say it does not exist, and answer the "
                    f"rest: {', '.join(sorted(reported))}")
            # A code with a same-course match on another campus, suffix or subject
            # name is a correction to offer, not a question to refuse.
            unpointed = sorted(code for code, near in unknown.items()
                               if near and (code not in named or not set(near) & named))
            if unpointed:
                raise DecisionRejected(
                    "the student named a code the Course Atlas does not have; name it, say it "
                    "is not in the Course Atlas, and point to the course it most likely means, "
                    "then answer about that course: "
                    + "; ".join(f"{code} -> {', '.join(unknown[code])}" for code in unpointed))
            self._verify_written_schedules(value.decision)
            validate_final(value.decision, self.state, self.store.evidence(self.run.run_id),
                           self.supplied, finishable_checks, self.entity_evidence,
                           self.artifact_references, self._known_course_codes(),
                           self._retired_courses(value.decision), self.instructions,
                           frozenset(self.unknown_question_codes()),
                           self.artifact_requested, tuple(self.grading_rules),
                           self._answer_plans()
                           if asks_term_fit(self.question or "")
                           or asks_term_away(self.question or "") else (),
                           tuple(check for check in getattr(self, "plan_checks", {}).values()
                                 if check["origin"] == "student"), self.question,
                           frozenset(float(result["load"]["max_credits"]) for result in (
                               *getattr(self, "term_plans", {}).values(),
                               *getattr(self, "plan_checks", {}).values())))
            policy = self.route_policy
            route_problems = perspective_problems(
                value.decision, allowed=policy.perspective_blocks, must_search=policy.must_search,
                searched=self.searched_kinds(), must_cite=policy.must_cite_kinds,
                found=self.found_kinds())
            if route_problems:
                raise DecisionRejected("; ".join(route_problems))
        except DecisionRejected as exc:
            self.rejected_decision = value.decision
            # A judgment that names a course is a recommendation of it, so its
            # unread courses are opened too; otherwise the model, told to read
            # them, drops the advice instead.
            advised = [code for block in value.decision.blocks if block.kind == "judgment"
                       for code in canonical_codes_in(block.text)]
            opened = self._open_courses([*value.decision.recommended_course_codes, *advised])
            if not opened:
                raise
            raise DecisionRejected(
                f"{exc}; the course records for {', '.join(opened)} are now in "
                "exact_evidence_untrusted: read them and cite them, and do not "
                "say they could not be read") from None
        self.decision = value.decision
        return ResearchResult(data={"accepted": True})

    def searched_kinds(self) -> set[str]:
        """The source kinds this run searched (`any` counts as the route's default scope)."""
        scoped = self.route_policy.search_kind
        kinds = {a["arguments"].get("kind") for a in self.actions if a["tool"] == "advisor_search"}
        return {scoped if kind in (None, "any") else kind for kind in kinds} - {None, "any"}

    def found_kinds(self) -> dict[str, set[str]]:
        """Evidence IDs the run acquired, by the search kind that would find them."""
        policy = {"institutional_policy", "institutional_catalog", "institutional_department",
                  "institutional_publication"}
        found: dict[str, set[str]] = {}
        for record in self.store.evidence(self.run.run_id):
            if record.source_kind == "career_reference":
                found.setdefault("career_reference", set()).add(record.evidence_id)
            elif record.source_kind in policy:
                found.setdefault("policy", set()).add(record.evidence_id)
            elif record.source_kind in WEB_KINDS:
                found.setdefault("web", set()).add(record.evidence_id)
        return found

    def _disclose(self, decision):
        """Database disclosures, records-first order, follow-ups last, then the tier's text."""
        decision = with_follow_ups(order_blocks(self._disclose_records(
            plain_text(decision))))
        if self.support_first or self.support_last or self.strip_contacts:
            decision = with_support_text(decision, first=self.support_first, last=self.support_last)
        return decision

    def _disclose_records(self, decision):
        """Write the disclosures the database decides, rather than reject their wording.

        A course no checked Atlas term shows, and the same major under a degree
        the student did not name, are facts the server holds. Rejecting an answer
        until the model words them cost every model correction rounds (round 8).
        """
        retired = self._retired_courses(decision)
        decision = disclose_retired_courses(decision, retired)
        decision = disclose_special_courses(decision, self._special_courses(decision, retired))
        written = " ".join(block.text for block in decision.blocks)
        unsaid = sorted(degree for degree in self.must_name_degrees
                        if not re.search(rf"\b{re.escape(degree)}\b", written))
        first = next((index for index, block in enumerate(decision.blocks)
                      if block.kind != "question"), None)
        if not unsaid or first is None or decision.outcome == "declined":
            return decision
        named = [self.other_degree_titles.get(degree) for degree in unsaid]
        sentence = (f"Emory also offers {' and '.join(named)}." if all(named) else
                    f"Emory also offers this program as a {' and '.join(unsaid)}.")
        blocks = list(decision.blocks)
        blocks[first] = blocks[first].model_copy(
            update={"text": f"{blocks[first].text.rstrip()} {sentence}"})
        return decision.model_copy(update={"blocks": tuple(blocks)})

    @staticmethod
    def _refuse_met_claims(decision):
        for block in decision.blocks:
            for claim in _REQUIREMENT_MET_RE.finditer(block.text):
                if not _NEGATED_RE.search(block.text[:claim.start()]):
                    raise DecisionRejected(
                        "no reviewed rules exist for this program, so a reported course cannot "
                        f"be said to meet a requirement ({claim.group()!r}); say which lines name "
                        "the course and which remain")

    def salvage(self):
        """The valid blocks of the last rejected proposal, or None.

        A run that used up its corrections has usually read the right sources
        and failed on one clause. Each block is held to the same rules alone, so
        a salvaged reply claims nothing an accepted one could not. It says less,
        which is why it is published as partial.
        """
        proposal = self.rejected_decision
        if proposal is None:
            return None
        records = self.store.evidence(self.run.run_id)
        known = self.supplied | {record.evidence_id for record in records}
        proposal = attach_course_records(proposal, {r.evidence_id: r for r in records},
                                         self.supplied)
        retired = self._retired_courses(proposal)
        nearest = self.unknown_question_codes()
        unknown = frozenset(nearest)
        kept, used, used_words = [], 0, 0
        for block in proposal.blocks:
            if block.kind == "perspective" and not self.route_policy.perspective_blocks:
                continue
            single = proposal.model_copy(update={
                "outcome": "information", "completeness": "partial", "blocks": (block,),
                "candidate_ids": (), "recommended_course_codes": (), "preparation_check_ids": (),
                "preparation_claims": (), "artifact": None, "unresolved_questions": ()})
            size = len(block.text.encode("utf-8"))
            try:
                validate_final(single, self.state, records, known, {}, self.entity_evidence,
                               None, self._known_course_codes(), retired, self.instructions,
                               unknown, self.artifact_requested, tuple(self.grading_rules))
            except DecisionRejected:
                continue
            words = len(block.text.split())
            if used + size > MAX_DECISION_TEXT_BYTES or used_words + words > MAX_DECISION_WORDS:
                continue
            kept.append(block)
            used += size
            used_words += words
        # What the master already settles is not lost with the block that said it.
        named = {code for block in kept for code in canonical_codes_in(block.text)}
        absent = [DecisionBlock(kind="limitation", text=(
                      f"{code} is not in the Course Atlas; the course there is "
                      f"{' or '.join(nearest[code])}." if nearest[code]
                      else f"There is no {code} in the Course Atlas."))
                  for code in sorted(unknown - named)]
        # A kept block that already says the course does not exist is the answer. A
        # greeting, an out-of-scope note or a check-in needs no record at all: there a
        # dropped reply leaves the student with an error instead of the words that passed.
        route = self.route
        conversational = route is not None and (
            route.distress in {"check_in", "support"}
            or route.categories <= {"smalltalk", "out_of_scope"})
        computed = self._computed_blocks(known)
        if (not absent and not computed and not named & unknown
                and not any(block.kind == "fact" for block in kept)
                and not (conversational and kept)):
            return None
        kept = [*absent, *computed, *kept]
        self.supplied = known
        return proposal.model_copy(update={
            "outcome": "information", "completeness": "partial", "blocks": tuple(kept),
            "candidate_ids": (), "recommended_course_codes": (), "preparation_check_ids": (),
            "preparation_claims": (), "artifact": None})

    def _computed_blocks(self, known) -> list[DecisionBlock]:
        """The verdict the deterministic tools computed, written by the server.

        A reply that used up its corrections on citation slips used to lose the one
        thing the tools had settled ("No: the courses need at least five semesters").
        These blocks state only the computed result, cite the records it rests on,
        and keep the load as an assumption.
        """
        blocks: list[DecisionBlock] = []
        plans = list(self._answer_plans())
        if plans and (asks_term_fit(self.question or "") or asks_term_away(self.question or "")):
            shown = [p for p in plans if p.get("asked") == "compare"] or plans[-1:]
            for plan in shown:
                names = " and ".join(plan["programs"])
                away = [t for t in plan["terms"] if t.get("away")]
                # "With semester 3 (spring) away, the ... courses need at least 6 semesters."
                lead = ("With " + " and ".join(f"semester {t['term']} ({t['season'].lower()})"
                                               for t in away) + " away, the") if away else "The"
                needed, asked = plan.get("minimum_terms"), plan.get("asked_terms")
                if needed is None:
                    text = (f"{lead} {names} courses do not fit in twelve fall and spring "
                            "semesters at this load.")
                elif plan.get("asked") == "fit":
                    text = (f"Yes. {lead} {names} courses fit in {asked} semesters; the fewest "
                            f"they need is {needed}." if plan["fits"] else
                            f"No. {lead} {names} courses need at least {needed} semesters, "
                            f"not {asked}.")
                else:
                    text = f"{lead} {names} courses need at least {needed} semesters."
                chain = plan.get("longest_prerequisite_chain") or []
                if len(chain) > 1:
                    text += " The longest prerequisite chain is " + ", then ".join(chain) + "."
                ids = tuple(e for e in plan.get("chain_evidence_ids", ()) if e in known)
                if ids:
                    blocks.append(DecisionBlock(kind="fact", text=text, evidence_ids=ids))
            if blocks:
                load = plans[-1]["load"]
                blocks.append(DecisionBlock(kind="assumption", text=(
                    f"This assumes up to {load['max_credits']:g} credits and "
                    f"{load['max_courses']} courses a term, fall and spring only.")))
        student = [c for c in getattr(self, "plan_checks", {}).values()
                   if c["origin"] == "student"]
        if student:
            check = student[-1]
            evidence = check.get("course_evidence_ids", {})
            if check["schedule_verdict"] == "has_problems":
                labels = plain_problems(check["terms"])[:4]
                broken = [course["code"] for term in check["terms"]
                          for course in term["courses"] if course.get("problems")]
                text = "Not as written. " + ". ".join(labels) + "."
            else:
                broken = list(evidence)
                text = ("Yes. Every course in the schedule comes after its prerequisites, in "
                        "a season it is offered, inside the load.")
            ids = tuple(dict.fromkeys(evidence[c] for c in broken
                                      if c in evidence and evidence[c] in known))[:6]
            if ids:
                blocks.append(DecisionBlock(kind="fact", text=text, evidence_ids=ids))
        for found in getattr(self, "unlock_results", [])[-1:]:
            target = found.get("needs_code")
            rows = [row for row in found["courses"] if row.get("evidence_id") in known]
            if target:
                key = "needs_" + target.replace(" ", "_")
                required = [row["code"] for row in rows if row.get(key) == "required"]
                other = [row["code"] for row in rows if row.get(key) == "one_option"]
                parts = []
                if required:
                    parts.append(f"{target} is required for " + ", ".join(required[:10]))
                if other:
                    parts.append(", ".join(other[:8]) + f" can also be reached without {target}")
                text = ". ".join(parts)
                cited = [row for row in rows if row["code"] in {*required[:10], *other[:8]}]
            else:
                open_now = [row["code"] for row in rows if row["status"] == "open"]
                text = ("From the courses reported done, these are open now: "
                        + ", ".join(open_now[:12])) if open_now else ""
                cited = [row for row in rows if row["code"] in open_now[:12]]
            ids = tuple(dict.fromkeys(row["evidence_id"] for row in cited))[:12]
            if text and ids:
                blocks.append(DecisionBlock(kind="fact", text=text + ".", evidence_ids=ids))
        return blocks

    def _open_courses(self, codes) -> list[str]:
        """Read named courses the run has not opened, without spending a model round."""
        wanted = {normalize_code(code) for code in codes} - {None}
        unread = sorted(code for code in wanted if not self.entity_evidence.get(code))
        reads = []
        for start in range(0, min(len(unread), MAX_AUTO_READ_COURSES), MAX_COURSE_CODES):
            reads.extend(read_courses(self.conn, self.scope, unread[start:start + MAX_COURSE_CODES]))
            self.conn.commit()
        if not reads:
            return []
        # One acquisition: a tool execution owns exactly one evidence step.
        chunks = _within_read_limit(_opened_chunks(reads))
        try:
            self.acquire(chunks, refs={c.chunk_id: (r.code, r.canonical_code)
                                       for r in reads for c in r.chunks}, action="read_courses",
                         progress_key=("read_courses", tuple(r.code for r in reads)))
        except EvidenceLimit:
            return []
        return [r.code for r in reads]

    def unknown_question_codes(self) -> dict[str, list[str]]:
        """Codes the question names that are not current courses, with their nearest real codes."""
        named = course_codes_in_query(self.question or "")
        if not named:
            return {}
        known = self._known_course_codes()
        # A retired course is real; the retired-course gate says it is not offered.
        real = known | self._retired_course_codes()
        # A subject no course has is a word ("with 88", "top 10"), unless the
        # student wrote it as a code, in capitals.
        subjects = {code.split(" ")[0] for code in known}
        unknown = [code for code in named if code not in real and (
            code.split(" ")[0] in subjects
            or re.search(rf"(?<![A-Za-z]){re.escape(code.split(' ')[0])}(?![a-z])",
                         self.question or ""))]
        if not unknown:
            return {}
        # The Atlas's campus equivalence names the same course on the other
        # campus; a code paired with a current course is real, even when that
        # campus's own record is retired.
        equivalents = self._equivalents()
        return {code: sorted(k for k in known if _identity_stem(k) == _identity_stem(code))[:6]
                for code in unknown if not equivalents.get(code, frozenset()) & known}

    def renamed_question_codes(self) -> dict[str, str]:
        """Codes the student wrote under a subject's former name, with the current code."""
        written = (self.question or "").upper()
        # QTM_OX is Oxford's own subject, which kept the old name.
        candidates = {former: code for code in course_codes_in_query(written)
                      if (former := _former_code(code)) and code not in written
                      and re.search(rf"(?<![A-Z_]){former.split(' ')[0]}(?![A-Z_])", written)}
        if not candidates:
            return {}
        known = self._known_course_codes()
        return {former: code for former, code in candidates.items() if code in known}

    def _equivalents(self) -> dict[str, frozenset[str]]:
        """The Atlas campus equivalence, loaded once per run (it changes only on import)."""
        if getattr(self, "_campus_equivalents", None) is None:
            self._campus_equivalents = load_campus_equivalents(
                self.conn, collection_id=self.scope.collection_id)
        return self._campus_equivalents

    def _known_course_codes(self) -> frozenset[str]:
        """The collection's course identities, for the identity check.

        A course the answer names must exist. The master is the authority on
        that; the run's evidence says what the run established. A course that
        exists but was not read may still be named, in a clause that says so.

        The catalog names Oxford courses the master carries no row for - a
        requirement that reads "BIOL 142 or BIOL_OX 142" publishes both. The
        campus equivalence states which ones are real, so an answer that names
        one is not naming a course that does not exist.
        """
        if self._course_codes is None:
            rows = self.conn.execute(
                queries.get("list_collection_course_codes"),
                {"collection_id": self.scope.collection_id}).fetchall()
            known = {row["code"] for row in rows}
            self._master_codes = frozenset(known)
            known.update(
                code for code in self._equivalents()
                if is_oxford(code)
            )
            # Catalog-named Oxford codes in current requisite text are real
            # identities even when no master row or equivalence exists yet.
            for row in self.conn.execute(
                queries.get("list_collection_course_requisite_texts"),
                {"collection_id": self.scope.collection_id},
            ).fetchall():
                for code in canonical_codes_in(row["requisites_raw"] or ""):
                    if is_oxford(code):
                        known.add(code)
            self._course_codes = frozenset(known)
        return self._course_codes

    def registry(self):
        def safe(handler):
            def invoke(value, scope):
                try:
                    result = handler(value, scope)
                    self.actions.append({"tool": "advisor_" + handler.__name__,
                        "arguments": value.model_dump(mode="json", exclude={"state", "decision"}),
                        "status": result.status, "next_cursor": result.next_cursor,
                        "evidence_ids": result.data.get("evidence_ids", []),
                        "limitations": result.limitations})
                    return result
                except NotInScope:
                    return ResearchResult(status="not_found")
                except (InvalidResearchRecord, StateConflict, EvidenceLimit, DecisionRejected) as exc:
                    return ResearchResult(status="conflict", limitations=[str(exc)])
            return invoke
        entries = [
            ("search", "Discover leads; use kind=document for admissions, guidance, checklists or handbooks. Source metadata and snippets are not evidence until read.", SearchInput, self.search, ()),
            ("list_programs", "Browse exact majors and minors in scope.", BrowseInput, self.browse, ()),
            ("read_program", "Read up to eight raw requirements and acquire exact evidence; follow cursor.", ReadInput, self.program, ("handle",)),
            ("read_courses", "Read exact course records, descriptions and restrictions. List up to 24 codes, most wanted first: it reads eight and returns the rest as queued_codes, so stop once you have enough. Handles must be course handles; for old-memory handles, use advisor_recall with handles only, or pass exact course codes without handles.", CoursesInput, self.courses, ("handles",)),
            ("read_document", "Read source or section evidence; follow cursor for remaining chunks.", ReadInput, self.document, ("handle",)),
            ("compare_mentions", "Compare already read programs; overlap is mentions, never credit savings.", CompareInput, self.compare, ("handles",)),
            ("check_preparation", "Run deterministic dependency checks, never eligibility. completed_codes is required and must reflect the student's explicit report; use [] only when the student explicitly reports no completed courses, and ask if history is unknown. In blocker alternative_groups, each inner group requires all entries and the outer list offers alternative paths. If alternative_groups_truncated is true, more paths were omitted; do not treat the shown groups as exhaustive.", PreparationInput, self.preparation, ()),
            ("audit_program", "Check a student's reported courses against a fully read program. Ask if unknown. reviewed_rules false gives only the lines naming them, never that a requirement is met.", AuditInput, self.audit, ("handle",)),
            ("plan_terms", "Lay a program's courses into fall and spring terms from the prerequisite graph: whether they fit in `terms` terms, the fewest terms they need, and the longest prerequisite chain. For 'can I finish/graduate in N semesters', 'how long will it take', or fitting a program around a semester abroad or off (away_terms). Cite chain_evidence_ids and program_line_evidence_ids.", TermPlanInput, self.plan_terms, ("handles",)),
            ("check_plan", "Check a schedule written out term by term, the student's own or one you drafted: each course says what it builds on and where, or what breaks (a prerequisite too late or missing, a season it is not offered, a term over the load, a course repeated), and with program handles, which lines it covers and which are still missing. Change the schedule and check again until it works before presenting it. Cite course_evidence_ids for the courses you name.", PlanCheckInput, self.check_plan, ("handles",)),
            ("courses_unlocked", "From the courses a student finished, list a subject's courses they can take now (open), one course away, or further, with what each still needs; or, with needs_code, every course whose requisites name that course and whether it is required or one option. For 'what can I take next', 'what does X open up', 'what does failing X delay', 'which courses can I take without Y'. Cite each course's evidence_id.", UnlockInput, self.courses_unlocked, ()),
            ("suggest_courses", "Courses related to a goal, from the topic graph: suggestions, never requirements.", SuggestInput, self.suggest, ()),
            ("group_courses", "Sort courses into topic groups from the topic graph, to organize options by interest: pass course_codes, or a subject with min_level and max_level when a program names a level instead of courses. Call it before reading when more than four courses could fit.", GroupInput, self.group, ()),
            ("update_research", "Replace bounded comparison state, set active exact evidence and expected revision.", StateInput, self.update, ()),
            ("finish", "Propose typed final answer. Must be the sole tool call. Cite active evidence IDs, never raw markers. Optional artifact requests a follow-on document (printable plan, checklist or report), workbook (spreadsheet) or html (web page) when the student asks to make, keep or export one; revise requires the exact referenced revision.", FinishInput, self.finish, ()),
        ]
        if self.web is not None:
            entries.insert(1, (
                "web_search", ("Search the public web for what Emory's records cannot say: what a "
                "field or career is, national admissions or hiring figures, how students in a "
                "position handle it. Never for Emory courses, requirements, policies or deadlines. "
                "query is a few words of your own about the topic, never the student's message. "
                "Returns passages as evidence: source_kind=web for a published page, "
                "source_kind=word_of_mouth for people talking, which only a perspective block cites."),
                WebSearchInput, self.web_search, ()))
        if self.workspace is not None:
            entries[0:0] = [
            ("recall", "Search/page earlier passages with query or cursor and no handles; reopen up to four memory handles with handles only, omitting query and cursor, as current exact evidence. References alone are not evidence.", RecallInput, self.recall, ("handles",)),
                ("read_conversation", "Search or page earlier published turns as untrusted conversation context, including long turns. Never source evidence.", ConversationInput, self.conversation, ()),
            ]
        return ResearchRegistry([ToolSpec("advisor_" + name, description, model, ResearchResult,
            ToolCapability.SOURCE_READ if resources else ToolCapability.CORPUS_RESEARCH,
            safe(handler), resources, max_output_bytes=64_000)
            for name, description, model, handler, resources in entries], self)
