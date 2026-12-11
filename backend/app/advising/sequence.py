"""Conservative, deterministic planning from parsed atlas requisites."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from app.atlas.records import normalize_code
from app.atlas.requisites import (
    AllOf,
    AnyOf,
    Condition,
    CourseRef,
    Req,
    split_requisite_segments,
)

_MAX_COURSES = 100
_MAX_SELECTED = 50
_MAX_COMPLETED = 100
_MAX_REQ_NODES = 2_000
_MAX_REQ_DEPTH = 64
_MAX_CHOICE_GROUPS = 128
_GRADE_RE = re.compile(
    r"\b(?:grade\s+of\s+[A-D][+-]?|[A-D][+-]?\s+or\s+(?:better|higher))\b",
    re.IGNORECASE,
)
# A grade threshold blocks a course here; a term plan assumes the student meets it.
GRADE_CONDITION = _GRADE_RE
_COURSE_CODE = re.compile(r"[A-Z][A-Z_]{1,11} \d{3}[A-Z]{0,3}")


@dataclass(frozen=True)
class CourseRequirement:
    code: str
    title: str
    parse_status: str
    prerequisites: Req | None = None
    corequisites: Req | None = None
    requisites_raw: str | None = None
    lifecycle: str = "current"


@dataclass(frozen=True)
class SequenceBlocker:
    code: str
    reason: str
    alternatives: tuple[str, ...] = ()
    alternative_groups: tuple[tuple[str, ...], ...] = ()
    alternative_groups_truncated: bool = False


@dataclass(frozen=True)
class SequencePlan:
    stages: tuple[tuple[str, ...], ...]
    blockers: tuple[SequenceBlocker, ...]
    complete: bool
    # (course, prerequisite) pairs among selected courses. The stages give the
    # order; a term packer needs the exact edge to overlap adjacent stages.
    prerequisites: tuple[tuple[str, str], ...] = ()
    # Selected courses that must be taken in the same term (lecture + lab).
    corequisites: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class _Evaluation:
    ready: bool
    dependencies: frozenset[str] = frozenset()
    blockers: tuple[SequenceBlocker, ...] = ()


class _InvalidRequirement(ValueError):
    """A persisted requisite tree is malformed or unsafe to evaluate."""


def _walk(req: Req) -> tuple[Req, ...]:
    """Return a bounded preorder traversal, rejecting malformed/cyclic trees."""
    seen: set[int] = set()
    output: list[Req] = []
    stack = [(req, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > _MAX_REQ_DEPTH:
            raise _InvalidRequirement("requisite tree exceeds the supported depth")
        identity = id(current)
        if identity in seen:
            raise _InvalidRequirement("requisite tree is cyclic or contains repeated nodes")
        seen.add(identity)
        output.append(current)
        if len(output) > _MAX_REQ_NODES:
            raise _InvalidRequirement("requisite tree exceeds the supported size")
        if isinstance(current, (AllOf, AnyOf)):
            if not isinstance(current.items, tuple) or not current.items:
                raise _InvalidRequirement("compound requisite must have nonempty tuple items")
            stack.extend((item, depth + 1) for item in reversed(current.items))
        elif isinstance(current, CourseRef):
            if not isinstance(current.code, str) or not current.code or current.code != current.code.strip():
                raise _InvalidRequirement("course reference must have a nonempty exact code")
        elif isinstance(current, Condition):
            if not isinstance(current.text, str) or not current.text.strip():
                raise _InvalidRequirement("condition must have nonempty text")
        else:
            raise _InvalidRequirement(f"unsupported requisite node: {type(current).__name__}")
    return tuple(output)


def _required_raw_segments(raw: str | None) -> tuple[tuple[str, str], ...]:
    """Extract requisite text while excluding explicitly recommended material."""
    if not raw or not raw.strip():
        return ()
    return tuple(
        (kind, text)
        for kind, text in split_requisite_segments(raw)
        if kind in {"prerequisite", "corequisite"}
    )


def _choice_groups(req: Req) -> tuple[tuple[tuple[str, ...], ...], bool]:
    """Describe OR branches as AND groups, retaining unresolved conditions."""
    def expand(node: Req):
        if isinstance(node, CourseRef):
            return ((node.code,),), False
        if isinstance(node, Condition):
            return ((node.text,),), False
        if isinstance(node, AnyOf):
            groups: set[tuple[str, ...]] = set()
            truncated = False
            for child in node.items:
                child_groups, child_truncated = expand(child)
                truncated |= child_truncated
                for group in child_groups:
                    if group not in groups and len(groups) == _MAX_CHOICE_GROUPS:
                        return tuple(sorted(groups)), True
                    groups.add(group)
            return tuple(sorted(groups)), truncated
        if isinstance(node, AllOf):
            groups: set[tuple[str, ...]] = {()}
            truncated = False
            for child in node.items:
                child_groups, child_truncated = expand(child)
                truncated |= child_truncated
                combined: set[tuple[str, ...]] = set()
                overflow = False
                for left in sorted(groups):
                    for right in child_groups:
                        group = left + right
                        if group not in combined and len(combined) == _MAX_CHOICE_GROUPS:
                            overflow = True
                            break
                        combined.add(group)
                    if overflow:
                        break
                groups = combined
                if overflow:
                    truncated = True
            return tuple(sorted(groups)), truncated
        raise TypeError(f"unsupported requisite node: {type(node).__name__}")

    return expand(req)


def _distinct_courses(
    results: list[_Evaluation],
    campus_equivalents: Mapping[str, frozenset[str]] | None,
) -> list[list[_Evaluation]]:
    """Group evaluated alternatives by the course they name.

    An alternative that resolved to one course is that course. Two
    alternatives that resolved to campus equivalents of one another name the
    same course at two campuses, so they belong to one group. A compound
    alternative names several courses and is never collapsed into another.
    """
    groups: list[list[_Evaluation]] = []
    for result in results:
        for group in groups:
            if _same_course(group[0], result, campus_equivalents):
                group.append(result)
                break
        else:
            groups.append([result])
    return groups


def _same_course(
    left: _Evaluation,
    right: _Evaluation,
    campus_equivalents: Mapping[str, frozenset[str]] | None,
) -> bool:
    """Whether two alternatives resolved to the same course."""
    if len(left.dependencies) != 1 or len(right.dependencies) != 1:
        return False
    left_code = next(iter(left.dependencies))
    right_code = next(iter(right.dependencies))
    if left_code == right_code:
        return True
    if normalize_code(left_code) == normalize_code(right_code):
        return True
    if not campus_equivalents:
        return False
    return right_code in campus_equivalents.get(left_code, ())


def _evaluate(
    req: Req | None,
    owner: str,
    *,
    selected: set[str],
    completed: set[str],
    courses: Mapping[str, CourseRequirement],
    completed_aliases: frozenset[str] = frozenset(),
    selected_aliases: Mapping[str, str] | None = None,
    campus_equivalents: Mapping[str, frozenset[str]] | None = None,
) -> _Evaluation:
    if req is None:
        return _Evaluation(True)
    if isinstance(req, CourseRef):
        canonical = normalize_code(req.code) or req.code
        names = tuple(dict.fromkeys((req.code, canonical)))
        if any(name in completed or name in completed_aliases for name in names):
            return _Evaluation(True)
        # A requirement may name the other campus's offering, or the old subject
        # of the course the student selected (QTM 150 -> DATASCI 150). The
        # student's own course is the one that satisfies it.
        matched = next((name for name in names if name in selected), None)
        if matched is None:
            matched = next(((selected_aliases or {}).get(name) for name in names
                            if (selected_aliases or {}).get(name)), None)
        if matched is None:
            return _Evaluation(False, blockers=(SequenceBlocker(owner, "missing_prerequisite", (req.code,)),))
        target = next((courses.get(name) for name in (matched, req.code, canonical)
                       if courses.get(name) is not None), None)
        if target is None:
            return _Evaluation(False, blockers=(SequenceBlocker(req.code, "unknown_course"),))
        if target.lifecycle != "current":
            return _Evaluation(False, blockers=(SequenceBlocker(req.code, "retired_prerequisite"),))
        return _Evaluation(True, frozenset((matched,)))
    if isinstance(req, Condition):
        return _Evaluation(False, blockers=(SequenceBlocker(owner, "unresolved_condition", (req.text,)),))
    if isinstance(req, AllOf):
        results = [
            _evaluate(item, owner, selected=selected, completed=completed, courses=courses,
                      completed_aliases=completed_aliases, selected_aliases=selected_aliases,
                      campus_equivalents=campus_equivalents)
            for item in req.items
        ]
        blockers = tuple(blocker for result in results for blocker in result.blockers)
        choice_blockers = tuple(
            blocker for blocker in blockers
            if blocker.reason in {"alternative_required", "multiple_alternatives_selected"}
        )
        if choice_blockers:
            groups, truncated = _choice_groups(req)
            options = (tuple(sorted({item for group in groups for item in group}))
                       if not truncated and all(len(group) == 1 for group in groups) else ())
            reason = ("multiple_alternatives_selected"
                      if any(b.reason == "multiple_alternatives_selected" for b in choice_blockers)
                      else "alternative_required")
            blockers = tuple(b for b in blockers if b not in choice_blockers) + (
                SequenceBlocker(owner, reason, options, groups, truncated),
            )
        return _Evaluation(
            all(result.ready for result in results),
            frozenset(code for result in results for code in result.dependencies),
            blockers,
        )
    if isinstance(req, AnyOf):
        if any(_satisfied_by_completed(item, completed, completed_aliases) for item in req.items):
            return _Evaluation(True)
        results = [
            _evaluate(item, owner, selected=selected, completed=completed, courses=courses,
                      completed_aliases=completed_aliases, selected_aliases=selected_aliases,
                      campus_equivalents=campus_equivalents)
            for item in req.items
        ]
        viable = [result for result in results if result.ready]
        if len(viable) == 1:
            return viable[0]
        if len(viable) > 1:
            # Two alternatives that are the same course at two campuses are one
            # choice, not a conflict: "MATH 111 or MATH_OX 111" is one course,
            # and taking it at either campus is taking it.
            distinct = _distinct_courses(viable, campus_equivalents)
            if len(distinct) == 1:
                merged = distinct[0]
                return _Evaluation(
                    True,
                    frozenset(code for result in merged for code in result.dependencies),
                    tuple(blocker for result in merged for blocker in result.blockers),
                )
            chosen = min(viable, key=lambda r: (len(r.dependencies), tuple(sorted(r.dependencies))))
            return _Evaluation(True, chosen.dependencies, chosen.blockers)
        # Keep every viable route visible. Flattening these values would make
        # (A AND B) OR C look like three interchangeable options.
        groups, truncated = _choice_groups(req)
        # Keep the legacy flat field only when every path is a single choice;
        # otherwise it falsely suggests that compound prerequisites are ORs.
        options = (tuple(sorted({choice for group in groups for choice in group}))
                   if not truncated and all(len(group) == 1 for group in groups) else ())
        return _Evaluation(False, blockers=(SequenceBlocker(
            owner, "alternative_required", options, groups, truncated),))
    raise TypeError(f"unsupported requisite node: {type(req).__name__}")


def _satisfied_by_completed(
    req: Req, completed: set[str], completed_aliases: frozenset[str] = frozenset()
) -> bool:
    if isinstance(req, CourseRef):
        return req.code in completed or req.code in completed_aliases
    if isinstance(req, Condition):
        return False
    if isinstance(req, AllOf):
        return all(_satisfied_by_completed(item, completed, completed_aliases)
                   for item in req.items)
    if isinstance(req, AnyOf):
        return any(_satisfied_by_completed(item, completed, completed_aliases)
                   for item in req.items)
    raise TypeError(f"unsupported requisite node: {type(req).__name__}")


def plan_sequence(
    courses: Mapping[str, CourseRequirement],
    selected_codes: Sequence[str],
    completed_codes: Sequence[str] = (),
    campus_equivalents: Mapping[str, frozenset[str]] | None = None,
) -> SequencePlan:
    """Plan safe stages; unresolved facts block affected courses and dependents.

    Course references are exact atlas codes. Only selected, known courses can
    enter stages. Recommendations are intentionally absent from the input tree.

    ``campus_equivalents`` maps a course code to the codes of the same course
    at the other campus. A student who took `MATH_OX 111` at Oxford has taken
    what a `MATH 111` requirement asks for, so the requirement is satisfied.
    The student's own plan is untouched: only the satisfaction test knows
    about the equivalence.
    """
    if len(courses) > _MAX_COURSES or len(selected_codes) > _MAX_SELECTED or len(completed_codes) > _MAX_COMPLETED:
        raise ValueError("sequence input exceeds the supported size")
    selected = {normalize_code(code) or code for code in selected_codes}
    completed = {normalize_code(code) or code for code in completed_codes}
    if len(selected) != len(selected_codes) or len(completed) != len(completed_codes):
        # Duplicate input is harmless but is an avoidable source of ambiguity.
        selected_codes = tuple(sorted(selected))
    selected = set(selected_codes) - completed
    referenced_selected = selected
    completed_aliases: frozenset[str] = frozenset()
    selected_aliases: dict[str, str] = {}
    if campus_equivalents:
        completed_aliases = frozenset(
            alias for code in completed
            for alias in campus_equivalents.get(code, ())
            if alias not in completed
        )
        # A requirement may name the other campus's offering of a course the
        # student selected; the student's own course satisfies it.
        for code in selected:
            for alias in campus_equivalents.get(code, ()):
                selected_aliases.setdefault(alias, code)

    blockers: set[SequenceBlocker] = set()
    known_selected = selected.intersection(courses)
    for code in sorted(selected - courses.keys()):
        blockers.add(SequenceBlocker(code, "unknown_course"))

    # Per-course hard blockers and dependency edges. The corequisite edges are
    # collected separately and collapsed into same-stage bundles below.
    prereq_dependencies: dict[str, set[str]] = {code: set() for code in known_selected}
    coreq_dependencies: dict[str, set[str]] = {code: set() for code in known_selected}
    blocked: set[str] = set(selected - courses.keys())
    for code in sorted(known_selected):
        course = courses[code]
        if getattr(course, "lifecycle", "current") != "current":
            blockers.add(SequenceBlocker(code, "course_retired"))
            blocked.add(code)
            continue
        if course.code != code:
            blockers.add(SequenceBlocker(code, "course_code_mismatch"))
            blocked.add(code)
        try:
            if course.requisites_raw is not None and not isinstance(course.requisites_raw, str):
                raise _InvalidRequirement("raw requisites must be text")
            for tree in (course.prerequisites, course.corequisites):
                if tree is not None:
                    _walk(tree)
        except (AttributeError, TypeError, ValueError):
            blockers.add(SequenceBlocker(code, "requirements_invalid"))
            blocked.add(code)
            continue
        if not isinstance(course.parse_status, str) or course.parse_status not in {"none", "parsed"}:
            blockers.add(SequenceBlocker(code, "requirements_unparsed"))
            blocked.add(code)
        elif course.parse_status == "none" and (course.prerequisites or course.corequisites):
            blockers.add(SequenceBlocker(code, "requirements_invalid"))
            blocked.add(code)
        required_raw = _required_raw_segments(course.requisites_raw)
        if course.parse_status == "none" and required_raw:
            blockers.add(SequenceBlocker(code, "requirements_invalid"))
            blocked.add(code)
        if course.parse_status == "parsed":
            parsed_by_kind = {
                "prerequisite": course.prerequisites,
                "corequisite": course.corequisites,
            }
            missing_raw_trees = {
                kind for kind, _text in required_raw if parsed_by_kind[kind] is None
            }
            if missing_raw_trees:
                blockers.add(SequenceBlocker(code, "requirements_invalid", tuple(sorted(missing_raw_trees))))
                blocked.add(code)
            required_raw_text = " ".join(text for _kind, text in required_raw)
            if _GRADE_RE.search(required_raw_text):
                blockers.add(SequenceBlocker(code, "unresolved_condition", ("grade requirement",)))
                blocked.add(code)
            prereq = _evaluate(
                course.prerequisites,
                code,
                selected=referenced_selected,
                completed=completed,
                courses=courses,
                completed_aliases=completed_aliases,
                selected_aliases=selected_aliases,
                campus_equivalents=campus_equivalents,
            )
            coreq = _evaluate(
                course.corequisites,
                code,
                selected=referenced_selected,
                completed=completed,
                courses=courses,
                completed_aliases=completed_aliases,
                selected_aliases=selected_aliases,
                campus_equivalents=campus_equivalents,
            )
            prereq_dependencies[code].update(prereq.dependencies)
            coreq_dependencies[code].update(coreq.dependencies)
            for result, is_coreq in ((prereq, False), (coreq, True)):
                if not result.ready:
                    if is_coreq:
                        blockers.update(
                            SequenceBlocker(
                                blocker.code,
                                "missing_corequisite" if blocker.reason == "missing_prerequisite" else blocker.reason,
                                blocker.alternatives,
                                blocker.alternative_groups,
                                blocker.alternative_groups_truncated,
                            )
                            for blocker in result.blockers
                        )
                    else:
                        blockers.update(result.blockers)
                    blocked.add(code)

    # Same-stage corequisite bundles use union-find over explicitly selected
    # corequisite courses. Already completed corequisites need no bundle.
    parent = {code: code for code in known_selected}

    def find(code: str) -> str:
        while parent[code] != code:
            parent[code] = parent[parent[code]]
            code = parent[code]
        return code

    def union(left: str, right: str) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[max(a, b)] = min(a, b)

    for code, dependencies in coreq_dependencies.items():
        for dependency in dependencies:
            if dependency in known_selected:
                union(code, dependency)

    bundles: dict[str, set[str]] = {}
    for code in known_selected:
        bundles.setdefault(find(code), set()).add(code)

    bundle_edges: dict[str, set[str]] = {root: set() for root in bundles}
    for code, dependencies in prereq_dependencies.items():
        root = find(code)
        for dependency in dependencies:
            if dependency not in known_selected:
                continue
            dep_root = find(dependency)
            if root == dep_root:
                blockers.add(SequenceBlocker(code, "prerequisite_cycle", tuple(sorted(bundles[root]))))
                blocked.update(bundles[root])
            else:
                bundle_edges[root].add(dep_root)

    # Find all nodes participating in a prerequisite cycle (including self
    # edges) before propagating blocks to downstream selections.
    visiting: list[str] = []
    state: dict[str, int] = {}
    cyclic: set[str] = set()

    def visit(node: str) -> None:
        state[node] = 1
        visiting.append(node)
        for dependency in sorted(bundle_edges[node]):
            if state.get(dependency, 0) == 0:
                visit(dependency)
            elif state.get(dependency) == 1:
                cyclic.update(visiting[visiting.index(dependency) :])
        visiting.pop()
        state[node] = 2

    for root in sorted(bundle_edges):
        if state.get(root, 0) == 0:
            visit(root)
    for root in sorted(cyclic):
        alternatives = tuple(sorted(bundles[root]))
        for code in alternatives:
            blockers.add(SequenceBlocker(code, "prerequisite_cycle", alternatives))
        blocked.update(alternatives)

    # Any bundle with one blocked member is unsafe as a concurrent stage.
    changed = True
    while changed:
        changed = False
        blocked_roots = {find(code) for code in blocked if code in known_selected}
        for root in blocked_roots:
            for code in bundles[root]:
                if code not in blocked:
                    blocked.add(code)
                    blockers.add(SequenceBlocker(code, "blocked_corequisite"))
                    changed = True
        for root, dependencies in bundle_edges.items():
            if root in blocked_roots:
                continue
            if any(dependency in blocked_roots for dependency in dependencies):
                for code in bundles[root]:
                    if code not in blocked:
                        blocked.add(code)
                        blockers.add(SequenceBlocker(code, "blocked_prerequisite"))
                        changed = True

    # Topological ordering with a sorted frontier gives stable stage order.
    eligible_roots = set(bundles) - {find(code) for code in blocked if code in known_selected}
    remaining = {
        root: {dep for dep in bundle_edges[root] if dep in eligible_roots}
        for root in eligible_roots
    }
    stages: list[tuple[str, ...]] = []
    while remaining:
        ready = sorted(root for root, deps in remaining.items() if not deps)
        if not ready:  # Defensive; cycle detection above should have caught it.
            break
        stage = tuple(sorted(code for root in ready for code in bundles[root]))
        stages.append(stage)
        for root in ready:
            del remaining[root]
        for deps in remaining.values():
            deps.difference_update(ready)

    ordered_blockers = tuple(sorted(blockers, key=lambda item: (item.code, item.reason, item.alternatives)))
    edges = tuple(sorted(
        (code, dependency)
        for code, dependencies in prereq_dependencies.items()
        for dependency in dependencies
        if dependency in known_selected
    ))
    staged = {code for stage in stages for code in stage}
    corequisites = tuple(sorted(
        tuple(sorted(code for code in bundle if code in staged))
        for bundle in bundles.values()
        if len([code for code in bundle if code in staged]) > 1
    ))
    return SequencePlan(tuple(stages), ordered_blockers, not ordered_blockers, edges,
                        corequisites)


@dataclass(frozen=True)
class TermPacking:
    """A deterministic term assignment for a plan's selected courses."""

    terms: tuple[tuple[str, ...], ...]
    unscheduled: tuple[str, ...]
    credits: tuple[float, ...]


def pack_terms(
    plan: SequencePlan,
    *,
    credits: Mapping[str, float] | None = None,
    seasons: Mapping[str, frozenset[str]] | None = None,
    completed: Sequence[str] = (),
    max_credits: float = 16.0,
    max_courses: int = 5,
    max_terms: int = 8,
    first_season: str = "Fall",
    away: frozenset[int] = frozenset(),
) -> TermPacking:
    """Pack prerequisite stages into terms with a credit and course cap.

    The stages still decide the order. A course can move into a term as soon as
    its own selected prerequisites are in an earlier term, which lets two
    adjacent stages overlap without ever putting a course before its
    prerequisite. Among ready courses, the one with the longest chain still
    waiting on it goes first. A course's known offered seasons are a preference; when no
    season-matching course can fill a term, a ready course is used anyway so a
    sparse offering record cannot deadlock the plan. A term in `away` (0-based: a
    semester abroad or off) stays in the calendar with no courses.
    """
    stage_of = {code: index for index, stage in enumerate(plan.stages) for code in stage}
    if not stage_of:
        return TermPacking((), (), ())
    bundle_of: dict[str, tuple[str, ...]] = {}
    for bundle in plan.corequisites:
        for code in bundle:
            bundle_of[code] = tuple(bundle)
    units = sorted({bundle_of.get(code, (code,)) for code in stage_of},
                   key=lambda unit: (min(stage_of[code] for code in unit), unit))
    unit_of = {code: unit for unit in units for code in unit}
    dependencies = {unit: set() for unit in units}
    for code, dependency in plan.prerequisites:
        if code in unit_of and dependency in unit_of:
            left, right = unit_of[code], unit_of[dependency]
            if left != right:
                dependencies[left].add(right)
    # Critical path first: a ready course with a long chain still behind it goes
    # before one nothing depends on, so an elective never pushes MATH 111 (and the
    # four courses waiting on it) back a term.
    dependents: dict[tuple[str, ...], set[tuple[str, ...]]] = {unit: set() for unit in units}
    for unit, needs in dependencies.items():
        for need in needs:
            dependents[need].add(unit)
    height: dict[tuple[str, ...], int] = {}

    def height_of(unit: tuple[str, ...]) -> int:
        if unit not in height:
            height[unit] = 0  # a cycle cannot recurse forever
            height[unit] = 1 + max((height_of(d) for d in dependents[unit]), default=0)
        return height[unit]

    credit_value = credits or {}
    offered = seasons or {}
    done_codes = set(completed)
    done_units: set[tuple[str, ...]] = set()
    remaining = set(units)
    terms: list[tuple[str, ...]] = []
    term_credits: list[float] = []
    cycle = ("Fall", "Spring") if first_season == "Fall" else ("Spring", "Fall")

    def credits_of(unit) -> float:
        return sum(float(credit_value.get(code, 3.0)) for code in unit)

    def offered_in(unit, season: str) -> bool:
        return all(_offered_in(code, offered, season) for code in unit)

    for index in range(max(0, max_terms)):
        season = cycle[index % len(cycle)]
        if index in away:
            terms.append(())
            term_credits.append(0.0)
            continue
        eligible = sorted(
            (unit for unit in remaining
             if dependencies[unit] <= done_units and not set(unit) & done_codes),
            key=lambda unit: (-height_of(unit), min(stage_of[code] for code in unit), unit),
        )
        chosen: list[tuple[str, ...]] = []
        used = 0.0
        for unit in eligible:
            if not offered_in(unit, season):
                continue
            value = credits_of(unit)
            if len(chosen) + len(unit) > max_courses or used + value > max_credits:
                continue
            chosen.append(unit)
            used += value
        if not chosen:
            # A course offered only in an unmodelled season would otherwise
            # never be scheduled. Season is a preference, not a hard block.
            for unit in eligible:
                value = credits_of(unit)
                if len(chosen) + len(unit) > max_courses or used + value > max_credits:
                    continue
                chosen.append(unit)
                used += value
        if not chosen:
            break
        codes = tuple(sorted(code for unit in chosen for code in unit))
        terms.append(codes)
        term_credits.append(used)
        done_codes.update(codes)
        done_units.update(chosen)
        remaining.difference_update(chosen)
        if not remaining:
            break
    unscheduled = tuple(sorted(code for unit in remaining for code in unit))
    return TermPacking(tuple(terms), unscheduled, tuple(term_credits))


def _offered_in(code: str, seasons: Mapping[str, frozenset[str]], season: str) -> bool:
    known = seasons.get(code)
    return not known or season.casefold() in known


# A course in a written-out plan is placed wrong (an error) or placed on an
# assumption the checker cannot confirm (a caution).
@dataclass(frozen=True)
class CourseCheck:
    code: str
    term: int
    problems: tuple[dict, ...] = ()
    cautions: tuple[dict, ...] = ()
    # (prerequisite, term it is in); term 0 means the student already took it.
    builds_on: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class TermCheck:
    season: str
    credits: float
    courses: tuple[CourseCheck, ...]
    problems: tuple[dict, ...] = ()
    cautions: tuple[dict, ...] = ()


@dataclass(frozen=True)
class PlanCheck:
    terms: tuple[TermCheck, ...]
    # (course, prerequisite) pairs the plan satisfies inside its own terms.
    prerequisites: tuple[tuple[str, str], ...] = ()

    @property
    def problem_count(self) -> int:
        return sum(len(term.problems) + sum(len(c.problems) for c in term.courses)
                   for term in self.terms)

    @property
    def caution_count(self) -> int:
        return sum(len(term.cautions) + sum(len(c.cautions) for c in term.courses)
                   for term in self.terms)


def check_terms(
    terms: Sequence[Sequence[str]],
    seasons: Sequence[str],
    *,
    courses: Mapping[str, CourseRequirement],
    completed: Sequence[str] = (),
    campus_equivalents: Mapping[str, frozenset[str]] | None = None,
    credits: Mapping[str, float] | None = None,
    offered: Mapping[str, frozenset[str]] | None = None,
    max_credits: float = 16.0,
    max_courses: int = 5,
) -> PlanCheck:
    """Check a schedule someone wrote out, term by term, against the parsed graph.

    This is the other half of `pack_terms`: that builds a schedule, this one
    tests a given one. Each course must come after its prerequisites (in an
    earlier term, or completed) and with its corequisites (the same term or
    earlier), in a season it is offered, inside the term's load. Every course
    that passes says what it builds on and where, so a reader sees the chain
    as well as the breaks. Requirements the parser could not read, conditions
    and a summer course not seen in a captured summer are cautions: the checker
    cannot confirm them, and it never guesses.
    """
    equivalents = campus_equivalents or {}
    credit_value = credits or {}
    seasons_offered = offered or {}

    def names(code: str) -> set[str]:
        canonical = normalize_code(code) or code
        return {code, canonical, *equivalents.get(code, ()), *equivalents.get(canonical, ())}

    done = {normalize_code(code) or code for code in completed}
    done_names = {name for code in done for name in names(code)}
    completed_aliases = frozenset(done_names - done)
    first_term: dict[str, int] = {}
    for index, codes in enumerate(terms, 1):
        for code in codes:
            for name in names(code):
                first_term.setdefault(name, index)

    def placed(code: str) -> int | None:
        return min((first_term[n] for n in names(code) if n in first_term), default=None)

    def order_issue(blocker: SequenceBlocker, index: int, coreq: bool) -> tuple[str, dict]:
        kind = "corequisite" if coreq else "prerequisite"
        if blocker.reason in {"missing_prerequisite", "unknown_course"}:
            groups: tuple[tuple[str, ...], ...] = (
                (blocker.alternatives[0] if blocker.alternatives else blocker.code,),)
        elif blocker.reason == "alternative_required":
            groups = blocker.alternative_groups or tuple((c,) for c in blocker.alternatives)
        elif blocker.reason == "unresolved_condition":
            return "caution", {"kind": "condition_unchecked",
                               "text": (blocker.alternatives or ("",))[0]}
        elif blocker.reason == "retired_prerequisite":
            return "caution", {"kind": "retired_prerequisite", "code": blocker.code}
        else:
            return "caution", {"kind": blocker.reason}
        # The route closest to done: fewest courses the schedule lacks, then fewest
        # placed too late, the home campus first. Its courses split into the ones
        # to move earlier and the ones to add, which is what the student acts on.
        def reading(group):
            late = {code: placed(code) for code in group if not names(code) & done_names
                    and placed(code) is not None
                    and ((placed(code) > index) if coreq else (placed(code) >= index))}
            absent = [code for code in group if not names(code) & done_names
                      and placed(code) is None]
            oxford = sum("_OX" in code for code in group)
            # "or equivalent transfer credit" is a route, but not one a schedule takes.
            words = sum(_COURSE_CODE.fullmatch(code) is None for code in group)
            return (words, len(absent), len(late), oxford, len(group)), late, absent
        best = min(groups, key=lambda group: reading(group)[0])
        _rank, late, absent = reading(best)
        issue = {"kind": f"{kind}_{'missing' if absent else 'too_late'}", "needs": list(best)}
        if late:
            issue["too_late"] = late
        if absent:
            issue["not_in_schedule"] = absent
        if len(groups) > 1:
            issue["other_routes"] = len(groups) - 1
        return "problem", issue

    checked: list[TermCheck] = []
    edges: list[tuple[str, str]] = []
    seen: set[str] = set()
    for index, codes in enumerate(terms, 1):
        season = seasons[index - 1] if index - 1 < len(seasons) else ""
        earlier = {code for term in terms[:index - 1] for code in term}
        this_term = set(codes)
        results: list[CourseCheck] = []
        for code in codes:
            problems: list[dict] = []
            cautions: list[dict] = []
            builds: list[tuple[str, int]] = []
            own = names(code)
            if own & done_names:
                problems.append({"kind": "already_completed"})
            if own & seen:
                problems.append({"kind": "repeated", "first_term": placed(code)})
            seen |= own
            course = courses.get(code)
            if course is None:
                results.append(CourseCheck(code, index, (*problems, {"kind": "not_a_course"})))
                continue
            if getattr(course, "lifecycle", "current") != "current":
                results.append(CourseCheck(code, index, (*problems, {"kind": "retired"})))
                continue
            known = seasons_offered.get(code)
            if season in {"Fall", "Spring"} and known and season.casefold() not in known:
                problems.append({"kind": "not_offered", "season": season,
                                 "offered_in": sorted(s.title() for s in known)})
            elif season == "Summer" and known and "summer" not in known:
                # Fewer summer terms are captured; absence is a caution, not proof.
                cautions.append({"kind": "not_seen_in_summer",
                                 "offered_in": sorted(s.title() for s in known)})
            try:
                for tree in (course.prerequisites, course.corequisites):
                    if tree is not None:
                        _walk(tree)
                readable = course.parse_status in {"none", "parsed"}
            except (AttributeError, TypeError, ValueError):
                readable = False
            if not readable:
                cautions.append({"kind": "requirements_unreadable"})
            else:
                for tree, coreq in ((course.prerequisites, False), (course.corequisites, True)):
                    have = (earlier | this_term) - {code} if coreq else earlier
                    aliases = {alias: mine for mine in have for alias in equivalents.get(mine, ())}
                    result = _evaluate(tree, code, selected=have, completed=done,
                                       courses=courses, completed_aliases=completed_aliases,
                                       selected_aliases=aliases,
                                       campus_equivalents=equivalents)
                    for dependency in sorted(result.dependencies):
                        builds.append((dependency, placed(dependency) or 0))
                        if not coreq:
                            edges.append((code, dependency))
                    if not result.ready:
                        for blocker in result.blockers:
                            bucket, issue = order_issue(blocker, index, coreq)
                            target = problems if bucket == "problem" else cautions
                            if issue not in target:
                                target.append(issue)
                    if tree is not None:
                        for node in _walk(tree):
                            if isinstance(node, CourseRef):
                                hit = names(node.code) & done_names
                                if hit and all(b[0] not in hit for b in builds):
                                    builds.append((min(hit & done or hit), 0))
            results.append(CourseCheck(code, index, tuple(problems), tuple(cautions),
                                       tuple(dict.fromkeys(builds))))
        load = sum(float(credit_value.get(code, 3.0)) for code in codes)
        term_problems: list[dict] = []
        term_cautions: list[dict] = []
        if load > max_credits:
            term_problems.append({"kind": "over_credit_cap", "credits": load, "cap": max_credits})
        if len(codes) > max_courses:
            term_problems.append({"kind": "over_course_cap", "courses": len(codes),
                                  "cap": max_courses})
        if season not in {"Fall", "Spring", "Summer"}:
            term_cautions.append({"kind": "offerings_unchecked", "season": season or "unknown"})
        checked.append(TermCheck(season, load, tuple(results), tuple(term_problems),
                                 tuple(term_cautions)))
    return PlanCheck(tuple(checked), tuple(dict.fromkeys(edges)))


@dataclass(frozen=True)
class Reach:
    """How close a student is to a course, from the parsed graph."""

    code: str
    # "open": every prerequisite is met; "one_away"/"further": the closest route
    # still lacks one / several courses; "condition": only a condition (a grade,
    # a permission) is left; "unreadable": requirements not parsed.
    status: str
    uses: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    corequisites: tuple[str, ...] = ()
    conditions: tuple[str, ...] = ()
    # For a "what needs X" question: "required" when every route needs X,
    # "one_option" when another route avoids it.
    target: str | None = None


def reachable_courses(
    candidates: Sequence[str],
    *,
    courses: Mapping[str, CourseRequirement],
    completed: Sequence[str] = (),
    campus_equivalents: Mapping[str, frozenset[str]] | None = None,
    target: str | None = None,
) -> tuple[Reach, ...]:
    """Which candidates the student can take now, and what the rest still need.

    The reverse of a plan: from what the student finished, each course is open
    (with the finished courses its route uses), one course away, or further,
    always on the route closest to done. With a target ("what needs MATH 112?"),
    each course also says whether every route needs the target or another route
    avoids it. Conditions are reported, never judged.
    """
    equivalents = campus_equivalents or {}

    def names(code: str) -> set[str]:
        canonical = normalize_code(code) or code
        return {code, canonical, *equivalents.get(code, ()), *equivalents.get(canonical, ())}

    done = {normalize_code(code) or code for code in completed}
    done_names = {name for code in done for name in names(code)}
    aliases = frozenset(done_names - done)
    target_names = names(target) if target else set()

    def stem(code: str) -> str:
        match = re.match(r"([A-Z]+)(?:_OX)?\s+(\d{3})", code)
        return f"{match.group(1)} {match.group(2)}" if match else code

    def is_target(code: str) -> bool:
        # MATH 112Z and MATH_OX 112 are MATH 112 in another form, not another route.
        return bool(names(code) & target_names) or (
            target is not None and stem(code) == stem(target))

    def gap(tree, owner, have_names):
        """(ready, missing courses on the closest route, conditions) for one tree."""
        have = {normalize_code(c) or c for c in have_names}
        result = _evaluate(tree, owner, selected=set(), completed=have, courses=courses,
                           completed_aliases=frozenset(), campus_equivalents=equivalents)
        missing: list[str] = []
        conditions: list[str] = []
        for blocker in result.blockers:
            if blocker.reason == "unresolved_condition":
                conditions.append((blocker.alternatives or ("",))[0])
                continue
            if blocker.reason == "alternative_required":
                groups = blocker.alternative_groups or tuple((c,) for c in blocker.alternatives)
            else:
                groups = ((blocker.alternatives[0] if blocker.alternatives else blocker.code),),
            def rank(group):
                lacking = [c for c in group if not names(c) & have_names]
                return (sum(_COURSE_CODE.fullmatch(c) is None for c in group), len(lacking),
                        sum("_OX" in c for c in group), lacking)
            best = min(groups, key=rank)
            missing.extend(c for c in rank(best)[3] if c not in missing)
        return result.ready, missing, conditions

    reached: list[Reach] = []
    for code in candidates:
        if names(code) & done_names:
            continue
        course = courses.get(code)
        if course is None or getattr(course, "lifecycle", "current") != "current":
            continue
        try:
            for tree in (course.prerequisites, course.corequisites):
                if tree is not None:
                    _walk(tree)
            readable = course.parse_status in {"none", "parsed"}
        except (AttributeError, TypeError, ValueError):
            readable = False
        if not readable:
            reached.append(Reach(code, "unreadable"))
            continue
        ready, missing, conditions = gap(course.prerequisites, code, done_names | aliases)
        _co_ready, co_missing, _co_conditions = gap(course.corequisites, code,
                                                    done_names | aliases)
        mentioned = [node.code for node in (_walk(course.prerequisites)
                                            if course.prerequisites is not None else ())
                     if isinstance(node, CourseRef)]
        uses = tuple(dict.fromkeys(
            min(names(c) & done) if names(c) & done else min(names(c) & done_names)
            for c in mentioned if names(c) & done_names))
        role = None
        if target_names and any(is_target(c) for c in mentioned):
            # Every route needs the target when even all its other courses do not open it.
            others = {n for c in mentioned if not is_target(c) for n in names(c)}
            role = "one_option" if gap(course.prerequisites, code, others)[0] else "required"
        status = ("open" if ready else "one_away" if len(missing) == 1
                  else "further" if missing else "condition")
        reached.append(Reach(code, status, uses, tuple(missing), tuple(co_missing),
                             tuple(conditions), role))
    return tuple(reached)
