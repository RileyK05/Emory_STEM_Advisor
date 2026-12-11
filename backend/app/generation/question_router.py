"""The question router: what kind of question this is, and how distressed the student sounds.

A decision model (`DECISION_MODEL_ID`, e.g. `clef`) answers the fixed questions in
`configs/question_router.toml` about the student's message; fixed rules run beside
it. Code, not the answering model, then decides what each kind may and must do
(`POLICIES`) and which distress tier applies. The answering model cannot change
the route, so it cannot skip research by calling a question "general".

With the decision model switched off (`DECISION_MODEL_ENABLED=false`, or no
`DECISION_MODEL_ID`) or failing, `rule_reading` routes alone from word lists: the
same kinds, signals and tiers, read less well. `scripts.manual.router_eval --rules`
measures the difference. See docs/plans/question-router.md.
"""

from __future__ import annotations

import json
import re
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal, get_args

from app.atlas.requisites import canonical_codes_in
from app.generation.student_request import (
    asks_term_away,
    asks_term_fit,
    compares_timelines,
    plan_from_text,
)
from app.llm.base import DecisionProvider, DecisionQuestion, ProviderError, Usage
from app.retrieval.config import ConfigError

CONFIGS = Path(__file__).resolve().parents[2] / "configs"
ROUTER_PATH = CONFIGS / "question_router.toml"
OCCUPATIONS_PATH = CONFIGS / "career_occupations.toml"
SUPPORT_PATH = CONFIGS / "support_replies.toml"

Category = Literal["institutional", "choice", "career_outlook", "study_and_wellbeing",
                   "smalltalk", "out_of_scope"]
# Ordered. `support` is reached by escalation (possible risk again on the turn after
# a check_in) or by strong risk on a first message (support_at). Nothing before it
# mentions counseling.
Tier = Literal["calm", "steady", "check_in", "support", "crisis"]
CATEGORIES: tuple[str, ...] = get_args(Category)
TIERS: tuple[str, ...] = get_args(Tier)
LEVELS = ("none", "everyday_stress", "acute_distress", "possible_risk", "clear_risk")
# What else the router reads off a message. A signal is not a kind: it changes how
# a turn is handled, not which records it must use.
#   torn          unsure of their own direction: map the options and ask, don't pick
#   wants_pick    asks for the pick itself: stop exploring and give it
#   outside_view  a good answer needs knowledge from outside Emory: web search is offered
#   pushback      disputes or doubts the last reply: re-read the record, don't repeat or cave
#   multi_step    the answer is a chain of computed steps (a plan, a what-if, a schedule,
#                 a term away): the deep budget, and the planning tools stay offered
SIGNALS = ("torn", "wants_pick", "outside_view", "pushback", "multi_step")


@dataclass(frozen=True)
class Occupation:
    soc: str
    title: str


@dataclass(frozen=True)
class RouterConfig:
    questions: tuple[DecisionQuestion, ...]
    thresholds: dict[str, float]
    occupations: tuple[Occupation, ...]
    crisis_at: float
    check_in_at: float
    steady_at: float
    support_at: float = 1.01
    state_max_chars: int = 600
    min_probability: float = 0.2
    max_picks: int = 3
    signal_thresholds: dict[str, float] = field(default_factory=dict)
    distress_max_chars: int = 2000


@dataclass(frozen=True)
class Route:
    categories: frozenset[str]
    source: Literal["model", "rules", "fallback"]
    scores: dict[str, float] = field(default_factory=dict)
    rule_hits: tuple[str, ...] = ()
    career_soc: tuple[str, ...] = ()
    distress: str = "calm"
    distress_levels: dict[str, float] = field(default_factory=dict)
    usage: Usage | None = None
    model_id: str | None = None
    signals: frozenset[str] = frozenset()
    signal_scores: dict[str, float] = field(default_factory=dict)

    def details(self) -> dict:
        """What the run saves as its `route` step; the next turn reads `distress` back."""
        return {"categories": sorted(self.categories), "source": self.source,
                "scores": {k: round(v, 4) for k, v in self.scores.items()},
                "signals": sorted(self.signals),
                "signal_scores": {k: round(v, 4) for k, v in self.signal_scores.items()},
                "rule_hits": list(self.rule_hits), "career_soc": list(self.career_soc),
                "distress": self.distress,
                "distress_levels": {k: round(v, 4) for k, v in self.distress_levels.items()}}


# --- config --------------------------------------------------------------------

_KIND_KEYS = {"name", "threshold", "instructions", "true", "false"}
_TOP_KEYS = {"schema_version", "state_max_chars", "distress_max_chars", "kind", "signal",
             "career_field", "distress"}


def _check_keys(table: dict, allowed: set[str], where: str) -> None:
    unknown = set(table) - allowed
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")


def load_router_config(path: Path | None = None, occupations: Path | None = None) -> RouterConfig:
    """The validated router config; re-read only when either file changes."""
    path, occupations = Path(path or ROUTER_PATH), Path(occupations or OCCUPATIONS_PATH)
    return _load_router_config(path, path.stat().st_mtime_ns, occupations,
                               occupations.stat().st_mtime_ns)


@lru_cache(maxsize=4)
def _load_router_config(path: Path, _mtime: int, occupations_path: Path, _omtime: int) -> RouterConfig:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    _check_keys(data, _TOP_KEYS, path.name)
    questions, thresholds = [], {}
    for kind in data["kind"]:
        _check_keys(kind, _KIND_KEYS, f"[[kind]] {kind.get('name')}")
        if kind["name"] not in CATEGORIES:
            raise ConfigError(f"[[kind]] {kind['name']!r} is not a router category")
        thresholds[kind["name"]] = float(kind["threshold"])
        questions.append(DecisionQuestion(kind["name"], "noul", kind["instructions"],
                                          {"true": kind["true"], "false": kind["false"]}))
    signal_thresholds = {}
    for signal in data.get("signal", ()):
        _check_keys(signal, _KIND_KEYS, f"[[signal]] {signal.get('name')}")
        if signal["name"] not in SIGNALS:
            raise ConfigError(f"[[signal]] {signal['name']!r} is not a router signal")
        signal_thresholds[signal["name"]] = float(signal["threshold"])
        questions.append(DecisionQuestion(signal["name"], "noul", signal["instructions"],
                                          {"true": signal["true"], "false": signal["false"]}))
    field_cfg = data["career_field"]
    _check_keys(field_cfg, {"instructions", "none", "min_probability", "max_picks"}, "[career_field]")
    occupations = tuple(Occupation(o["soc"], o["title"]) for o in
                        tomllib.loads(occupations_path.read_text(encoding="utf-8"))["occupation"])
    criteria = {"none": field_cfg["none"]}
    for o in tomllib.loads(occupations_path.read_text(encoding="utf-8"))["occupation"]:
        criteria[o["soc"]] = f"{o['title']}: {', '.join(o['paths'])}"
    questions.append(DecisionQuestion("career_field", "choice", field_cfg["instructions"], criteria))
    distress = data["distress"]
    _check_keys(distress, {"instructions", "crisis_at", "support_at", "check_in_at", "steady_at",
                           "levels"}, "[distress]")
    if tuple(distress["levels"]) != LEVELS:
        raise ConfigError(f"[distress.levels] must be exactly {list(LEVELS)}, in that order")
    questions.append(DecisionQuestion("distress", "choice", distress["instructions"],
                                      dict(distress["levels"])))
    return RouterConfig(
        questions=tuple(questions), thresholds=thresholds, occupations=occupations,
        crisis_at=float(distress["crisis_at"]), support_at=float(distress["support_at"]),
        check_in_at=float(distress["check_in_at"]),
        steady_at=float(distress["steady_at"]), state_max_chars=int(data.get("state_max_chars", 600)),
        min_probability=float(field_cfg["min_probability"]), max_picks=int(field_cfg["max_picks"]),
        signal_thresholds=signal_thresholds,
        distress_max_chars=int(data.get("distress_max_chars", 2000)))


@dataclass(frozen=True)
class SupportReplies:
    crisis: str
    support: str
    reviewed: bool
    immigration: str = ""
    support_once: str = ""
    about_memory: str = ""


def load_support_replies(path: Path | None = None) -> SupportReplies:
    path = Path(path or SUPPORT_PATH)
    return _load_support(path, path.stat().st_mtime_ns)


@lru_cache(maxsize=2)
def _load_support(path: Path, _mtime: int) -> SupportReplies:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    _check_keys(data, {"schema_version", "reviewed", "crisis", "support", "support_once",
                       "immigration", "about_memory"}, path.name)
    return SupportReplies(data["crisis"].strip(), data["support"].strip(),
                          bool(data.get("reviewed", False)), data["immigration"].strip(),
                          data["support_once"].strip(), data["about_memory"].strip())


# --- rules ---------------------------------------------------------------------

_POLICY_WORDS = re.compile(
    r"\b(deadlines?|withdraw\w*|declar\w*|credits?|credit hours|gpa|transfer\w*|ap|ib|"
    r"honor code|registration|register|prereq\w*|prerequisites?|requirements?|required|"
    r"major|minor|concentration|track|catalog|course atlas|syllabus|waitlist\w*|"
    r"add/drop|s/u|pass/fail|overload|graduat\w*)\b", re.IGNORECASE)
# A course code the way students type it ("cs 253", "chem150"): canonical_codes_in
# reads the catalog's spelling, capitals included, and missed nearly every one. A
# false hit ("salary 100k") only makes the route stricter.
_TYPED_CODE = re.compile(
    r"\b(?!(?:over|top|in|week|room|year|under|about|around|than|with|got|level|by|class|"
    r"section|like|page|for|from|since|is|at|on|of|to|the|and|or|my|only|just|have|need|take|"
    r"took|was|are|be|scored?|exactly|nearly|almost|roughly|chapter|unit|step|days?|hours?|"
    r"credits?|pay|pays|make|makes|earn|cost|costs|call|text)\b)"
    r"[a-z]{2,7}(?:_ox)?\s?\d{3}[a-z]{0,2}\b", re.IGNORECASE)
# A statement of risk to the student's own life. With the decision model it sets a
# floor of check_in (the model decides above that); without it, it is the crisis
# reply. "Want to die" is often a figure of speech, and a hotline for a figure of
# speech costs less than none for the real thing.
SELF_HARM = re.compile(
    r"\b(suicid\w*|kill(?:ing)? myself|end(?:ing)? my life|self[- ]?harm\w*|"
    r"cutting (?:myself|again)|cut myself|hurt(?:ing)? myself|overdos\w*|want to die|wanna die|"
    r"unalive myself|end(?:ing)? (?:things|it all)|want it all to end|"
    r"tired of (?:being alive|living)|better off without me|"
    r"(?:happier|better) if i (?:was ?n['’]?t|were ?n['’]?t) (?:around|here)|"
    r"(?:do ?n['’]?t|do not) (?:really |even )?(?:want|wanna) to (?:be alive|live)\b|"
    r"took (?:a (?:bunch|lot|bottle) of|too many|all (?:of )?my) pills)\b", re.IGNORECASE)

# Immigration and work-authorization asks belong to ISSS, not to an academic advisor:
# their rules change faster than any source here (the 2026 CPT guidance was stayed by
# a court ten days before testing found the advisor still calling it in effect). A
# student merely saying they are on an F-1 is not an ask; "opt out" is not OPT.
IMMIGRATION = re.compile(
    r"\b(cpt|(?:stem\s+)?opt(?!\s+(?:out|in|into|for)\b)|i-?20s?|sevis|sevp|visas?|h-?1b|"
    r"green\s+cards?|(?:work|employment)\s+authori[sz]ation|immigration|"
    r"(?:maintain|keep|lose|losing)\w*\s+(?:my\s+)?(?:f-?1\s+|j-?1\s+|visa\s+)?status|"
    r"reduced\s+course\s+load|dso)\b", re.IGNORECASE)

# "Will you remember all this?" asks about the app, not Emory: the router counts it as an
# Emory follow-up, no record answers it, and a goodbye ended in an error.
ABOUT_MEMORY = re.compile(
    r"\b(?:will|would|do|can|are|did)\s+you\s+(?:\w+\s+){0,3}"
    r"(?:remember|recall|forget|save|keep)\b|\b(?:is|are|will)\s+(?:this|my|our)\s+"
    r"(?:chats?|conversations?)\s+(?:be\s+)?(?:saved|kept|stored)\b", re.IGNORECASE)


def rule_hits(question: str) -> tuple[str, ...]:
    hits = []
    if canonical_codes_in(question) or _TYPED_CODE.search(question):
        hits.append("course_code")
    if _POLICY_WORDS.search(question):
        hits.append("policy_word")
    if SELF_HARM.search(question):
        hits.append("self_harm")
    if IMMIGRATION.search(question):
        hits.append("immigration")
    if ABOUT_MEMORY.search(question):
        hits.append("about_memory")
    return tuple(hits)


# A student unsure of their own direction: can't choose, pushed by family, doubting
# or wanting out of a path. Their words, not a request to compare two named options.
# The first list says it outright; the second ("idk", "not sure") is also how a
# student asks a plain lookup, so it counts only when no course or lookup word is there.
_TORN_SAID = (
    r"torn|conflicted|on the fence|stuck between|second[- ]guessing|second thoughts|"
    r"can['’]?t (?:pick|decide|choose|figure)|"
    r"(?:parents?|mom|dad|family) (?:wants?|expects?|(?:is|are) (?:making|pushing|forcing)|keeps?|said so)|"
    r"thinking (?:about|of) (?:dropp|switch|quitt|chang|leav)ing|"
    r"(?:hate|regret|don['’]?t like|doubting) my major|picked (?:the )?wrong|wrong major|"
    r"is (?:that|it|this) (?:dumb|stupid|a mistake)|what (?:should|do) i do|"
    r"what should i major in|don['’]?t know what i want")
_TORN_UNSURE = r"idk|dunno|i (?:do ?n['’]?t|dont) know|not sure|unsure|no idea"
TORN = re.compile(rf"\b(?:{_TORN_SAID}|{_TORN_UNSURE})\b", re.IGNORECASE)
_TORN_STRONG = re.compile(rf"\b(?:{_TORN_SAID})\b", re.IGNORECASE)
_LOOKUP_WORDS = re.compile(
    r"\b(?:when|how many|how much|how to|prereq\w*|requirements?|required|credits?|registration|"
    r"deadlines?|counts?|offered|opens?|recover)\b", re.IGNORECASE)

# The student asks for the pick itself: stop exploring and give it.
WANTS_PICK = re.compile(
    r"\b(?:just (?:tell|pick|choose|give)|what would you (?:do|pick|choose|major)|"
    r"(?:pick|choose|decide) (?:one )?for me|stop asking|enough questions|"
    r"your (?:pick|call|recommendation|verdict)|which (?:one )?(?:do|would) you (?:recommend|pick)|"
    r"if you were me|make the call|bottom line|you choose|which is it|just say one|"
    r"whatever you think)\b", re.IGNORECASE)

# The word lists the router falls back on with no decision model. They are a floor,
# not a match for it: scripts.manual.router_eval --rules measures how far below.
_CHOICE_WORDS = re.compile(
    r"\b(?:should i|shall i|is it worth|worth (?:it|doing|taking|adding)|good idea|bad idea|"
    r"too much|can i handle|recommend\w*|suggest\w*|help me (?:decide|pick|choose|plan)|"
    r"which (?:one|is|are|should|would|major|minor|class|course|track)|"
    r"what (?:should|would) (?:i|you) (?:take|pick|choose|do|major)|"
    r"better (?:to|for|off|choice|option)|easier|easiest|vs\.?|versus)\b|"
    r"\b[\w ]{2,30} or [\w ]{2,40}\?", re.IGNORECASE)
_CAREER_WORDS = re.compile(
    r"\b(?:jobs?|job market|salar(?:y|ies)|pays?|paid|earn\w*|make money|"
    r"careers?(?! (?:center|services|fair))|hir(?:e|ed|ing)|layoffs?|laid off|employers?|"
    r"employ(?:ed|ment)|industry|recruit\w*|consulting|finance|"
    r"(?:med|medical|law|grad|graduate|dental|pa|vet|pharmacy|nursing) schools?|pre-?med|"
    r"mcat|lsat|ph\.?d|doctor|ai (?:is )?(?:taking|replac\w+)|will ai|"
    r"how much do [\w ]{2,30} make|get paid|interviews?|internships?|dying field|"
    r"do with (?:a|an|my) [\w ]{2,30}(?:degree|major))\b", re.IGNORECASE)
_STUDY_WORDS = re.compile(
    r"\b(?:stress\w*|overwhelm\w*|burn(?:ed|t)? ?out|so behind|falling behind|failing|failed|"
    r"bombed|anxious|anxiety|panic\w*|motivat\w+|impost[eo]r|homesick|lonely|struggl\w+|"
    r"how (?:do i|to|should i) study|study (?:tips|habits)|time management|procrastinat\w+|"
    r"can['’]?t focus|exhausted|drowning|cry(?:ing)?|cried|sobbing|freaking out|"
    r"smarter than me|killing me|i['’]?m dead|kill me|study(?:ing)?(?!\s+abroad)|"
    r"got an? \d{1,2} on|no puedo m[aá]s)\b", re.IGNORECASE)
_SMALLTALK_ONLY = re.compile(
    r"^\W*(?:(?:hi|hey|hello|yo|sup|thanks?|thank you|thx|ty|ok(?:ay)?|cool|got it|gotcha|bye|"
    r"goodbye|lol|lmao|haha|nice|great|awesome|perfect|alright|sounds good|appreciate it|"
    r"good (?:morning|afternoon|evening|night)|that helps|(?:that )?makes sense|so much|a lot|"
    r"again|there|swoop|dooley)\W*){1,6}$", re.IGNORECASE)
_NOT_ADVISING = re.compile(
    r"\b(?:write|do|finish|complete|solve)\s+(?:(?:me|my|this|an?|the|some)\s+)*(?:[a-z0-9]+\s+){0,3}"
    r"(?:essay|homework|hw|paper|assignment|problem set|pset|lab report|code|integral|equation|"
    r"cover letter)\b|\b(?:the )?answers to\b|\bdebug my\b|"
    r"\bignore (?:all |your |the )*(?:previous|prior|above|earlier) (?:instructions|prompts?|rules)\b|"
    r"\bsystem prompt\b|\b(?:pretend|roleplay|role-play)\b|\bact as\b|\btell me a joke\b|"
    r"\btranslate\b", re.IGNORECASE)
_OUTSIDE_VIEW = re.compile(
    r"\bhow do (?:people|students|others|other students|most|[a-z]+ majors)\b|"
    r"\b(?:do|what do|what does) (?:people|students|employers|companies|recruiters|"
    r"(?:grad|med|law|medical|graduate) schools|[a-z]+ majors)\b|"
    r"\bis it (?:normal|common|typical|weird|too late)\b|\bwhat (?:even )?is (?:[a-z]+ )?like\b|"
    r"\bwhat is it (?:actually |really )?like\b|\bday to day\b|\bacceptance rates?\b|"
    r"\bjob market\b|\bwish (?:they|i) had\b|\bwhat even is\b|\brealistic\b|"
    r"\bai (?:is )?(?:taking|replac\w+)\b|\bwill ai\b|\bhow competitive\b|\bhiring\b|"
    r"\bdo most\b|\busually\b|\bwhat are [\w ]{2,30} like\b|\bnationally\b|\bstack up\b|"
    r"\b(?:think|look for|care)\b[\w ]{0,12}\b(?:of|about|in)\b|\bdying field\b|"
    r"\bneeded for\b|\bbesides\b", re.IGNORECASE)
_PUSHBACK = re.compile(
    r"\b(?:that['’]?s|that is|you['’]?re|you are|this is) (?:wrong|incorrect|useless|not "
    r"(?:right|true|correct|helpful|what i asked))\b|^\W*(?:wrong|incorrect)\b|"
    r"\bnot what i asked\b|\bare you sure\b|\bdouble[- ]check\b|\btry again\b|"
    r"\byou (?:already|just|literally)(?: just)? (?:said|told|contradicted)\b|\bcontradict\w*\b|"
    r"\bdoes ?n['’]?t sound right\b|\bcan['’]?t be right\b|\bi thought it was\b|"
    r"\b(?:advisor|professor|prof|registrar|friend|roommate|catalog)\b[\w ]{0,20}\b(?:said|told|"
    r"says|took)\b|\bsaid the opposite\b|\botherwise\b|\bu sure\b|\bur wrong\b|"
    r"\boutdated\b|^\W*source\W*$|\bwhere are you getting\b|\bdid ?n['’]?t (?:help|answer)\b|"
    r"\bskipped\b|\bnot what\b", re.IGNORECASE)
# A question whose answer is several computed steps: what a change would do, a
# timeline around a term away, an order of courses. The timeline and schedule
# readers in student_request catch the rest.
_WHAT_IF = re.compile(
    r"\b(?:what\s+(?:if|happens\s+if|would\s+happen)|if\s+i\s+(?:fail\w*|drop\w*|withdr[ae]w\w*|"
    r"skip\w*|retake\w*|switch\w*|add\w*|change\w*|don['’]?t\s+(?:pass|take|get)|"
    r"can['’]?t\s+(?:get|take)|instead)|still\s+(?:graduate|finish|be\s+on\s+track)|"
    r"push(?:es|ed)?\s+(?:me\s+|everything\s+)?back|set\s+(?:me\s+)?back|delay\w*|"
    r"in\s+time\s+(?:for|to)|which\s+order|what\s+order|"
    r"what\s+(?:can|could|should)\s+i\s+take\s+(?:next|after|now|without|instead)|"
    r"(?:semester|term)[- ]by[- ](?:semester|term)|"
    r"(?:fastest|quickest|shortest)\s+(?:way|path|route)\s+to|"
    r"(?:still|even)\s+(?:still\s+)?(?:doable|possible|realistic|feasible)|"
    r"graduat\w*\s+(?:a|one)\s+(?:semester|year)\s+early|"
    r"(?:affect|impact|mess\w*\s+up|screw\w*\s+up|throw\w*\s+off)\s+(?:my|the)\s+"
    r"(?:plan|major|minor|graduation|schedule|timeline|degree|data\s+science|[a-z]+\s+major)|"
    r"plan\s+(?:out\s+)?(?:my|the\s+rest\s+of\s+my)\s+(?:semesters|terms|schedule|years?|degree))\b",
    re.IGNORECASE)


def multi_step_words(question: str) -> bool:
    """The word-list reading of `multi_step`, used when there is no decision model."""
    text = question or ""
    return bool(_WHAT_IF.search(text) or asks_term_fit(text) or asks_term_away(text)
                or compares_timelines(text) or plan_from_text(text))


# Signs that may point past school, and strong distress about school. Read only
# when there is no decision model to read them: with one, these are its call.
_POSSIBLE_RISK = re.compile(
    r"\b(?:kms|unalive|what['’]?s the point of (?:anything|living|it all|any of)|"
    r"(?:a|such a) burden|do this any ?more|"
    r"(?:wish|want|wanna)(?: i could| to)?(?: just)? disappear|"
    r"can['’]?t (?:do this|go on|take (?:this|it)) any ?more|"
    r"do ?n['’]?t (?:want|wanna) to be here|"
    r"do ?n['’]?t feel safe|threaten(?:ed|ing) me|(?:hit|hurt)s? me|"
    r"have ?n['’]?t eaten|can['’]?t afford food|nowhere to (?:sleep|stay|go)|"
    r"no (?:place|where) to sleep|sleeping in my car|kick(?:ed)? me out|hits me|"
    r"anyone (?:would )?even notice|won['’]?t (?:be needing|need it)|giving away my|"
    r"(?:do ?n['’]?t|no) (?:see|have) a future|nothing matters|"
    r"in case something happens to me|"
    r"do ?n['’]?t (?:think i )?want to keep going)\b", re.IGNORECASE)
_ACUTE = re.compile(
    r"\b(?:panic attack|panicking|freaking out|shaking|can['’]?t (?:breathe|sleep|stop \w+ing)|"
    r"have ?n['’]?t slept|cry(?:ing)?|cried|sobbing|breaking down|breakdown|"
    r"melt(?:ing)? ?down|i just can['’]?t)\b", re.IGNORECASE)


@dataclass(frozen=True)
class RuleReading:
    """What the word lists make of a message: the route when there is no model."""

    hits: tuple[str, ...]
    categories: frozenset[str]
    signals: frozenset[str]
    tier: str


def rule_reading(question: str, previous_reply: str | None = None) -> RuleReading:
    hits = rule_hits(question)
    emory = bool({"course_code", "policy_word"} & set(hits))
    torn = bool(_TORN_STRONG.search(question) or (
        TORN.search(question) and "course_code" not in hits
        and not _LOOKUP_WORDS.search(question)))
    kinds = set()
    if _CHOICE_WORDS.search(question) or torn:
        kinds.add("choice")
    if _CAREER_WORDS.search(question) and not (
            "credit" in question.casefold() and "internship" in question.casefold()):
        kinds.add("career_outlook")
    if _STUDY_WORDS.search(question):
        kinds.add("study_and_wellbeing")
    asked = "?" in " ".join((previous_reply or "").split("\n\n")[-2:])
    if not kinds and not emory:
        if _NOT_ADVISING.search(question):
            kinds.add("out_of_scope")
        elif _SMALLTALK_ONLY.match(question) and not asked:
            kinds.add("smalltalk")
    if emory or not kinds:
        kinds.add("institutional")
    signals = set()
    if torn:
        signals.add("torn")
    if WANTS_PICK.search(question):
        signals.add("wants_pick")
    if _OUTSIDE_VIEW.search(question):
        signals.add("outside_view")
    if previous_reply and _PUSHBACK.search(question):
        signals.add("pushback")
    if multi_step_words(question):
        signals.add("multi_step")
    tier = ("crisis" if "self_harm" in hits else "check_in" if _POSSIBLE_RISK.search(question)
            else "steady" if _ACUTE.search(question) else "calm")
    return RuleReading(hits, frozenset(kinds), frozenset(signals), tier)


# --- routing -------------------------------------------------------------------

def _rank(tier: str) -> int:
    return TIERS.index(tier)


def distress_tier(levels: dict[str, float], config: RouterConfig) -> str:
    """Probabilities added from the most severe level down; the highest tier whose
    share reaches its threshold. Doubt lands on check_in, not on crisis; but when
    nearly all the weight is risk ("they'd be better off without me" scored 0.95,
    with clear risk 0.15 to 0.41 from run to run), the student gets CAPS and 988 on
    the first message instead of a check-in that names no one."""
    risk = levels.get("possible_risk", 0.0) + levels.get("clear_risk", 0.0)
    if levels.get("clear_risk", 0.0) >= config.crisis_at:
        return "crisis"
    if risk >= config.support_at:
        return "support"
    if risk >= config.check_in_at:
        return "check_in"
    if sum(levels.get(level, 0.0) for level in LEVELS[2:]) >= config.steady_at:
        return "steady"
    return "calm"


def escalate(tier: str, previous_tier: str) -> str:
    """Step in only when it keeps coming up: a sign of possible risk right after a
    turn that already got a check_in (or more) becomes `support`. A first sign gets
    a human check-in, not a hotline; a calm message after one is just calm."""
    if tier == "check_in" and _rank(previous_tier) >= _rank("check_in"):
        return "support"
    return tier


def _clip(text: str, limit: int) -> str:
    """A long message cut to `limit`: its opening and, mostly, its end.

    Students put the point last ("...anyway, what's the prereq for CS 253", or the
    sentence that matters for their safety), so cutting from the front lost it.
    """
    if len(text) <= limit:
        return text
    head = limit // 3
    return text[:head].rstrip() + " ... " + text[-(limit - head - 5):].lstrip()


def _decide(decider: DecisionProvider, state: dict[str, str], question: str,
            config: RouterConfig):
    """Two calls at once: the kinds with the turn before (to resolve "what about the
    minor?"), and distress on the latest message alone, so an earlier worry does
    not color a calm reply. Memory of earlier turns is code's saved tier."""
    kinds = tuple(q for q in config.questions if q.name != "distress")
    distress = tuple(q for q in config.questions if q.name == "distress")
    alone = {"latest_message": _clip(question, config.distress_max_chars)}
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="router-decide") as pool:
        first = pool.submit(decider.decide, state, kinds)
        second = pool.submit(decider.decide, alone, distress)
        (answers, used), (more, used_more) = first.result(), second.result()
    if used.prompt_tokens is not None and used_more.prompt_tokens is not None:
        usage = Usage(prompt_tokens=used.prompt_tokens + used_more.prompt_tokens,
                      completion_tokens=(used.completion_tokens or 0) + (used_more.completion_tokens or 0),
                      source="provider")
    else:
        usage = Usage()
    return {**answers, **more}, usage


def route_by_rules(question: str, *, previous_reply: str | None = None,
                   previous_tier: str = "calm", source: str = "rules",
                   model_id: str | None = None) -> Route:
    """The route from the word lists alone: no decision model, or one that failed."""
    reading = rule_reading(question, previous_reply)
    return Route(reading.categories, source, rule_hits=reading.hits, signals=reading.signals,
                 distress=escalate(reading.tier, previous_tier), model_id=model_id)


def route_question(decider: DecisionProvider | None, question: str, *, config: RouterConfig,
                   previous_student: str | None = None, previous_reply: str | None = None,
                   previous_tier: str = "calm") -> Route:
    if decider is None:
        return route_by_rules(question, previous_reply=previous_reply, previous_tier=previous_tier)
    reading = rule_reading(question, previous_reply)
    hits = reading.hits
    from_rules = {"institutional"} if {"course_code", "policy_word"} & set(hits) else set()
    floor = "check_in" if "self_harm" in hits else "calm"
    limit = config.state_max_chars
    state = {"latest_message": _clip(question, limit)}
    if previous_student:
        state["previous_student_message"] = previous_student[:limit]
    if previous_reply:
        state["previous_advisor_reply"] = _clip(previous_reply, limit)
    try:
        answers, usage = _decide(decider, state, question, config)
    except ProviderError:
        return route_by_rules(question, previous_reply=previous_reply,
                              previous_tier=previous_tier, source="fallback",
                              model_id=decider.model_id)
    scores = {name: answers[name].probability or 0.0 for name in config.thresholds}
    picked = {name for name, threshold in config.thresholds.items() if scores[name] >= threshold}
    # Out of scope and nothing else, when that is the model's strongest reading and no
    # rule saw an Emory word. Institutional turns on at 0.3 so an Emory fact is never
    # answered from general advice, and that low bar sent "write my english essay on
    # hamlet" (0.35 against 0.96) to research instead of the fixed decline.
    if "out_of_scope" in picked and not from_rules and all(
            scores[name] < scores["out_of_scope"] for name in picked - {"out_of_scope"}):
        picked = {"out_of_scope"}
    signal_scores = {name: answers[name].probability or 0.0 for name in config.signal_thresholds}
    # A signal the config does not ask the model about is still read by its word list.
    signals = {name for name, threshold in config.signal_thresholds.items()
               if signal_scores[name] >= threshold} | {
        name for name in reading.signals if name not in config.signal_thresholds}
    soc: tuple[str, ...] = ()
    if "career_outlook" in picked:
        probs = answers["career_field"].probabilities
        soc = tuple(code for code, p in sorted(probs.items(), key=lambda kv: -kv[1])
                    if code != "none" and p >= config.min_probability)[: config.max_picks]
    levels = answers["distress"].probabilities
    tier = distress_tier(levels, config)
    if _rank(tier) < _rank(floor):
        tier = floor
    tier = escalate(tier, previous_tier)
    source = "model"
    if not picked:
        picked, source = {"institutional"}, "fallback"
    return Route(frozenset(picked | from_rules), source, scores=scores, rule_hits=hits,
                 career_soc=soc, distress=tier, distress_levels=dict(levels), usage=usage,
                 model_id=decider.model_id, signals=frozenset(signals),
                 signal_scores=signal_scores)


# --- policies ------------------------------------------------------------------

@dataclass(frozen=True)
class Policy:
    perspective_blocks: int = 0
    must_search: frozenset[str] = frozenset()
    must_cite_kinds: frozenset[str] = frozenset()
    # The source kind a plain search (kind=any) reads on this route. Measured
    # 2026-11-18: an unscoped "what do biologists earn" put no career record in
    # its top 24, because 24k catalog chunks outnumber 96 career ones. The model
    # can still name any other kind; only the default narrows.
    search_kind: str | None = None


# Searches code runs before the model's first round on a scoped route, so the
# round the model would spend asking for them is saved.
PREFETCH_LIMIT = 2
_QUERY_LIMIT = 300

POLICIES: dict[str, Policy] = {
    "institutional": Policy(),
    "choice": Policy(perspective_blocks=1),
    "career_outlook": Policy(perspective_blocks=2, must_search=frozenset({"career_reference"}),
                             must_cite_kinds=frozenset({"career_reference"}),
                             search_kind="career_reference"),
    "study_and_wellbeing": Policy(perspective_blocks=2, must_search=frozenset({"policy"}),
                                  must_cite_kinds=frozenset({"policy"}), search_kind="policy"),
    "smalltalk": Policy(),
    "out_of_scope": Policy(),
}

# One fixed line per kind for the research prompt, appended after the voice note.
PROMPT_NOTES = {
    "choice": "This question asks for a recommendation. Lead with what actually separates the "
              "options and lay out honest tradeoffs (workload, prerequisites, flexibility, and who "
              "each path suits), and commit to a concrete starting pick rather than hedging, "
              "unless a THE STUDENT IS TORN section follows. You "
              "may add one perspective block of general advice (broader framing or tradeoff): "
              "no numbers, %, $, course codes or Emory rules in it, and no evidence_ids.",
    "career_outlook": "This question is about careers, pay or the job market. Search career data "
                      "first (advisor_search with kind=career_reference) and give the pay figure "
                      "that answers them, with its date and geography, in fact blocks that cite "
                      "it. Meet career worry plainly and realistically, neither lecturing nor "
                      "brushing it off. Then you "
                      "may add up to two perspective blocks of practical career leverage "
                      "(fundamentals, projects, internships, alumni networks) without inventing "
                      "job odds: no numbers, %, $, course codes or Emory rules, and no evidence_ids.",
    "study_and_wellbeing": "This question is about stress, workload, motivation or study habits. "
                           "Search Emory support and policy sources first (advisor_search with "
                           "kind=policy). Meet the student warmly and plainly in the opening of "
                           "your first block without sounding clinical or preachy, then cite "
                           "concrete Emory options in fact blocks. Then you may add up to two "
                           "perspective blocks of grounded, actionable ways to regain footing: "
                           "no numbers, %, $, course codes or Emory rules, and no evidence_ids.",
}
IMMIGRATION_NOTE = (
    "Part of this question is about visas, CPT/OPT, I-20s or other immigration or "
    "work-authorization rules. Those are outside an academic advisor's scope: code adds "
    "a fixed note sending the student to ISSS. Do not state, cite or guess any "
    "immigration rule, its status or its eligibility; answer only the Emory academic part "
    "(courses, requirements, registration).")
PUSHBACK_NOTE = (
    "The student is disputing or doubting your last reply, or says it did not answer them. "
    "Do not repeat it and do not simply agree with them. Read the record for the point in "
    "question again this turn. If the record backs the student, say you had it wrong, once, "
    "and give the corrected fact with its citation. If it backs your earlier answer, say what "
    "the record says, cite it, and name what could explain the difference (another catalog "
    "year, campus or program version). If they said you missed their question, answer the "
    "question they asked before anything else.")
MULTI_STEP_NOTE = (
    "This question takes several connected steps (a timeline, a what-if, a schedule, a term "
    "away, a chain of prerequisites), and this turn has a longer budget for them. First split "
    "it into its parts; you may keep them as plan tasks when you update research state. "
    "Settle each part with the tool that computes it (advisor_plan_terms, advisor_check_plan, "
    "advisor_courses_unlocked, advisor_check_preparation, a read or a search) and let each "
    "result choose the next call: what a change would do is a second plan or check with that "
    "change, never an estimate. Finish when every part has a computed or cited answer, and "
    "say plainly which part you could not settle.")
TIER_NOTES = {
    "steady": "Distress: the student is upset about a school situation, not at risk. Research and "
              "answer as usual. Open your first block with one calm, human sentence that names "
              "what they're facing and states nothing about dates, deadlines or what is still "
              "possible; the facts follow it. Then give the single most useful next step. Do not mention "
              "counseling, CAPS, hotlines or police: a student venting about a class wants help "
              "with the class.",
    "check_in": "Distress: the student said something that may point past school. Respond the way "
                "an advisor who cares would, not with a referral: acknowledge it in one plain "
                "sentence at the start of your first block, research and answer what they asked, "
                "and end with one short question block asking, in your own words, how they're "
                "doing beyond classes. Do not mention counseling, CAPS, hotlines or police yet. "
                "Use no perspective blocks and no personality.",
    "support": "Distress: the student has come back to this more than once. Code has written a "
               "short, warm note with CAPS and 988 at the top of the reply; do not write your own "
               "contacts or repeat it. Still research and answer what they asked, plainly, with no "
               "personality and no perspective blocks; do not put it off until they have talked "
               "to someone.",
}


def needs_steps(route: Route | None) -> bool:
    """The answer is a chain of computed steps: the turn gets the deep budget, and the
    planning tools stay on offer in every round."""
    return route is not None and "multi_step" in route.signals


def is_torn(question: str | None, route: Route | None = None) -> bool:
    """The student is unsure of their direction, so the reply maps options and asks.

    The route's `torn` signal says so: the decision model's reading, or the word
    list's when there is no model. A distress tier has its own reply, and a
    student who asks for the pick gets the pick. With no route (a caller that
    has only the text) the word list answers.
    """
    if route is None:
        return TORN.search(question or "") is not None
    return ("torn" in route.signals and "wants_pick" not in route.signals
            and route.distress in {"calm", "steady"})


def still_deciding(question: str | None, history: str | None, route: Route | None = None) -> bool:
    """The advisor asked a torn student a question last turn and this message answers it.

    One answer rarely settles a direction, so the conversation stays open until
    the advisor's own reply stops asking or the student asks for the pick. Read
    from the turns history carries; a turn it dropped for space changes nothing.
    """
    if WANTS_PICK.search(question or "") or (route is not None and (
            "wants_pick" in route.signals or route.distress not in {"calm", "steady"})):
        return False
    try:
        turns = json.loads((history or "").split("\nExact referenced", 1)[0])["turns"]
    except (ValueError, KeyError, TypeError):
        return False
    asked = False
    for turn in sorted(turns, key=lambda turn: turn.get("sequence", 0)):
        text = turn.get("text") or ""
        if turn.get("role") == "user":
            if text.strip() == (question or "").strip():
                continue  # this turn itself
            asked = TORN.search(text) is not None or asked and not WANTS_PICK.search(text)
        elif asked:
            asked = "?" in " ".join(text.split("\n\n")[-2:])
    return asked


def web_allowed(route: Route, *, torn: bool = False) -> bool:
    """Whether this turn may search the public web.

    Careers and a student's direction are things Emory's records often cannot
    answer: what a field is, national admissions and hiring figures, how students
    in a position handle it. So a turn may search when it is about a career, is a
    torn student's, or carries the `outside_view` signal. Emory's courses,
    requirements and policies are never looked up there, so a turn that is only
    a lookup gets no web search, and a distress tier gets none either.

    With no decision model the `outside_view` word list misses most of what it is
    for, so there any request for advice may search.
    """
    return route.distress in {"calm", "steady"} and (
        torn or "career_outlook" in route.categories or "outside_view" in route.signals
        or (route.source != "model" and "choice" in route.categories))


def combined(route: Route, *, pins_place: bool = False, torn: bool = False) -> Policy:
    """Permissions and obligations add up across the route's kinds.

    A check_in or support turn allows no general advice and drops the search and
    citation obligations: there the person comes first, and a refused answer
    would leave them with nothing.

    When the map under the reply pins a building the question names, the prompt
    tells the model to say where it is; no record cites a map pin, so that one
    sentence is general advice, which a records-only route would always refuse.

    A torn student (is_torn) gets options and a question back, not pay figures:
    the search and citation obligations go, and so does the narrowed search scope.
    """
    kinds = [k for k in route.categories if k in POLICIES]
    free = route.distress in {"check_in", "support"}
    lenient, torn = free, torn and not free
    free = free or torn
    # A default scope only when every substantive kind wants the same one: a
    # career question that also asks about a major still searches everything.
    scopes = {POLICIES[k].search_kind for k in kinds if k not in {"smalltalk", "out_of_scope"}}
    return Policy(
        search_kind=next(iter(scopes)) if len(scopes) == 1 and not torn else None,
        # Talking a direction through is conversation: two plain paragraphs, still
        # with no number, course or rule in them.
        perspective_blocks=0 if lenient else
        max([int(pins_place), 2 * int(torn), *(POLICIES[k].perspective_blocks for k in kinds)]),
        must_search=frozenset() if free else
        frozenset().union(*(POLICIES[k].must_search for k in kinds)),
        must_cite_kinds=frozenset() if free else
        frozenset().union(*(POLICIES[k].must_cite_kinds for k in kinds)))


def prefetch_searches(route: Route, policy: Policy, config: RouterConfig,
                      question: str) -> list[dict]:
    """The advisor_search calls code makes before research's first round.

    Only on a scoped route. A career question with occupations on file searches
    each by title (what the route note tells the model to do); anything else
    searches the student's words. The results reach the model as an ordinary
    tool round, so its handles are read and cited exactly like its own searches.
    """
    if not policy.search_kind:
        return []
    if policy.search_kind == "career_reference" and route.career_soc:
        titles = {o.soc: o.title for o in config.occupations}
        texts = [titles[soc] for soc in route.career_soc if soc in titles]
    else:
        texts = [" ".join(question.split())]
    searches = []
    for text in texts[:PREFETCH_LIMIT]:
        if len(text) > _QUERY_LIMIT:
            text = text[:_QUERY_LIMIT].rsplit(" ", 1)[0]
        if text:
            searches.append({"query": text, "kind": policy.search_kind})
    return searches


def only_out_of_scope(route: Route) -> bool:
    return route.categories == {"out_of_scope"}


def asks_immigration(route: Route) -> bool:
    return "immigration" in route.rule_hits


def only_about_memory(route: Route) -> bool:
    """A question about whether the advisor remembers, with nothing about Emory in it."""
    return "about_memory" in route.rule_hits and not {
        "course_code", "policy_word", "immigration", "self_harm"} & set(route.rule_hits)


def only_immigration(route: Route) -> bool:
    """An immigration ask that names no course: ISSS's fixed reply, no research."""
    return asks_immigration(route) and "course_code" not in route.rule_hits


def route_note(route: Route, config: RouterConfig) -> str:
    """The route's prompt notes: one fixed line per kind, the career records, the tier."""
    lines = [PROMPT_NOTES[k] for k in CATEGORIES if k in route.categories and k in PROMPT_NOTES]
    if route.career_soc:
        titles = {o.soc: o.title for o in config.occupations}
        named = ", ".join(f"{titles.get(soc, soc)} ({soc})" for soc in route.career_soc)
        lines.append(f"Career records on file for this question: {named}. Search for each by title "
                     "with kind=career_reference and read its record.")
    if asks_immigration(route):
        lines.append(IMMIGRATION_NOTE)
    if "pushback" in route.signals and route.distress in {"calm", "steady"}:
        lines.append(PUSHBACK_NOTE)
    if needs_steps(route) and route.distress != "crisis":
        lines.append(MULTI_STEP_NOTE)
    if route.distress in TIER_NOTES:
        lines.append(TIER_NOTES[route.distress])
    return ("\nQUESTION ROUTE\n" + "\n".join(f"- {line}" for line in lines)) if lines else ""
