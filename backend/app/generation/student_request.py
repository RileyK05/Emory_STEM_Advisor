"""What the student asked for, read from their own words: no model decides any of it.

The file kind and the template code fills, whether a plan was asked for and how
many terms, the credit and course caps per term, and the courses the student
says they finished. Research and the artifact pipeline both read requests here,
so they agree on what a request is (2026-11-20).
"""

from __future__ import annotations

import re

from app.atlas.records import normalize_code
from app.atlas.requisites import canonical_codes_in
from app.generation.artifact_templates import choose_template

_SHEET_ASK = re.compile(r"\b(?:spreadsheet|workbook|excel|csv|worksheet)\b", re.IGNORECASE)
_PAGE_ASK = re.compile(r"\b(?:web ?page|webpage|html|website|interactive)\b", re.IGNORECASE)


def asked_file_kind(text: str) -> str:
    """The file kind a request's words ask for: a sheet, a page, else a document."""
    text = text or ""
    return "workbook" if _SHEET_ASK.search(text) else "html" if _PAGE_ASK.search(text) else "document"


def asks_for_sheet_or_page(text: str) -> bool:
    return bool(_PAGE_ASK.search(text or "") or _SHEET_ASK.search(text or ""))


TERM_PLAN_REQUEST = re.compile(
    r"\b(?:plans?|planning|semesters?|four[- ]year|schedules?)\b", re.IGNORECASE)


CHECKLIST_REQUEST = re.compile(r"\bcheck[- ]?lists?\b", re.IGNORECASE)


# "What if I switched to the Math BS?", "how would my courses count toward Physics".
WHATIF_REQUEST = re.compile(
    r"\bwhat[- ]if\b"
    r"|\bswitch(?:ed|ing)?\b[^.?!]{0,40}\b(?:majors?|minors?|programs?|to)\b"
    r"|\bchang(?:e|ed|ing)\b[^.?!]{0,20}\b(?:majors?|minors?)\b"
    r"|\bhow (?:would|do|does|will|could) my (?:courses|classes|credits)\b[^.?!]{0,50}"
    r"\b(?:count|apply|fit)\b",
    re.IGNORECASE)


COMPARISON_REQUEST = re.compile(r"\bcompar(?:e|es|ed|ing|ison|isons)\b", re.IGNORECASE)


_ANECDOTE_CLAUSE = re.compile(
    r"\b(?:my\s+)?(?:friend|friends|roommate|roommates|brother|sister|cousin|classmate|peer)s?\s+"
    r"(?:took|take|taken|had|did|does|usually|recommend(?:s|ed)?)\b[^.!?\n;]{0,80}",
    re.IGNORECASE,
)


_FLOOR_PREFIX = re.compile(
    r"\b(?:at\s+least|minimum(?:\s+of)?|min(?:\s+of)?|more\s+than|no\s+fewer\s+than|"
    r"no\s+less\s+than|at\s+a\s+minimum|greater\s+than|over|above)\s*$",
    re.IGNORECASE,
)


_DEGREE_LABEL_YEARS = re.compile(
    r"\b(?:one|two|three|four|five|six|\d{1,2})[- ]years?\s+"
    r"(?:bs|ba|b\.s\.|b\.a\.|degree|degrees|program|programs|university|universities|"
    r"college|colleges|transfer|transfers|student|students|school|schools)\b",
    re.IGNORECASE,
)


_REMAINING_TERMS = re.compile(
    r"\b(?:(?:remaining|last|next|final)\s+"
    r"(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\d{1,2})"
    r"[- ]?(?:semesters?|terms?)|"
    r"(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\d{1,2})"
    r"[- ]?(?:semesters?|terms?)\s+(?:left|remaining))\b",
    re.IGNORECASE,
)


_REMAINING_YEARS = re.compile(
    r"\b(?:(?:remaining|last|next|final)\s+"
    r"(one|two|three|four|five|six|\d{1,2})[- ]?years?|"
    r"(one|two|three|four|five|six|\d{1,2})[- ]?years?\s+(?:left|remaining))\b",
    re.IGNORECASE,
)


_CREDIT_CAP_PATTERNS = (
    re.compile(r"\b(?:no more than|at most|maximum(?: of)?|max(?:imum)?|under|"
               r"fewer than|up to)\s+(\d{1,2})\s*(?:credits?|hours?)\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})[- ](?:credit|hour)s?\s*(?:cap|limit|maximum|max)\b",
               re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s*(?:credits?|hours?)\s*(?:per|a|each)\s*(?:term|semester)\b",
               re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s*(?:credits?|hours?)\s*(?:in any|in a|each)\s*(?:term|semester)\b",
               re.IGNORECASE),
    re.compile(r"\b(?:cap|limit)(?:\s+of)?\s*(\d{1,2})\s*(?:credits?|hours?)\b",
               re.IGNORECASE),
    # "if I take 18 credits": a term load, so only a full-time number counts.
    re.compile(r"\b(?:take|taking|carry|carrying|load\s+of)\s+(1[2-9]|2[0-4])\s*"
               r"(?:credits?|credit\s+hours|hours?)\b", re.IGNORECASE),
)

_FIRST_SEASON = re.compile(
    r"\b(?:start|starting|begin|beginning)\s+(?:in\s+|this\s+|next\s+)?(?:the\s+)?"
    r"(fall|spring)\b", re.IGNORECASE)


def requested_first_season(text: str) -> str | None:
    """The season a student says they start in ("if I start in the spring"), or None."""
    match = _FIRST_SEASON.search(text or "")
    return match.group(1).title() if match else None


_COURSE_CAP_PATTERNS = (
    re.compile(r"\b(?:no more than|at most|maximum(?: of)?|max(?:imum)?|under|"
               r"fewer than|up to)\s+(\d)\s*(?:courses?|classes?)\b", re.IGNORECASE),
    re.compile(r"\b(\d)\s*(?:courses?|classes?)\s*(?:per|a|each)\s*(?:term|semester)\b",
               re.IGNORECASE),
)


_TERM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
               "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}


_YEAR_TERMS = re.compile(
    r"\b(one|two|three|four|five|six|\d{1,2})[- ]years?\b", re.IGNORECASE)


_TERM_COUNT = re.compile(
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\d{1,2})"
    r"[- ](?:more\s+|remaining\s+|additional\s+|further\s+)?(?:semesters?|terms?)\b",
    re.IGNORECASE)


def requested_credit_cap(text: str) -> float:
    cleaned = _ANECDOTE_CLAUSE.sub(" ", text or "")
    for pattern in _CREDIT_CAP_PATTERNS:
        for match in pattern.finditer(cleaned):
            prefix = cleaned[max(0, match.start() - 32):match.start()]
            if _FLOOR_PREFIX.search(prefix):
                continue
            value = int(match.group(1))
            if 3 <= value <= 30:
                return float(value)
    return 16.0


def requested_course_cap(text: str) -> int:
    cleaned = _ANECDOTE_CLAUSE.sub(" ", text or "")
    for pattern in _COURSE_CAP_PATTERNS:
        for match in pattern.finditer(cleaned):
            prefix = cleaned[max(0, match.start() - 32):match.start()]
            if _FLOOR_PREFIX.search(prefix):
                continue
            value = int(match.group(1))
            if 1 <= value <= 8:
                return value
    return 5


def _parse_count(raw: str | None) -> int:
    if not raw:
        return 0
    word = raw.casefold()
    return _TERM_WORDS.get(word, 0) or (int(word) if word.isdigit() else 0)


_FEWER_THAN = re.compile(r"\b(?:less|fewer)\s+than\s+$|\bunder\s+$", re.IGNORECASE)


def _fewer(cleaned: str, match: re.Match) -> int:
    """1 when the count follows "less than"/"under": fewer than 4 semesters is 3 at most."""
    return int(bool(_FEWER_THAN.search(cleaned[max(0, match.start() - 16):match.start()])))


def requested_terms(text: str) -> int | None:
    cleaned = _DEGREE_LABEL_YEARS.sub(" ", text or "")
    rem_terms = _REMAINING_TERMS.search(cleaned)
    if rem_terms:
        count = _parse_count(rem_terms.group(1) or rem_terms.group(2))
        if 1 <= count <= 12:
            return count
    rem_years = _REMAINING_YEARS.search(cleaned)
    if rem_years:
        count = _parse_count(rem_years.group(1) or rem_years.group(2))
        if 1 <= count <= 6:
            return count * 2
    terms = _TERM_COUNT.search(cleaned)
    if terms:
        count = _parse_count(terms.group(1))
        if 1 <= count <= 12:
            return max(1, count - _fewer(cleaned, terms))
    years = _YEAR_TERMS.search(cleaned)
    if years:
        count = _parse_count(years.group(1))
        if 1 <= count <= 6:
            return max(1, count * 2 - _fewer(cleaned, years))
    return None


_HOW_LONG = re.compile(
    r"\bhow\s+(?:many|long)\b[^.?!]{0,40}\b(?:semesters?|terms?|years?|take)\b|"
    r"\bgraduat\w*\s+early\b|\bearly\s+graduation\b|"
    r"\b(?:faster|quicker|sooner|fastest|quickest|shortest)\b[^.?!]{0,60}"
    r"\b(?:ba|bs|major|minor|degree|program|route|path|finish|graduate)\b|"
    r"\b(?:ba|bs|major|minor|degree)\b[^.?!]{0,60}\b(?:faster|quicker|sooner|fastest|quickest)\b",
    re.IGNORECASE)
_COMPARE = re.compile(
    r"\b(?:faster|quicker|sooner|fastest|quickest|shortest|versus|vs\.?|compare|"
    r"which\s+(?:one|is|would|will))\b", re.IGNORECASE)


def compares_timelines(text: str) -> bool:
    """A question weighing programs' timelines against each other ("which is faster for
    me, the CS BA or the CS BS?"): each program is planned on its own, not together."""
    return asks_term_fit(text) and bool(_COMPARE.search(text or ""))
_FIT_CUE = re.compile(
    r"\b(?:can|could|possible|able|feasible|realistic|doable|enough|fit|manage|on\s+track|"
    r"early|how)\b", re.IGNORECASE)
_DONE_CUE = re.compile(
    r"\b(?:graduat\w*|finish\w*|complet\w*|done|fit|double[- ]major\w*|earn)\b", re.IGNORECASE)


def asks_term_fit(text: str) -> bool:
    """A question about whether a program fits in some number of terms, or how many it takes.

    "Can I graduate in fewer than four semesters with the Data Science BS?" asks for a
    term-by-term check; "make a four-semester plan" asks for a file and is not this.
    """
    text = text or ""
    if _HOW_LONG.search(text):
        return True
    return (requested_terms(text) is not None
            and bool(_DONE_CUE.search(text) and _FIT_CUE.search(text)))


# --- terms away ----------------------------------------------------------------
# "Can I study abroad junior spring and still graduate on time?" names a term by
# class year, so code needs the student's standing and the first planned term to
# place it. Plans count fall and spring terms from the next one (term 1).

_CLASS = r"freshman|first[- ]year|sophomore|junior|senior"
_CLASS_INDEX = {"freshman": 0, "first-year": 0, "first year": 0, "sophomore": 1, "junior": 2,
                "senior": 3}
_STANDING = re.compile(
    rf"\b(?:i\s*['’]?\s*m|i\s+am|as|currently)\s+(?:a\s+|an\s+)?(?P<rising>rising\s+)?"
    rf"(?:second[- ]semester\s+)?(?P<year>{_CLASS})\b", re.IGNORECASE)
_AWAY_CUE = re.compile(
    r"\b(?:stud(?:y|ying)\s+abroad|abroad|exchange\s+(?:program|semester|term)|"
    r"(?:semester|term)\s+(?:off|away|abroad)|take\s+(?:a|one|the)\s+(?:semester|term)\s+off|"
    r"gap\s+semester|leave\s+of\s+absence|co-?op|away\s+from\s+(?:emory|campus|school))\b",
    re.IGNORECASE)
_AWAY_WHEN = re.compile(
    rf"\b(?:(?P<s1>fall|spring)\s+(?:semester\s+)?(?:of\s+)?(?:my\s+)?(?P<y1>{_CLASS})"
    rf"(?:\s+year)?|(?:my\s+)?(?P<y2>{_CLASS})(?:\s+year)?\s+(?P<s2>fall|spring)"
    rf"|next\s+(?P<s3>fall|spring)|(?P<s4>fall|spring)\s+(?:of\s+)?(?P<cal>20\d{{2}}))\b",
    re.IGNORECASE)
_ON_TIME = re.compile(
    r"\b(?:on\s+time|on\s+schedule|on\s+track|with\s+my\s+class|in\s+four\s+years|"
    r"in\s+4\s+years|by\s+(?:the\s+end\s+of\s+)?(?:my\s+)?senior\s+(?:year|spring))\b",
    re.IGNORECASE)


def _class_index(label: str) -> int:
    return _CLASS_INDEX[" ".join(label.casefold().replace("-", " ").split())]


def first_planned_season(text: str, today) -> str:
    """The season of a plan's term 1: the one the student starts in, else the next term.

    Planning from August on plans from spring; before that, from fall.
    """
    return requested_first_season(text) or ("Spring" if today.month >= 8 else "Fall")


def _term1_calendar_year(first_season: str, today) -> int:
    if first_season == "Spring":
        return today.year if today.month == 1 else today.year + 1
    return today.year if today.month < 8 else today.year + 1


def class_standing(text: str) -> tuple[int, bool] | None:
    """The class year the student says they are in (0 first-year .. 3 senior), and
    whether they said "rising"."""
    match = _STANDING.search(text or "")
    if not match:
        return None
    return _class_index(match.group("year")), bool(match.group("rising"))


def _term1_class_year(text: str, first_season: str) -> int | None:
    """Which class year term 1 belongs to. A spring term is the current year's; the
    next fall is the following year's, unless the student said "rising"."""
    standing = class_standing(text)
    if standing is None:
        return None
    year, rising = standing
    return year if first_season == "Spring" or rising else min(3, year + 1)


def _academic_ordinal(class_year: int, season: str) -> int:
    return class_year * 2 + (1 if season == "Spring" else 0)


def away_terms_from_text(text: str, today) -> list[int]:
    """The plan terms (1 = the next term) a student says they will spend away.

    Only a term named near a word for being away counts ("study abroad junior
    spring", "a semester off next fall", "abroad in spring 2028"). A class-year term
    needs the student's standing; without it nothing is placed and the model asks.
    """
    text = text or ""
    first = first_planned_season(text, today)
    cues = [m.span() for m in _AWAY_CUE.finditer(text)]
    if not cues:
        return []
    found: list[int] = []
    for match in _AWAY_WHEN.finditer(text):
        start, end = match.span()
        if not any(start - 60 <= cue_end and cue_start <= end + 60
                   for cue_start, cue_end in cues):
            continue
        index = None
        if match.group("s3"):
            index = 1 if match.group("s3").title() == first else 2
        elif match.group("cal"):
            season = match.group("s4").title()
            year1 = _term1_calendar_year(first, today)
            target = int(match.group("cal")) * 2 + (0 if season == "Spring" else 1)
            index = target - (year1 * 2 + (0 if first == "Spring" else 1)) + 1
        else:
            season = (match.group("s1") or match.group("s2")).title()
            label = match.group("y1") or match.group("y2")
            year1 = _term1_class_year(text, first)
            if year1 is not None:
                index = (_academic_ordinal(_class_index(label), season)
                         - _academic_ordinal(year1, first) + 1)
        if index is not None and 1 <= index <= 12 and index not in found:
            found.append(index)
    return sorted(found)


def on_time_terms(text: str, today) -> int | None:
    """Terms left through senior spring, when the student asks about graduating on
    time and says what year they are in."""
    text = text or ""
    if not _ON_TIME.search(text):
        return None
    first = first_planned_season(text, today)
    year1 = _term1_class_year(text, first)
    if year1 is None:
        return None
    return max(1, _academic_ordinal(3, "Spring") - _academic_ordinal(year1, first) + 1)


def asks_term_away(text: str) -> bool:
    """A question about fitting a program around a term away from Emory."""
    text = text or ""
    return bool(_AWAY_CUE.search(text) and (
        _ON_TIME.search(text) or asks_term_fit(text)
        or (_DONE_CUE.search(text) and _FIT_CUE.search(text))))


# A term a student names in a schedule they wrote: "Fall 2027:", "spring semester",
# "semester 3", "2nd term", "next semester". "last fall" is a term already behind them.
_TERM_MARKER = re.compile(
    r"\b(?:(?P<season>fall|spring|summer|autumn)(?:\s+(?:semester|term))?"
    r"(?:\s*(?:of\s+)?'?(?:20)?\d{2}\b)?"
    r"|(?P<ordinal>first|second|third|fourth|fifth|sixth|seventh|eighth|next|"
    r"1st|2nd|3rd|4th|5th|6th|7th|8th)\s+(?:semester|term)"
    r"|(?:semester|term)\s+(?P<number>\d{1,2}))\b",
    re.IGNORECASE)
# "Fall: MATH 111", "**Term 1 (Fall):** ...", "Spring with MATH 210 and MATH 221".
_WRITTEN_LABEL = re.compile(r"[\s)*]*[:\u2013\u2014]|\s+(?:with|take|taking)\b",
                            re.IGNORECASE)
_PAST_TERM = re.compile(r"\b(?:last|past|previous|this\s+past)\s+$", re.IGNORECASE)
_PLAN_CUE = re.compile(
    r"\b(?:work|works|possible|feasible|ok(?:ay)?|fine|make\s+sense|valid|check|look|"
    r"good|right|plan(?:ning)?|schedule|will|would|can|could|does|is\s+(?:this|that|it))\b",
    re.IGNORECASE)


def plan_from_text(text: str, *, written: bool = False) -> list[tuple[str | None, list[str]]]:
    """A schedule the student wrote out, as (season or None, course codes) per term.

    "Fall: CS 170, MATH 111. Spring: CS 171 and MATH 112, does that work?" is two
    terms. Courses before the first named term, and under a past term ("last fall
    I took CS 170"), are not part of the plan. Empty unless the message names at
    least two terms with courses, or one term with two courses and asks about it.

    ``written`` reads a schedule laid out in a reply: only a term label followed by
    a colon or "with" ("Fall: MATH 111 and DATASCI 150.", "Spring with MATH 210")
    starts a term, and its courses end at the sentence, so prose that mentions
    "the spring" is not a schedule.
    """
    text = text or ""
    markers = [m for m in _TERM_MARKER.finditer(text)
               if not _PAST_TERM.search(text[max(0, m.start() - 16):m.start()])
               and (not written or _WRITTEN_LABEL.match(text[m.end():]))]
    past = [m for m in _TERM_MARKER.finditer(text) if m not in markers]
    terms: list[tuple[str | None, list[str]]] = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        end = min([end, *(m.start() for m in past if m.start() > marker.end())])
        if (written or len(markers) == 1) and (
                stop := re.search(r"[.?!](?:\s|$)|\n", text[marker.end():end])):
            # One term is a schedule only for the courses in its own sentence: in
            # "if I fail MATH 112 this spring, what slips? I've done CS 170 and
            # MATH 111" the courses after it are finished, not planned.
            end = marker.end() + stop.start()
        codes = list(dict.fromkeys(normalize_code(code) or code
                                   for code in canonical_codes_in(text[marker.end():end])))
        if not codes:
            continue
        season = marker.group("season")
        season = None if season is None else ("Fall" if season.lower() == "autumn"
                                             else season.title())
        terms.append((season, codes))
    if len(terms) >= 2 or (not written and terms and len(terms[0][1]) >= 2
                           and _PLAN_CUE.search(text)):
        return terms
    return []


def strict_term_limit(text: str) -> bool:
    """A student who says "finish in four semesters" set a hard limit; so did one who
    says these are their "last 3 semesters": there are no more to spill into."""
    return bool(re.search(
        r"\b(?:finish|complete|graduate)\b[^.?!]{0,25}\b(?:in|within)\b"
        r"[^.?!]{0,25}\b(?:semesters?|terms?|years?)\b"
        r"|\b(?:last|final|remaining|only)\s+(?:\w+\s+)?(?:semesters?|terms?)\b",
        text or "", re.IGNORECASE))


PREMED_RE = re.compile(
    r"\b(?:pre[- ]?med(?:ical)?|mcat|medical\s+school)\b",
    re.IGNORECASE,
)


NO_CHEM_RE = re.compile(
    r"\b(?:no|without|exclude|excluding|skip|drop|avoid)\s+(?:any\s+)?chem(?:istry)?\b",
    re.IGNORECASE,
)


_PREMED_SPINE = (
    "BIOL 141", "BIOL 141L", "BIOL 142", "BIOL 142L",
    "CHEM 150", "CHEM 150L", "CHEM 202", "CHEM 202L",
    "CHEM 203", "CHEM 203L", "CHEM 204", "CHEM 204L",
    "PHYS 141", "PHYS 142",
)


_COMPLETED_CUE_RE = re.compile(
    r"(?:(?:already|i(?:['’]?ve| have)?|we(?:['’]?ve| have)?|student(?:\s+has)?)\s+)?"
    r"(?:completed|took|taken|finished|passed|did|earned\s+(?:ap|ib|transfer)?\s*credit\s+(?:for|in)|"
    r"have\s+(?:ap\s+|ib\s+|transfer\s+)?credit\s+(?:for|in)|"
    r"have\s+(?:already\s+)?(?:completed|taken|finished|passed|done)|"
    # Students skip the apostrophe: "ive done CHEM 150".
    r"(?:already|i(?:['’]?ve| have)|we(?:['’]?ve| have))\s+done(?:\s+with)?|"
    r"done\s+with|ap\s+(?:credit\s+)?(?:for|in)|exempt(?:ed)?\s+from|placed\s+out\s+of|"
    r"completed\s+equivalent\s+of)\b(?P<span>[^.!?\n]+)",
    re.IGNORECASE,
)


_WITH_DONE_RE = re.compile(
    r"\bwith\s+(?P<span>[^.!?\n]{1,100}?)\s+(?:done|completed|finished|taken|out\s+of\s+the\s+way)\b",
    re.IGNORECASE,
)


# "finish the CS BS in 3 semesters after CS 170, CS 171 and MATH 111": the courses a
# timeline starts from are done. A bare "after" ("take CS 253 after CS 171") is not.
_TIMELINE_AFTER_RE = re.compile(
    r"\b(?:semesters?|terms?|years?)\s+after\s+(?:taking\s+|finishing\s+|completing\s+)?"
    r"(?P<span>[^.!?\n;]{1,100})", re.IGNORECASE)
_HAVE_AP_RE = re.compile(
    r"\b(?:have|with|got)\s+(?:ap|ib)\s+(?P<span>[^.!?\n]{1,60})",
    re.IGNORECASE,
)


_PLAN_STOP_RE = re.compile(
    r"\b(?:plan|build|make|create|design|schedule|what\s+should|which|how|"
    r"need\s+to\s+take|remaining|"
    # A question to the advisor ends the report: "took CHEM 150, can i take CHEM 202".
    r"(?:can|could|may|should|do|am)\s+i|is\s+there|are\s+there|what|when|where|why|whether)\b",
    re.IGNORECASE,
)


_NEG_BEFORE_CUE_RE = re.compile(
    r"(?:\b(?:not|never|no|without|neither|nor|haven['’]?t|hasn['’]?t|didn['’]?t|"
    r"hadn['’]?t|don['’]?t|won['’]?t)\s+(?:already\s+|yet\s+)?)$",
    re.IGNORECASE,
)


_NEG_STOP_RE = re.compile(
    r"\b(?:not|never|haven['’]?t|hasn['’]?t|didn['’]?t|need(?:s)?|still|"
    r"plan(?:s|ning)?\s+(?:to|on)|without|will|won['’]?t|['’]ll|want(?:s|ed)?|"
    r"would\s+like|hope|going\s+to|gonna|intend(?:s|ing)?|next|later|then|"
    r"upcoming|future|currently|enrolled|registered|signed\s+up|"
    # What the student is in now is not finished: "and im in CHEM 203 now".
    r"i['’]?m\s+(?:in|taking)|taking|right\s+now|rn|this\s+(?:semester|term))\b",
    re.IGNORECASE,
)


_TITLE_COURSE_ALIASES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"\bintro(?:ductory)?\s+psych(?:ology)?\b", re.IGNORECASE),
     ("PSYC 110", "PSYC 111")),
    (re.compile(r"\bgen(?:eral)?\s+chem(?:istry)?\s*(?:ii|2)\b", re.IGNORECASE),
     ("CHEM 202", "CHEM 142")),
    (re.compile(r"\bgen(?:eral)?\s+chem(?:istry)?(?:\s*(?:i|1))?\b", re.IGNORECASE),
     ("CHEM 150", "CHEM 141")),
    (re.compile(r"\borg(?:anic|o)\s*(?:chem(?:istry)?\s*)?(?:ii|2)\b", re.IGNORECASE),
     ("CHEM 204", "CHEM 222")),
    (re.compile(r"\borg(?:anic|o)\s*(?:chem(?:istry)?\s*)?(?:i|1)\b", re.IGNORECASE),
     ("CHEM 203", "CHEM 221")),
    (re.compile(r"\bcalc(?:ulus)?\s*(?:iii|3)|multivariable(?:\s+calc(?:ulus)?)?\b",
                re.IGNORECASE),
     ("MATH 211",)),
    (re.compile(r"\b(?:calc(?:ulus)?\s*(?:ii|2|bc)|ap\s+calc(?:ulus)?\s+bc)\b", re.IGNORECASE),
     ("MATH 112",)),
    (re.compile(r"\b(?:calc(?:ulus)?\s*(?:i|1|ab)|ap\s+calc(?:ulus)?\s+ab)\b", re.IGNORECASE),
     ("MATH 111",)),
    (re.compile(r"\blinear\s+algebra\b", re.IGNORECASE),
     ("MATH 221",)),
    (re.compile(r"\bintro(?:ductory)?\s+bio(?:logy)?\b|\bgen(?:eral)?\s+bio(?:logy)?\s*(?:i|1)?\b|\bap\s+bio(?:logy)?\b",
                re.IGNORECASE),
     ("BIOL 141",)),
    (re.compile(r"\bintro(?:ductory)?\s+cs\b|\bap\s+cs(?:\s*a)?\b", re.IGNORECASE),
     ("CS 170",)),
)


def premed_courses(course_exists, campus_equivalents) -> list[str]:
    out: list[str] = []
    for code in _PREMED_SPINE:
        resolved = code if course_exists(code) else next(
            (alt for alt in sorted(campus_equivalents.get(code, ())) if course_exists(alt)),
            None,
        )
        if resolved and resolved not in out:
            out.append(resolved)
    return out


def _completed_spans(text: str) -> list[str]:
    """The parts of a message where the student says what they finished."""
    spans: list[str] = []
    source_text = text or ""
    for regex in (_COMPLETED_CUE_RE, _WITH_DONE_RE, _HAVE_AP_RE, _TIMELINE_AFTER_RE):
        for match in regex.finditer(source_text):
            prefix = re.split(r"[.!?\n;]", source_text[max(0, match.start() - 28):match.start()])[-1]
            if _NEG_BEFORE_CUE_RE.search(prefix):
                continue
            span = match.group("span")
            if regex is _COMPLETED_CUE_RE:
                if match.group(0).split()[0].lower() == "did" and re.match(
                        r"^\s*(?:not|n['’]t)\b", span, re.IGNORECASE):
                    continue
                stops = [s.start() for pattern in (_PLAN_STOP_RE, _NEG_STOP_RE)
                         if (s := pattern.search(span)) is not None]
                if stops:
                    span = span[:min(stops)]
            elif regex is _WITH_DONE_RE and re.search(
                    r"\b(?:not|never|no|without|yet)\s*$", span, re.IGNORECASE):
                continue
            spans.append(span)
    return spans


# Another school, by a word that says so ("GSU", "community college", "transfer")...
_OTHER_SCHOOL_WORDS = re.compile(
    r"\b(?:gsu|georgia\s+state|georgia\s+tech|kennesaw|community\s+college|"
    r"(?:another|other)\s+(?:school|college|university)|transfer(?:red|ring|s)?|transient|"
    r"dual\s+enrollment|high\s+school)\b", re.IGNORECASE)
# ...or by its capitalized name: "at Kennesaw State University", "from Clayton State".
_NAMED_SCHOOL = re.compile(
    r"\b(?:at|from)\s+(?:[A-Z][a-z]+\s+)+(?:University|College|State|Tech)\b")


def names_other_school(text: str) -> bool:
    """The student talks about a course from another school, whose codes Emory's Atlas
    does not carry: "I took CHEM 1212 at Georgia State" is not an Emory code."""
    return bool(_OTHER_SCHOOL_WORDS.search(text or "") or _NAMED_SCHOOL.search(text or ""))


def completed_codes_written(text: str) -> list[str]:
    """Every course code the student says they finished, whether or not it is a current
    course: a retired code on a transcript is a report, not a question about it."""
    found: list[str] = []
    for span in _completed_spans(text):
        for code in canonical_codes_in(span):
            canonical = normalize_code(code) or code
            if canonical not in found:
                found.append(canonical)
    return found


def completed_from_text(
    text: str,
    known_courses: set[str],
    campus_equivalents: dict[str, frozenset[str]],
) -> list[str]:
    found: list[str] = []
    for span in _completed_spans(text):
        for code in canonical_codes_in(span):
            canonical = normalize_code(code) or code
            if canonical in known_courses and canonical not in found:
                found.append(canonical)
                continue
            for alt in sorted(campus_equivalents.get(canonical, ())):
                if alt in known_courses and alt not in found:
                    found.append(alt)
                    break
        for pattern, candidates in _TITLE_COURSE_ALIASES:
            if not pattern.search(span):
                continue
            resolved = next((c for c in candidates if c in known_courses), None)
            if resolved is None:
                for c in candidates:
                    resolved = next(
                        (alt for alt in sorted(campus_equivalents.get(c, ()))
                         if alt in known_courses),
                        None,
                    )
                    if resolved:
                        break
            if resolved and resolved not in found:
                found.append(resolved)
    return found


def code_built_template(kind: str, request_text: str) -> str | None:
    """The template code fills for a grounded request of this kind, if any.

    The choice the pipeline makes when it starts (plan, then what-if, then the
    templates). Research reads it to know the file comes from program records,
    so the turn before it need not research the program (2026-11-20).
    """
    text = request_text or ""
    if (kind in {"document", "workbook"} and not CHECKLIST_REQUEST.search(text)
            and TERM_PLAN_REQUEST.search(text)):
        return "plan"
    if kind == "document" and WHATIF_REQUEST.search(text):
        return None
    template = choose_template(kind, text)
    return builder_for(kind, template.id if template else None)


def builder_for(kind: str, template_id: str | None) -> str | None:
    """Which code-built template fills this request, if any."""
    if kind == "workbook":
        return "tracker" if template_id == "tracker" else None
    if template_id in {"checklist", "comparison"}:
        return template_id
    # A guide, report or page about a program; a narrower question about one
    # ("describe its degree") is still written from the slots.
    return "overview" if template_id in {"report", "page"} else None
