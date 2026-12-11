"""Whether a program's courses fit in a number of terms: picked, ordered and packed by code.

A student asking "can I graduate in three semesters?" needs the program's courses
laid out term by term, in prerequisite order, under a normal load. The prerequisite
order comes from `plan_sequence` over the parsed Atlas graph and the packing from
`pack_terms`; nothing here reads a model's view of a course.

Program lines are read the way a student reads them. A choice takes one course; a
program that lists two tracks side by side ("Computer Science BS", "... with AI
Concentration") is planned on one of them; a line that asks for courses by subject
and level ("Three 400-level CS courses") becomes a slot the caller fills with the
real courses of that kind the graph reaches soonest; a line that names neither
("six to nine track-specific courses") stays a counted slot that takes room in a
term but carries no prerequisites, because none are known.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from app.advising.sequence import SequencePlan, TermPacking, pack_terms
from app.atlas.records import SUBJECT_RENAMES
from app.programs.requirements import course_mentions

# A plan longer than this is not a plan a student can act on; the packer stops here.
MAX_PLAN_TERMS = 12

CREDITS_IN_RECORD = re.compile(
    r"Credits:\s*(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?", re.IGNORECASE)


def stated_credits(text: str) -> float | None:
    """The credit hours a course record states, or None when it states none."""
    match = CREDITS_IN_RECORD.search(text or "")
    values = [float(value) for value in match.groups() if value] if match else []
    return max(values) if values else None


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_COUNT = r"(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")"
# "3 Advanced QTM electives", "Completion of six to nine track-specific courses":
# a line that opens with how many courses it asks for. A line that opens otherwise
# ("A minimum of seven quantitative courses and ...") summarizes other lines.
_SLOT_LINE = re.compile(
    rf"^\s*(?:(?:completion\s+of|complete|take|choose|select)\s+)?{_COUNT}"
    rf"(?:\s*(?:to|-|–|or)\s*{_COUNT})?\b[^.;:]{{0,70}}?\b(?:courses?|electives?|classes|labs?)\b",
    re.IGNORECASE)
# "One course from each of the following three areas" asks for three courses.
_EACH_OF = re.compile(rf"\bone\b[^.;]{{0,40}}\beach\s+of\b[^.;]{{0,30}}?\b{_COUNT}\b",
                      re.IGNORECASE)
# Lines about how courses count or what they unlock, not courses to take. A line
# that only mentions a limit or a recommendation ("Chemistry 150, 202, 203 ...; Math
# 111 and 116 are recommended") is still a requirement, so these match an aside's
# opening words, and lines the parser gave a course count are never asides.
_ASIDE_ANYWHERE = re.compile(
    r"\b(?:may\s+(?:also\s+)?(?:be\s+)?count(?:ed)?|substitut\w*|prerequisites?\s+(?:for|to)|"
    r"(?:ap|ib)\s+(?:score|credit|exam)|can\s+(?:fulfill|satisfy|be\s+used)|"
    r"may\s+(?:fulfill|satisfy|be\s+used)|students\s+may|to\s+satisfy\s+this|"
    r"n[o\u2019']t\s+count|counts?\s+for\s+only|offered\s+to\b[^.]{0,40}\bonly)\b",
    re.IGNORECASE)
_ASIDE_START = re.compile(
    r"^\s*(?:notes?\b|it\s+is\s+(?:also\s+)?(?:strongly\s+)?recommended|recommended|"
    r"suggested|students\s+(?:are|may|should|who|must\s+meet)|only\s+(?:one|two|three)\b|"
    r"no\s+more\s+than|at\s+most|transfer|an?\s+(?:ap|ib)\b|cross[- ]listed|"
    r"where\s+appropriate|however)",
    re.IGNORECASE)
_LAB = re.compile(r"\blab(?:oratory|s)?\b", re.IGNORECASE)
_NOTES_SECTION = re.compile(r"\b(?:notes?|footnotes?)\b", re.IGNORECASE)
_EXCLUDING = re.compile(r"\b(?:excluding|except|other\s+than|not\s+including)\b",
                        re.IGNORECASE)
_LEVEL_NUMBER = re.compile(r"\b([1-5])00\b")
_AND_ABOVE = re.compile(r"\b(?:or|and)\s+(?:above|higher|up)\b", re.IGNORECASE)
_UPPER_LEVEL = re.compile(r"\bupper[- ]level\b", re.IGNORECASE)
_ELECTIVE = re.compile(r"\belectives?\b", re.IGNORECASE)
# A slot about a field, track or area names courses chosen elsewhere, not the
# program's own subject.
_ELSEWHERE = re.compile(r"\b(?:track|field|area|substantive)\w*|\bother\b[^.;]{0,30}\bdepartments?\b",
                        re.IGNORECASE)
_COURSE_WORD = re.compile(r"\b(?:courses?|electives?|classes|labs?)\b", re.IGNORECASE)
# "Math 211, 250, 318, 321" lists required courses; a menu says it is one ("courses
# such as", "from the following", "including").
_MENU = re.compile(r"\b(?:following|from|among|such\s+as|e\.g\.|includ\w*|options?|list\w*|"
                   r"choose|select|any)\b", re.IGNORECASE)
# A section for some students only ("Students who earn credit for CHEM 150 through
# the AP or IB exams may either") is another path, not part of everyone's plan.
_CONDITIONAL_SECTION = re.compile(r"\b(?:students?|who|if|ap|ib|transfer)\b", re.IGNORECASE)
# "Areas of Specialization / Students might consider choosing their electives to fit
# one of the following": a menu of suggestions, not more requirements. It runs to the
# next notes heading.
_SUGGESTION_HEADING = re.compile(
    r"^\s*(?:areas?\s+of\s+(?:specialization|emphasis|interest|focus)|suggested\b|optional\b|"
    r"sample\s+(?:plans?|schedules?|sequences?)|recommended\s+(?:sequences?|plans?|pathways?))",
    re.IGNORECASE)
_SUGGESTION_SENTENCE = re.compile(
    r"\b(?:might|may|could)\s+(?:consider|wish)\b[^.]{0,80}\b(?:electives?|courses?)\b"
    r"[^.]{0,40}\bto\s+fit\b", re.IGNORECASE)
_BLOCK_END = re.compile(r"^\s*(?:additional\s+information|notes?|footnotes?|honors)\b",
                        re.IGNORECASE)
_ENUMERATOR = re.compile(r"(?:^|\s)(?=[A-H]\.\s+[A-Z])")
_LEADING_COUNT = re.compile(rf"^\s*{_COUNT}\b[^:.;]{{0,60}}[:]", re.IGNORECASE)
_PREREQUISITE_ASIDE = re.compile(r"\([^()]*\bprerequisites?\b[^()]*\)", re.IGNORECASE)
_BARE_NUMBER = re.compile(r"(?<![A-Za-z]\s)(?<![A-Za-z\d])(\d{3}[A-Z]{0,2})(?![\dA-Za-z])")
_SUBJECT_TOKEN = re.compile(r"\b([A-Z][A-Z_]{1,9})\b")
_OR = re.compile(r"\bor\b", re.IGNORECASE)
_CODE_NUMBER = re.compile(r"^([A-Z_]+)\s+(\d{3})([A-Z]*)$")
_TRACK_WORDS = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class PlanLine:
    """One raw program line, as the program read returns it."""

    position: int
    section: str | None
    text: str
    choose: int | None
    codes: tuple[str, ...]


@dataclass(frozen=True)
class Slot:
    """A program line that asks for courses it does not name.

    With a subject, the caller can fill it with real courses of that subject and
    level; without one it stays a counted placeholder.
    """

    position: int
    text: str
    count: int
    subject: str | None = None
    min_level: int = 100
    max_level: int = 999
    excluded: tuple[str, ...] = ()
    # "One upper level laboratory course": only lab sections (an L suffix) count.
    lab: bool = False


@dataclass(frozen=True)
class ProgramPicks:
    codes: tuple[str, ...]
    # Program line position each picked code came from.
    lines: Mapping[str, int]
    slots: tuple[Slot, ...]
    track: str | None = None
    other_tracks: tuple[str, ...] = field(default=())


def _count(raw: str) -> int:
    word = raw.casefold()
    return _NUMBER_WORDS.get(word) or (int(word) if word.isdigit() else 0)


def subject_of(code: str) -> str | None:
    match = _CODE_NUMBER.match(code)
    return match.group(1) if match else None


def level_of(code: str) -> int | None:
    match = _CODE_NUMBER.match(code)
    return int(match.group(2)) if match else None


def program_tracks(lines: Sequence[PlanLine]) -> list[str]:
    """Sections that are alternative versions of the same program, in program order.

    "Computer Science BS Requirements" and "Computer Science BS with AI Concentration
    Requirements" each list the core; a student follows one. Two sections are
    alternatives when they share at least half of the smaller one's courses.
    """
    by_section: dict[str, set[str]] = {}
    for line in lines:
        if line.section and line.codes and not _NOTES_SECTION.search(line.section):
            by_section.setdefault(line.section, set()).update(line.codes)
    names = [name for name, codes in by_section.items() if len(codes) >= 3]
    tracks: list[str] = []
    for index, name in enumerate(names):
        for other in names[index + 1:]:
            left, right = by_section[name], by_section[other]
            if len(left & right) * 2 >= min(len(left), len(right)):
                tracks.extend(track for track in (name, other) if track not in tracks)
    return [name for name in names if name in tracks]


def choose_track(tracks: Sequence[str], text: str) -> str | None:
    """The track the student's words name ("AI concentration"), else the first one."""
    if not tracks:
        return None
    words = set(_TRACK_WORDS.findall((text or "").casefold()))
    shared = set.intersection(*(set(_TRACK_WORDS.findall(t.casefold())) for t in tracks))
    best, best_hits = tracks[0], 0
    for track in tracks:
        own = set(_TRACK_WORDS.findall(track.casefold())) - shared
        hits = len(own & words)
        if hits > best_hits:
            best, best_hits = track, hits
    return best


def _slot_subject(text: str, home: str | None, subjects: Callable[[str], bool]) -> str | None:
    # Only the line's own requirement sentence names its subject; a later note
    # ("several economics courses satisfy the GER") is about something else.
    head = re.split(r"(?<=[a-z0-9)])\.\s", text, maxsplit=1)[0]
    for token in _SUBJECT_TOKEN.findall(head):
        subject = SUBJECT_RENAMES.get(token, token)
        if subjects(subject):
            return subject
    if home and (_levels(text) or _ELECTIVE.search(text)) \
            and not _ELSEWHERE.search(text):
        return home
    return None


def _levels(text: str) -> tuple[int, int] | None:
    """The course numbers a line's level words allow: "200, 300, or 400 Level" is 200-499."""
    head, found, _tail = text.partition("level")
    if not found:
        head, found, _tail = text.lower().partition("level")
    numbers = [int(n) * 100 for n in _LEVEL_NUMBER.findall(head)] if found else []
    # "300 level or higher" means undergraduate courses; 500-level ones are graduate
    # courses a line must name to allow.
    top = 999 if any(number >= 500 for number in numbers) else 499
    if not numbers:
        return (300, top) if _UPPER_LEVEL.search(text) else None
    return min(numbers), top if _AND_ABOVE.search(text) else max(numbers) + 99


def _slot(line: PlanLine, count: int, home: str | None, subjects, excluded=()) -> Slot:
    text = line.text or ""
    low, high = _levels(text) or (100, 499)
    return Slot(line.position, text, count, _slot_subject(text, home, subjects), low, high,
                tuple(excluded), bool(_LAB.search(text)))


def _number_positions(text: str, codes: Sequence[str]) -> dict[str, int]:
    """Where each code's number first appears in the text ("(101)" for ECON 101)."""
    found = {}
    for code in codes:
        match = _CODE_NUMBER.match(code)
        number = f"{match.group(2)}{match.group(3)}" if match else code
        hit = re.search(rf"(?<![\d])({re.escape(number)})(?![\dA-Za-z])", text)
        found[code] = hit.start() if hit else len(text)
    return found


def _clause_codes(text: str, line_codes: Sequence[str], home: str | None = None) -> list[str]:
    """The codes a piece of a line names, in the order it names them.

    The program import already read the whole line's codes; a bare number in the
    piece ("Principles of Microeconomics (101)") is the line's code with that number.
    A number two of the line's codes share goes to the home subject's code.
    """
    read = list(course_mentions(text))
    for match in _BARE_NUMBER.finditer(text):
        number = match.group(1)
        owners = [code for code in line_codes
                  if (m := _CODE_NUMBER.match(code)) and f"{m.group(2)}{m.group(3)}" == number]
        if len(owners) > 1:
            owners = [code for code in owners if subject_of(code) == home] or owners[:0]
        if len(owners) == 1 and owners[0] not in read:
            read.append(owners[0])
    positions = _number_positions(text, read)
    return sorted(dict.fromkeys(read), key=lambda code: positions[code])


def _sub_lines(line: PlanLine, home: str | None) -> list[PlanLine]:
    """A line that runs several lettered requirements together ("A. Two Introductory
    Courses: ... B. One Intermediate Course: ...") read as one line per letter, each
    with the count its own words give."""
    text = _PREREQUISITE_ASIDE.sub(" ", line.text or "")
    parts = [part for part in _ENUMERATOR.split(text) if part.strip()]
    if len(parts) < 2:
        return [line]
    lines = []
    for part in parts:
        body = re.sub(r"^\s*[A-H]\.\s*", "", part).strip()
        count = _LEADING_COUNT.match(body)
        choose = _count(count.group(1)) if count and line.choose is None else line.choose
        codes = tuple(code for code in _clause_codes(body, line.codes, home) if code in line.codes
                      or not line.codes)
        lines.append(PlanLine(line.position, line.section, body, choose, codes))
    return lines


def _or_partners(text: str, codes: Sequence[str]) -> dict[str, set[str]]:
    """Codes joined by "or" ("(101), or Business Economics (FIN 201)"): taking one
    satisfies the other, so a pick of N never takes both."""
    positions = _number_positions(text, codes)
    ordered = sorted((pos, code) for code, pos in positions.items() if pos < len(text))
    partners: dict[str, set[str]] = {}
    for match in _OR.finditer(text):
        left = [code for pos, code in ordered if pos < match.start()]
        right = [code for pos, code in ordered if pos > match.end()]
        if left and right:
            a, b = left[-1], right[0]
            partners.setdefault(a, set()).add(b)
            partners.setdefault(b, set()).add(a)
    return partners


def _clause_routes(clause: str, exists) -> list[list[str]]:
    """A clause's alternatives ("PHYS 141 and PHYS 142 OR PHYS 151 and PHYS 152"), each
    the courses it needs. Each alternative is read with the clause before it, so a bare
    number keeps the subject named earlier ("Math 111 or 116")."""
    cuts = [0, *(match.start() for match in _OR.finditer(clause)), len(clause)]
    routes, seen = [], set()
    for end in cuts[1:]:
        codes = [code for code in course_mentions(clause[:end]) if code not in seen]
        seen.update(codes)
        routes.append([code for code in codes if exists(code)])
    return [route for route in routes if route] or []


def _without_suggestions(lines: Sequence[PlanLine]) -> list[PlanLine]:
    """Drop a block of suggested courses: a heading or sentence that offers them, to the
    next notes heading. Only a short heading with no courses, or a sentence that says
    the electives may be chosen to fit, starts one. Under a notes heading ("Additional
    Information") only a counted line can still be a requirement: the rest are notes
    that name courses ("ECON 101 and 112 are prerequisites ..."), and read as a
    requirement list they look like a second track."""
    kept: list[PlanLine] = []
    skipping = False
    notes = False
    for line in lines:
        text = (line.text or "").strip()
        heading = line.choose is None and not line.codes and len(text) <= 60
        if heading and _BLOCK_END.search(text):
            skipping, notes = False, True
            continue
        if skipping or (notes and line.choose is None):
            continue
        if (heading and _SUGGESTION_HEADING.search(text)) or (
                line.choose is None and _SUGGESTION_SENTENCE.search(text)):
            skipping = True
            continue
        kept.append(line)
    return kept


def program_picks(lines: Iterable[PlanLine], exists: Callable[[str], bool],
                  prefer: Sequence[str] = (), *, track: str | None = None,
                  track_text: str = "") -> ProgramPicks:
    """The courses a student must take for a program, one representative per choice.

    A choice ("MATH 111 or MATH 115", "two of the following") takes the courses the
    student already did or asked about first, then the line's own order. A list of
    more than three courses with no count and no "and" is a menu, not a requirement.
    """
    lines = _without_suggestions([line for line in lines
                                  if not (line.section and _CONDITIONAL_SECTION.search(line.section))])
    tracks = program_tracks(lines)
    chosen = track if track in tracks else choose_track(tracks, track_text)
    lines = [line for line in lines if not tracks or line.section not in tracks
             or line.section == chosen]
    home_counts = Counter(subject_of(code) for line in lines for code in line.codes
                          if exists(code) and subject_of(code))
    home = home_counts.most_common(1)[0][0] if home_counts else None
    known_subjects = set(home_counts)
    lines = [sub for line in lines for sub in _sub_lines(line, home)]

    def subjects(subject: str) -> bool:
        return subject in known_subjects or any(
            exists(f"{subject} {number}") for number in (100, 101, 110, 150, 170, 190, 200))

    preferred = list(dict.fromkeys(prefer))
    codes: list[str] = []
    origin: dict[str, int] = {}
    slots: list[Slot] = []

    def take(code: str, position: int) -> None:
        if code not in origin:
            codes.append(code)
            origin[code] = position

    def introduces(index: int, count: int) -> bool:
        """A count line followed by that many lines that each name courses is their heading."""
        following = lines[index + 1:index + 1 + count]
        return len(following) == count and all(
            line.codes and line.choose is None and line.section == lines[index].section
            for line in following)

    for index, line in enumerate(lines):
        text = line.text or ""
        if line.section and _NOTES_SECTION.search(line.section):
            continue
        if line.choose is None and (_ASIDE_START.search(text) or _ASIDE_ANYWHERE.search(text)):
            continue
        named = [code for code in dict.fromkeys(line.codes) if exists(code)]
        ordered = [*[c for c in preferred if c in named], *[c for c in named if c not in preferred]]
        wanted = line.choose
        each = _EACH_OF.search(text)
        if each is not None:
            wanted = max(wanted or 0, _count(each.group(1)))
        if not named:
            if wanted is None:
                match = _SLOT_LINE.search(text)
                if match is not None:
                    wanted = _count(match.group(1))
                elif _levels(text) and _COURSE_WORD.search(text):
                    wanted = 1  # "400 Level ECON Elective"
            if (wanted and 1 <= wanted <= 12 and not text.rstrip().endswith(":")
                    and not introduces(index, wanted)):
                slots.append(_slot(line, wanted, home, subjects))
            continue
        if _EXCLUDING.search(text):
            # "Four electives (excluding Biology 120, 160, 190)": the named courses are
            # the ones that do not count.
            if wanted:
                slots.append(_slot(line, wanted, home, subjects, excluded=named))
            continue
        if _levels(text) and wanted:
            # "Three 300-level CS courses (one may be MATH 315 ...)": the named courses
            # may stand in for a slot; only ones the student did or asked about do.
            used = [code for code in ordered if code in preferred][:wanted]
            for code in used:
                take(code, line.position)
            if wanted - len(used) > 0:
                slots.append(_slot(line, wanted - len(used), home, subjects, excluded=named))
            continue
        if wanted is None:
            clauses = [part for part in re.split(r";", text) if part.strip()]
            routes = [_clause_routes(clause, exists) for clause in clauses]
            if any(routes):
                for clause, options in zip(clauses, routes):
                    if not options:
                        continue
                    if len(options) == 1 and len(options[0]) > 3 and _MENU.search(clause):
                        continue  # a menu of courses with no count, not a requirement
                    route = next((option for option in options
                                  if set(option) & set(preferred)), options[0])
                    for code in route:
                        take(code, line.position)
                continue
            # The text names no code its own reader can see; fall back to the line's.
            if _OR.search(text) and len(named) > 1:
                wanted = 1
            elif len(named) > 3 and _MENU.search(text):
                continue
            else:
                wanted = len(named)
        partners = _or_partners(text, named)
        already = sum(1 for code in ordered if code in origin)
        for code in ordered:
            if already >= wanted:
                break
            if code not in origin and not partners.get(code, set()) & set(origin):
                take(code, line.position)
                already += 1
        if already < wanted:
            slots.append(_slot(line, wanted - already, home, subjects))
    return ProgramPicks(tuple(codes), origin, tuple(slots), chosen,
                        tuple(name for name in tracks if name != chosen))


def slot_candidates(slot: Slot, codes: Iterable[str], taken: set[str]) -> list[str]:
    """Current courses that fit a subject-and-level slot, lowest number first.

    Research, honors and internship courses ("R" suffixes, 49x) are left out: they
    need a mentor or an application, so a plan cannot count on them.
    """
    if slot.subject is None:
        return []
    found = []
    for code in codes:
        match = _CODE_NUMBER.match(code)
        if match is None or match.group(1) != slot.subject or code in taken:
            continue
        number, suffix = int(match.group(2)), match.group(3)
        if not slot.min_level <= number <= slot.max_level or "R" in suffix:
            continue
        if code in slot.excluded or 490 <= number <= 499 or slot.lab != ("L" in suffix):
            continue
        found.append((number, code))
    return [code for _number, code in sorted(found)]


def slot_label(slot: Slot, index: int) -> str:
    """A placeholder name a student can read: the line's own words, numbered."""
    words = re.sub(r"\s+", " ", slot.text).strip()
    words = words if len(words) <= 60 else words[:57].rstrip() + "..."
    return f"[{words}] #{index}"


def longest_chain(prerequisites, courses: set[str]) -> list[str]:
    """The longest run of courses where each is a prerequisite of the next."""
    needs: dict[str, list[str]] = {}
    for course, prerequisite in prerequisites:
        if course in courses and prerequisite in courses:
            needs.setdefault(course, []).append(prerequisite)
    best: dict[str, list[str]] = {}

    def chain_to(course: str, seen: frozenset[str]) -> list[str]:
        if course not in best:
            longest: list[str] = []
            for prerequisite in sorted(needs.get(course, ())):
                if prerequisite not in seen:
                    found = chain_to(prerequisite, seen | {course})
                    if len(found) > len(longest):
                        longest = found
            best[course] = [*longest, course]
        return best[course]

    return max((chain_to(course, frozenset()) for course in sorted(courses)),
               key=len, default=[])


@dataclass(frozen=True)
class TermFit:
    asked_terms: int
    fits: bool
    # The fewest terms the courses need at this load, or None past MAX_PLAN_TERMS.
    minimum_terms: int | None
    chain: tuple[str, ...]
    packing: TermPacking
    seasons: tuple[str, ...]
    placeholders: tuple[str, ...]


def fit_terms(plan: SequencePlan, *, asked_terms: int, placeholders: Sequence[str] = (),
              credits: Mapping[str, float] | None = None,
              seasons: Mapping[str, frozenset[str]] | None = None,
              completed: Sequence[str] = (), max_credits: float = 16.0, max_courses: int = 5,
              first_season: str = "Fall", away: Sequence[int] = ()) -> TermFit:
    """Pack the plan into `asked_terms` terms, and find the fewest it needs.

    Placeholders join after every staged course, so they fill spare room without
    pushing a named course later; they carry no prerequisites because none are known.
    `away` lists 1-based terms the student spends away: they count toward the
    calendar, with no courses in them.
    """
    staged = {code for stage in plan.stages for code in stage}
    if placeholders:
        plan = replace(plan, stages=(*plan.stages, tuple(placeholders)))
    options = {"credits": credits, "seasons": seasons, "completed": completed,
               "max_credits": max_credits, "max_courses": max_courses,
               "first_season": first_season,
               "away": frozenset(term - 1 for term in away if term >= 1)}
    asked = pack_terms(plan, max_terms=max(1, asked_terms), **options)
    widest = pack_terms(plan, max_terms=MAX_PLAN_TERMS, **options)
    minimum = None if widest.unscheduled else len(widest.terms)
    cycle = ("Fall", "Spring") if first_season == "Fall" else ("Spring", "Fall")
    shown = asked if not asked.unscheduled else widest
    return TermFit(
        asked_terms=asked_terms,
        fits=not asked.unscheduled,
        minimum_terms=minimum,
        chain=tuple(longest_chain(plan.prerequisites, staged)),
        packing=shown,
        seasons=tuple(cycle[index % 2] for index in range(len(shown.terms))),
        placeholders=tuple(placeholders),
    )


def requirement_coverage(lines: Iterable[PlanLine], exists: Callable[[str], bool],
                         planned: Sequence[str], completed: Sequence[str] = (), *,
                         equivalents: Mapping[str, frozenset[str]] | None = None,
                         track: str | None = None, track_text: str = "") -> dict:
    """Which program lines a written-out plan (with the courses already taken) covers.

    The lines are read exactly as the term planner reads them (`program_picks`,
    preferring the plan's own courses for every choice), so a check and a plan
    never disagree about what a program asks for. A subject-and-level slot is
    covered by any planned course that fits it; a slot that names no subject is
    reported as unchecked rather than guessed.
    """
    lines = list(lines)
    eq = equivalents or {}
    have = list(dict.fromkeys([*completed, *planned]))

    def owned(code: str) -> str | None:
        names = {code, *eq.get(code, ())}
        return next((mine for mine in have if mine in names or names & set(eq.get(mine, ()))),
                    None)

    picks = program_picks(lines, exists, have, track=track, track_text=track_text)
    text_of = {line.position: line.text for line in lines}
    covered: dict[int, dict] = {}
    missing: dict[int, dict] = {}
    used: set[str] = set()
    for code in picks.codes:
        position = picks.lines.get(code, -1)
        mine = owned(code)
        if mine is not None:
            covered.setdefault(position, {"line": text_of.get(position, ""), "by": []})[
                "by"].append(mine)
            used.add(mine)
        else:
            missing.setdefault(position, {"line": text_of.get(position, ""), "needs": []})[
                "needs"].append(code)
    pool = [code for code in have if code not in used]
    open_slots, filled_slots, unchecked = [], [], []
    for slot in picks.slots:
        if slot.subject is None:
            unchecked.append({"line": slot.text, "count": slot.count})
            continue
        fits = slot_candidates(slot, pool, set())[:slot.count]
        pool = [code for code in pool if code not in fits]
        used.update(fits)
        if fits:
            filled_slots.append({"line": slot.text, "by": fits})
        if len(fits) < slot.count:
            open_slots.append({"line": slot.text, "open": slot.count - len(fits)})
    return {
        **({"track": picks.track, "other_tracks": list(picks.other_tracks)}
           if picks.track else {}),
        "verdict": "incomplete" if missing or open_slots else "covered",
        "covered": [*covered.values(), *filled_slots],
        "missing": [*missing.values(), *open_slots],
        "unchecked": unchecked,
        # Planned courses no line counted: prerequisites, general education, or a
        # line the reader could not tie to a course.
        "not_counted": [code for code in planned if code not in used],
        "positions": sorted({*covered, *missing, *(slot.position for slot in picks.slots)}),
    }
