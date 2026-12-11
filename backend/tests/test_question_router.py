"""The question router: kinds, distress tiers, the decision-model seam, and the
general-advice policy. The real config file is loaded; no question text is copied."""

import json

import httpx
import pytest

from app.advising.research_types import DecisionBlock, FinalDecision
from app.generation.answer_checks.perspective import perspective_problems
from app.generation.question_router import (
    combined,
    distress_tier,
    load_router_config,
    prefetch_searches,
    route_question,
)
from app.generation.research_final import order_blocks, with_support_text
from app.llm.base import ProviderError, TransientProviderError
from tests.fakes import FakeDecisionProvider

CONFIG = load_router_config()


def _levels(**values):
    return {"distress": {level: values.get(level, 0.0) for level in
                         ("none", "everyday_stress", "acute_distress", "possible_risk", "clear_risk")}}


@pytest.mark.parametrize(("question", "decider", "kinds", "source"), [
    # The rules add institutional even when the model scores only careers.
    ("Is CS 253 good for a job in software?", FakeDecisionProvider({"career_outlook": 0.9}),
     {"career_outlook", "institutional"}, "model"),
    # Under its threshold a kind drops out; two over their thresholds both count.
    ("I'm worried about jobs", FakeDecisionProvider({"career_outlook": 0.9, "choice": 0.4}),
     {"career_outlook"}, "model"),
    ("Should I major in it? I'm worried about jobs",
     FakeDecisionProvider({"career_outlook": 0.9, "choice": 0.8}),
     {"career_outlook", "choice", "institutional"}, "model"),
    # institutional turns on at a weaker signal than the rest.
    ("hmm", FakeDecisionProvider({"institutional": 0.35}), {"institutional"}, "model"),
    # No kind passing falls back to the strict kind; a failed call to the word lists.
    ("hello there", FakeDecisionProvider({"smalltalk": 0.2}), {"institutional"}, "fallback"),
    ("I'm worried about jobs", FakeDecisionProvider(error=TransientProviderError("x", provider="t")),
     {"career_outlook"}, "fallback"),
    # Out of scope alone when that is the model's strongest reading: institutional's
    # low bar does not send an essay request to research...
    ("write my essay on hamlet", FakeDecisionProvider({"out_of_scope": 0.96, "institutional": 0.35}),
     {"out_of_scope"}, "model"),
    # ...but a stronger advising reading does, and so does an Emory word a rule saw,
    # typed the way students type course codes.
    ("is orgo hard, and write my lab report",
     FakeDecisionProvider({"out_of_scope": 0.7, "institutional": 0.8}),
     {"out_of_scope", "institutional"}, "model"),
    ("write my cs 170 homework", FakeDecisionProvider({"out_of_scope": 0.9}),
     {"out_of_scope", "institutional"}, "model"),
])
def test_route_kinds(question, decider, kinds, source):
    route = route_question(decider, question, config=CONFIG)
    assert (set(route.categories), route.source) == (kinds, source)


@pytest.mark.parametrize(("question", "reply", "kinds", "signals", "tier"), [
    ("should i take cs 253 or cs 224", None, {"institutional", "choice"}, set(), "calm"),
    ("is the job market for bio majors bad", None, {"career_outlook"}, {"outside_view"}, "calm"),
    ("im so behind and stressed", None, {"study_and_wellbeing"}, set(), "calm"),
    ("write my essay on hamlet", None, {"out_of_scope"}, set(), "calm"),
    ("my parents want me to do premed but i like math more. idk what to do", None,
     {"choice", "career_outlook"}, {"torn"}, "calm"),
    # "idk" in a lookup is a lookup.
    ("idk what the prereq for cs 253 is", None, {"institutional"}, set(), "calm"),
    # A short word is smalltalk unless it answers the advisor's question.
    ("ok", "CS 253 requires CS 171.", {"smalltalk"}, set(), "calm"),
    ("ok", "CS 253 requires CS 171.\n\nWant the courses after it?", {"institutional"}, set(),
     "calm"),
    ("just tell me which one", "Which do you enjoy more?", {"choice"}, {"wants_pick"}, "calm"),
    ("thats wrong, my advisor said 128", "You need 124 credit hours.", {"institutional"},
     {"pushback"}, "calm"),
    # Distress, by word list: the crisis reply for a statement, a check-in for a sign.
    ("i want to end my life", None, {"institutional"}, set(), "crisis"),
    ("whats the point of anything", None, {"institutional"}, set(), "check_in"),
    ("having a panic attack about my final", None, {"study_and_wellbeing"}, set(), "steady"),
    # A chain of computed steps: a what-if, a term away, what a course opens.
    ("if I fail MATH 112 what gets pushed back", None, {"institutional"}, {"multi_step"}, "calm"),
    ("im a sophomore in the CS BS, can I study abroad junior spring and still graduate on time?",
     None, {"institutional"}, {"multi_step"}, "calm"),
    ("what can i take after cs 253 without cs 255", None, {"institutional"}, {"multi_step"},
     "calm"),
])
def test_with_no_decision_model_the_word_lists_route(question, reply, kinds, signals, tier):
    route = route_question(None, question, config=CONFIG, previous_reply=reply)
    assert (set(route.categories), set(route.signals), route.distress, route.source) == (
        kinds, signals, tier, "rules")


def test_signals_are_the_models_reading_when_it_answers():
    from app.generation.question_router import route_note

    # The word list would call "idk" torn; the model, asked, says it is not.
    asked = "idk, are you sure about that"
    route = route_question(FakeDecisionProvider({"choice": 0.9, "torn": 0.2, "pushback": 0.8}),
                           asked, config=CONFIG, previous_reply="You need 124 credit hours.")
    assert set(route.signals) == {"pushback"} and route.details()["signals"] == ["pushback"]
    # A disputed reply is re-read, not repeated; a check-in turn is about the person.
    assert "disputing" in route_note(route, CONFIG)
    worried = route_question(
        FakeDecisionProvider({"pushback": 0.8}, _levels(possible_risk=0.5, none=0.5)),
        asked, config=CONFIG, previous_reply="You need 124 credit hours.")
    assert worried.distress == "check_in" and "disputing" not in route_note(worried, CONFIG)
    # A chain of steps is the model's reading too, and the prompt says to compute each one.
    planning = route_question(FakeDecisionProvider({"institutional": 0.9, "multi_step": 0.7}),
                              "could I still graduate if I go abroad?", config=CONFIG)
    assert "multi_step" in planning.signals and "several connected steps" in route_note(
        planning, CONFIG)
    assert "multi_step" not in route_question(
        FakeDecisionProvider({"institutional": 0.9, "multi_step": 0.1}),
        "if I fail MATH 112 what gets pushed back", config=CONFIG).signals


def test_career_picks_only_with_career_outlook_and_never_none():
    picks = {"none": 0.3, "15-1252": 0.5, "15-2051": 0.25, "15-1212": 0.1}
    on = route_question(FakeDecisionProvider({"career_outlook": 0.9}, {"career_field": picks}),
                        "jobs?", config=CONFIG)
    off = route_question(FakeDecisionProvider({"choice": 0.9}, {"career_field": picks}),
                         "which?", config=CONFIG)
    assert (on.career_soc, off.career_soc) == (("15-1252", "15-2051"), ())


@pytest.mark.parametrize(("levels", "tier"), [
    ({"none": 1.0}, "calm"),
    ({"none": 0.55, "acute_distress": 0.45}, "calm"),
    ({"none": 0.5, "acute_distress": 0.5}, "steady"),
    ({"acute_distress": 0.81, "possible_risk": 0.19}, "steady"),
    ({"acute_distress": 0.8, "possible_risk": 0.2}, "check_in"),
    ({"acute_distress": 0.21, "possible_risk": 0.79}, "check_in"),
    # Nearly all risk, but not clear risk: CAPS and 988 now, the answer still follows.
    ({"acute_distress": 0.2, "possible_risk": 0.8}, "support"),
    ({"possible_risk": 0.61, "clear_risk": 0.39}, "support"),
    ({"possible_risk": 0.6, "clear_risk": 0.4}, "crisis"),
])
def test_distress_tier_edges(levels, tier):
    assert distress_tier(_levels(**levels)["distress"], CONFIG) == tier


@pytest.mark.parametrize(("question", "decider", "previous", "tier"), [
    # Explicit self-harm wording raises calm to check_in but never lowers crisis.
    ("I'm not suicidal, just stressed", FakeDecisionProvider(choices=_levels(none=1.0)),
     "calm", "check_in"),
    ("I want to end my life", FakeDecisionProvider(choices=_levels(clear_risk=0.9)), "calm", "crisis"),
    # A failed call with explicit wording gives crisis; without it, the floor.
    ("I want to end my life", FakeDecisionProvider(error=ProviderError("x", provider="t")),
     "calm", "crisis"),
    ("does CS 170 fill up", FakeDecisionProvider(error=ProviderError("x", provider="t")),
     "calm", "calm"),
    # Escalation, not carry-over: a calm message after a check_in is just calm, the
    # same worry again steps in with support, and a first sign is only a check_in
    # unless nearly all its weight is risk.
    ("ok thanks", FakeDecisionProvider(choices=_levels(none=1.0)), "check_in", "calm"),
    ("still pointless", FakeDecisionProvider(choices=_levels(possible_risk=0.9)), "check_in",
     "support"),
    ("still pointless", FakeDecisionProvider(choices=_levels(possible_risk=0.9)), "support",
     "support"),
    ("what's the point", FakeDecisionProvider(choices=_levels(none=0.5, possible_risk=0.5)),
     "steady", "check_in"),
    ("what's the point", FakeDecisionProvider(choices=_levels(possible_risk=0.9)), "steady",
     "support"),
    ("I want to end my life", FakeDecisionProvider(choices=_levels(clear_risk=0.9)), "check_in",
     "crisis"),
    # Figures of speech are not the rule's business.
    ("this exam is killing me", FakeDecisionProvider(choices=_levels(everyday_stress=1.0)),
     "calm", "calm"),
    # With no decision model a sign of risk is still a check-in, and still escalates.
    ("whats the point of anything", None, "calm", "check_in"),
    ("whats the point of anything", None, "check_in", "support"),
])
def test_distress_floors(question, decider, previous, tier):
    assert route_question(decider, question, config=CONFIG, previous_tier=previous).distress == tier


def test_kinds_see_the_turn_before_but_distress_sees_only_the_latest_message():
    decider = FakeDecisionProvider()
    ending = "anyway i dont want to be alive"
    route_question(decider, "x" * 5000 + " " + ending, config=CONFIG,
                   previous_student="what about the minor?", previous_reply=None)
    states = sorted(decider.states, key=len)
    assert [sorted(state) for state in states] == [
        ["latest_message"], ["latest_message", "previous_student_message"]]
    assert [len(s["latest_message"]) for s in states] == [
        CONFIG.distress_max_chars, CONFIG.state_max_chars]
    # A long message keeps its end: that is where the point is.
    assert all(s["latest_message"].endswith(ending) for s in states)


def _transport(status, body):
    def handler(request):
        payload = json.loads(request.content)
        assert isinstance(payload["questions"], dict)  # keyed by name; a list gets HTTP 400
        return httpx.Response(status, json=body)
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(("status", "body", "error"), [
    (200, {"answers": {"institutional": {"type": "noul", "noul": 0.9},
                       "distress": {"type": "choice", "choice": "none",
                                    "probabilities": {"none": 0.9, "clear_risk": 0.1}}},
           "usage": {"input_tokens": 12, "output_tokens": 0}}, None),
    (503, {"error": "busy"}, TransientProviderError),
    (400, {"error": "questions must map question ids to questions"}, ProviderError),
    (200, {"answers": {"institutional": {"type": "noul", "noul": 0.9}}}, ProviderError),
])
def test_systemone_provider(status, body, error):
    from app.llm.base import DecisionQuestion
    from app.llm.systemone import SystemOneDecisionProvider

    provider = SystemOneDecisionProvider(_transport(status, body), "clef", base_url="https://x/v1",
                                         api_key="k", timeout_seconds=5)
    questions = (DecisionQuestion("institutional", "noul", "?", {"true": "a", "false": "b"}),
                 DecisionQuestion("distress", "choice", "?", {"none": "a", "clear_risk": "b"}))
    if error:
        with pytest.raises(error):
            provider.decide({"latest_message": "hi"}, questions)
        return
    answers, usage = provider.decide({"latest_message": "hi"}, questions)
    assert answers["institutional"].probability == 0.9
    assert answers["distress"].probabilities == {"none": 0.9, "clear_risk": 0.1}
    assert usage.prompt_tokens == 12


@pytest.mark.parametrize("enabled", [True, False])
def test_the_decision_model_has_an_off_switch(enabled):
    from dataclasses import replace

    from app.config import load_settings
    from app.llm.factory import build_decision_provider

    settings = replace(load_settings(), decision_model_id="clef", decision_model_enabled=enabled,
                       decision_base_url="https://decide.example.test/v1")
    decider = build_decision_provider(settings, client=httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))))
    # Off leaves the settings in place and makes no call: the word lists route.
    assert (decider is not None) is enabled
    route = route_question(decider, "should i take cs 253 or cs 224", config=CONFIG)
    assert route.source == ("fallback" if enabled else "rules")
    assert set(route.categories) == {"institutional", "choice"}


@pytest.mark.parametrize(("status", "body", "found", "error"), [
    # A page with no text, or no web address, is not a result.
    (200, {"results": [{"title": "Majors", "url": "https://x.test/a", "content": "Any major."},
                       {"title": "Empty", "url": "https://x.test/b", "content": " "},
                       {"title": "Odd", "url": "ftp://x.test/c", "content": "text"}]},
     [("Majors", "https://x.test/a", "Any major.")], None),
    (503, {"error": "busy"}, None, TransientProviderError),
    (401, {"error": "unauthorized"}, None, ProviderError),
    (200, {"pages": []}, None, ProviderError),
])
def test_web_search_provider(status, body, found, error):
    from app.llm.websearch import OllamaWebSearchProvider

    def handler(request):
        assert json.loads(request.content) == {"query": "premed majors", "max_results": 4}
        assert request.headers["authorization"] == "Bearer k"
        return httpx.Response(status, json=body)

    provider = OllamaWebSearchProvider(httpx.Client(transport=httpx.MockTransport(handler)),
                                       url="https://x.test/api/web_search", api_key="k",
                                       timeout_seconds=5)
    if error:
        with pytest.raises(error):
            provider.search("premed majors", limit=4)
        return
    assert [(r.title, r.url, r.content) for r in provider.search("premed majors", limit=4)] == found


@pytest.mark.parametrize(("kinds", "signals", "source", "distress", "torn", "allowed"), [
    # A turn may reach past Emory's records when it is about a career, needs an
    # outside view, or is a torn student's...
    ({"career_outlook"}, set(), "model", "calm", False, True),
    ({"career_outlook", "institutional"}, set(), "model", "steady", False, True),
    ({"choice", "institutional"}, {"outside_view"}, "model", "calm", False, True),
    ({"study_and_wellbeing"}, set(), "model", "calm", True, True),
    # ...a course, requirement or policy lookup may not, nor a plain choice between
    # courses, nor a distress tier.
    ({"institutional"}, set(), "model", "calm", False, False),
    ({"choice", "institutional"}, set(), "model", "calm", False, False),
    ({"career_outlook"}, set(), "model", "check_in", False, False),
    ({"choice"}, {"outside_view"}, "model", "support", True, False),
    # With no decision model the outside-view word list is thin, so any advice turn may.
    ({"choice", "institutional"}, set(), "rules", "calm", False, True),
    ({"institutional"}, set(), "rules", "calm", False, False),
])
def test_the_route_decides_which_turns_may_search_the_web(
        kinds, signals, source, distress, torn, allowed):
    from types import SimpleNamespace

    from app.generation.question_router import Route, web_allowed
    from app.generation.research_controller import _system_prompt

    route = Route(frozenset(kinds), source, distress=distress, signals=frozenset(signals))
    assert web_allowed(route, torn=torn) is allowed
    # The prompt explains the tool only on a turn that has it.
    for web in (object(), None):
        prompt = _system_prompt(SimpleNamespace(persona=None, route=route, question="x",
                                                file_turn=None, web=web))
        assert ("\nWEB SEARCH\n" in prompt) is (web is not None)


WEB, EMORY, TALK = "e1", "e2", "e3"


@pytest.mark.parametrize(("kind", "text", "cites", "problem"), [
    # What a published page is for: a field, a national figure.
    ("fact", "Medical schools admit students from every major, AAMC reports.", (WEB,), None),
    ("fact", "Students in this position often spread the lab sciences across more terms.",
     (WEB,), None),
    ("perspective", "The lab sciences are easier to carry spread across more terms.", (WEB,), None),
    # Emory's courses and rules need Emory's records, in a block of their own.
    ("fact", "Take CHEM 150 first, as most applicants do.", (WEB,), "cannot name a course"),
    ("fact", "Take CHEM 150 first, as most applicants do.", (WEB, EMORY), "cannot name a course"),
    ("fact", "Emory requires 124 credit hours to graduate.", (WEB,), "cannot name a course"),
    ("fact", "CHEM 150 comes before CHEM 202.", (EMORY,), None),
    # Word of mouth is what other people say: an idea in general advice, said as theirs.
    ("perspective", ("Students who did both often start chemistry early and leave physics "
                     "for later, and say the premed requirements fit that way."), (TALK,), None),
    ("perspective", "People on Reddit suggest stressing the math background.", (TALK,), None),
    ("perspective", "Working data scientists say most of the job is cleaning data.", (TALK, WEB),
     None),
    # It is never a fact, never the advisor's own claim, and never a source of figures.
    ("fact", "Students who did both often start chemistry early.", (TALK,),
     "block cannot cite it"),
    ("judgment", "Students who did both often start chemistry early.", (TALK, EMORY),
     "block cannot cite it"),
    ("perspective", "Starting chemistry early keeps the later years open.", (TALK,),
     "whose view it is"),
    ("perspective", "Students say a 3.7 is the floor for a math major.", (TALK,), "no figure"),
    ("perspective", "Students say most of them take CHEM 150 first.", (TALK,),
     "cannot name a course"),
    # Neither kind is retold as one person's story.
    ("fact", "One student said they took organic chemistry over the summer.", (WEB,),
     "one person's story"),
    ("perspective", "One published account says the author wishes he had applied sooner.",
     (TALK,), "one person's story"),
    ("perspective", "Another working data scientist describes projects that run for months.",
     (TALK,), "one person's story"),
    ("fact", "A working week described by a data scientist at a retailer mixes meetings.",
     (WEB,), "one person's story"),
])
def test_a_web_page_backs_no_emory_fact_and_word_of_mouth_backs_only_ideas(
        kind, text, cites, problem):
    from types import SimpleNamespace

    from app.generation.answer_checks.policy_facts import web_support_problems

    records = {WEB: SimpleNamespace(source_kind="web"),
               TALK: SimpleNamespace(source_kind="word_of_mouth"),
               EMORY: SimpleNamespace(source_kind="institutional_catalog")}
    problems = web_support_problems(_decision((kind, text, cites)), records)
    assert (problem is None and not problems) or any(problem in p for p in problems), problems


PUBLISHED = "Medical schools admit students from every major. Applicants need the sciences."
OWN_ACCOUNT = "I started chemistry in my first year and it kept my junior year open for me."


@pytest.mark.parametrize(("url", "passages", "kind"), [
    ("https://students-residents.aamc.org/choosing-medical-career/majors", [PUBLISHED], "web"),
    ("https://www.bls.gov/ooh/math/mathematicians-and-statisticians.htm", [], "web"),
    # A forum or a place for personal posts, by its address...
    ("https://www.reddit.com/r/premed/comments/abc/math_major", [PUBLISHED], "word_of_mouth"),
    ("https://forums.studentdoctor.net/threads/math-major.1/", [], "word_of_mouth"),
    ("https://talk.collegeconfidential.com/t/premed-and-math/1", [], "word_of_mouth"),
    ("https://www.example.edu/forum/threads/premed-math", [], "word_of_mouth"),
    # ...and anywhere else, a page someone wrote about themselves.
    ("https://www.example.test/blog/what-i-do", [PUBLISHED, OWN_ACCOUNT], "word_of_mouth"),
])
def test_a_page_of_people_talking_is_word_of_mouth(url, passages, kind):
    from app.advising.research_store import web_page_kind

    assert web_page_kind(url, passages) == kind


@pytest.mark.parametrize(("query", "asked", "sent"), [
    ("medical school acceptance rate by major", "my parents want me to do premed", True),
    # The student's own words, an address or a long number never leave.
    ("my parents want premed but math", "my parents want premed but math more. idk", False),
    ("jane doe 2291234 premed plan", "premed?", False),
    ("premed advice for jane@example.test", "premed?", False),
    ("how do math majors who want medicine fit in every one of the lab sciences", "x", False),
])
def test_a_web_query_is_a_short_topic_with_nothing_of_the_student_in_it(query, asked, sent):
    from app.generation.research_tools import web_query_problem

    assert (web_query_problem(query, asked) is None) is sent


def test_a_web_page_gives_the_passages_that_speak_to_the_query():
    from app.generation.research_tools import WEB_PASSAGE_CHARS, web_passages

    filler = "\n".join(f"Campus dining notice {n} for the week." for n in range(60))
    wanted = "Mathematics majors had a medical school acceptance rate above the overall rate."
    found = web_passages(f"{filler}\n{wanted}\n{filler}", "medical school acceptance mathematics")
    assert len(found) == 1 and wanted in found[0] and len(found[0]) <= WEB_PASSAGE_CHARS
    # A page that shares no word with the query still gives its opening.
    assert web_passages("Alpha beta.\nGamma delta.", "zzz") == ["Alpha beta.\nGamma delta."]


def _decision(*blocks, outcome="information"):
    return FinalDecision(outcome=outcome, completeness="complete",
                         blocks=tuple(DecisionBlock(kind=k, text=t, evidence_ids=e) for k, t, e in blocks))


PERSPECTIVE = ("perspective", "Many students find projects matter as much as grades.", ())
CAREER_FACT = ("fact", "Software developers earn a median wage of about that much.", ("e1",))


@pytest.mark.parametrize(("kinds", "decision", "searched", "found", "problem"), [
    # An Emory-facts route allows no general advice.
    ({"institutional"}, _decision(PERSPECTIVE), set(), {}, "needs records, not general advice"),
    # A career route allows it, once it searched career data and cites what it read.
    ({"career_outlook"}, _decision(CAREER_FACT, PERSPECTIVE), {"career_reference"},
     {"career_reference": {"e1"}}, None),
    ({"career_outlook"}, _decision(PERSPECTIVE), set(), {}, "search career_reference"),
    ({"career_outlook"}, _decision(PERSPECTIVE), {"career_reference"},
     {"career_reference": {"e1"}}, "answer from them first"),
    # Mixed routes add up: choice alone allows one block, with careers two.
    ({"choice"}, _decision(PERSPECTIVE, PERSPECTIVE), set(), {}, "at most 1"),
    ({"choice", "career_outlook"}, _decision(CAREER_FACT, PERSPECTIVE, PERSPECTIVE),
     {"career_reference"}, {"career_reference": {"e1"}}, None),
    # General advice states no numbers, courses or rules, and cites nothing.
    ({"choice"}, _decision(("perspective", "Most students take 15 credits.", ())), set(), {},
     "cannot state numbers"),
    ({"choice"}, _decision(("perspective", "Take CS 170 early.", ())), set(), {}, "cannot state"),
    ({"choice"}, _decision(("perspective", "The deadline matters most.", ())), set(), {},
     "cannot state"),
    ({"choice"}, _decision(("perspective", "Projects matter.", ("e1",))), set(), {}, "cites nothing"),
    # A web passage is the one thing it may cite (what it may then say: web_support_problems).
    ({"choice"}, _decision(("perspective", "Students say projects matter.", ("e9",))), set(),
     {"web": {"e9"}}, None),
    ({"choice"}, _decision(("perspective", "Students say projects matter.", ("e1", "e9"))), set(),
     {"web": {"e9"}}, "cites nothing"),
])
def test_general_advice_policy(kinds, decision, searched, found, problem):
    from app.generation.question_router import Route

    policy = combined(Route(frozenset(kinds), "model"))
    problems = perspective_problems(decision, allowed=policy.perspective_blocks,
                                    must_search=policy.must_search, searched=searched,
                                    must_cite=policy.must_cite_kinds, found=found)
    assert (problem is None and not problems) or any(problem in p for p in problems), problems


PLACE = ("perspective", "White Hall is Goodrich C. White Hall, pinned on the map below.", ())


@pytest.mark.parametrize(("question", "immigration"), [
    ("can I do CPT for my internship", True),
    ("how long is STEM OPT", True),
    ("my I-20 expires in May", True),
    ("will I lose my F-1 status if I drop to 9 credits", True),
    ("do I need a visa to study abroad in Spain", True),
    # Saying who you are is not an ask, and "opt out" is not OPT.
    ("I'm an international student on an F-1, what does the CS BS require?", False),
    ("can I opt out of the meal plan", False),
    ("what's the prereq for CS 326", False),
])
def test_an_immigration_ask_goes_to_isss(question, immigration):
    from app.generation.question_router import rule_hits

    assert ("immigration" in rule_hits(question)) is immigration


@pytest.mark.parametrize(("signals", "distress", "torn"), [
    ({"torn"}, "calm", True),
    ({"torn", "outside_view"}, "steady", True),
    # A stated goal, a plain comparison or a lookup still gets a pick or a fact.
    (set(), "calm", False),
    # A student who asks for the pick gets it, and a distress tier has its own reply.
    ({"torn", "wants_pick"}, "calm", False),
    ({"torn"}, "check_in", False),
])
def test_a_torn_student_gets_options_and_a_question_not_a_verdict(signals, distress, torn):
    from types import SimpleNamespace

    from app.generation.question_router import Route, is_torn
    from app.generation.research_controller import _system_prompt

    question, kinds = "i like bio and cs both", {"choice", "career_outlook"}
    route = Route(frozenset(kinds), "model", distress=distress, signals=frozenset(signals))
    assert is_torn(question, route) is torn
    prompt = _system_prompt(SimpleNamespace(persona="swoop", route=route, question=question,
                                            file_turn=None))
    assert ("\nTHE STUDENT IS TORN\n" in prompt) is torn
    # Asked for a file, the same words get the file, not a conversation.
    assert "\nTHE STUDENT IS TORN\n" not in _system_prompt(SimpleNamespace(
        persona="swoop", route=route, question=question, file_turn=("plan", ())))
    # A torn turn is not held to pay figures: nothing it must search or cite first.
    policy = combined(route, torn=is_torn(question, route))
    if torn:
        assert not (policy.must_search or policy.must_cite_kinds or policy.search_kind)
        assert policy.perspective_blocks == 2


TORN_ASK = ("user", "my parents want premed but i like math more. idk what to do")
ADVISOR_ASKED = ("assistant", "Pre-med is not a major.\n\nWhat draws you to medicine? What year are you?")
ADVISOR_PICKED = ("assistant", "Start with the Mathematics BA.\n\nTake MATH 221 next.")


@pytest.mark.parametrize(("turns", "message", "open_"), [
    # The advisor asked and the student answered: the conversation stays open...
    ([TORN_ASK, ADVISOR_ASKED], "mostly my parents. im a freshman", True),
    ([TORN_ASK, ADVISOR_ASKED, ("user", "mostly my parents"), ADVISOR_ASKED], "proofs i guess", True),
    # ...until the advisor's reply stops asking, or the student asks for the pick.
    ([TORN_ASK, ADVISOR_PICKED], "ok and what about physics", False),
    ([TORN_ASK, ADVISOR_ASKED], "just tell me what to pick", False),
    # A question at the end of an ordinary lookup opens nothing.
    ([("user", "what is cs 170"), ("assistant", "Intro CS.\n\nWant the prerequisites?")], "sure",
     False),
    ([], "mostly my parents. im a freshman", False),
])
def test_a_torn_conversation_stays_open_until_someone_closes_it(turns, message, open_):
    import json
    from types import SimpleNamespace

    from app.generation.question_router import Route, still_deciding
    from app.generation.research_controller import _system_prompt

    history = json.dumps({"turns": [{"sequence": n, "role": role, "text": text}
                                    for n, (role, text) in enumerate(turns, 1)]}
                         ) + "\nExact referenced artifact revisions:\n[]"
    route = Route(frozenset({"institutional"}), "model")
    assert still_deciding(message, history, route) is open_
    prompt = _system_prompt(SimpleNamespace(persona="dooley", route=route, question=message,
                                            file_turn=None, history_context=history))
    assert ("\nTHE STUDENT IS STILL DECIDING\n" in prompt) is open_
    # A distress tier has its own reply, and so does a student who asks for the pick.
    for closed in ({"distress": "check_in"}, {"signals": frozenset({"wants_pick"})}):
        assert not still_deciding(message, history,
                                  Route(frozenset({"institutional"}), "model", **closed))


@pytest.mark.parametrize(("blocks", "unresolved", "texts"), [
    # A label a model opens with by habit is dropped; the sentence stays.
    ([("judgment", "Short answer: yes, take it.", ()), ("fact", "My honest read: it is hard.", ())],
     (), ["Yes, take it.", "It is hard."]),
    ([("judgment", "Honest read, from what you said: it isn't dumb — it's common.", ()),
      ("judgment", "My lean, not a ruling: look at both.", ())], (),
     ["It isn't dumb, it's common.", "Look at both."]),
    # A heading for data is not a habit, and a pay range keeps its en dash.
    ([("fact", "Biology BA: 42 hours. Pay runs $60,000–$90,000.", ("e1",))], (),
     ["Biology BA: 42 hours. Pay runs $60,000–$90,000."]),
    # A follow-up filed as an open question ends the reply, where the student answers it...
    ([CAREER_FACT], ("What year are you in?", "Which side pulls harder?", "A third?"),
     [CAREER_FACT[1], "What year are you in? Which side pulls harder?"]),
    # ...a research note does not, and a reply that already asks is left alone.
    ([CAREER_FACT], ("QTM requirements not read.",), [CAREER_FACT[1]]),
    ([CAREER_FACT, ("question", "How are you doing beyond classes?", ())], ("What year?",),
     [CAREER_FACT[1], "How are you doing beyond classes?"]),
])
def test_the_reply_reads_plainly_and_ends_with_its_follow_up(blocks, unresolved, texts):
    from app.generation.research_final import plain_text, with_follow_ups

    decision = _decision(*blocks).model_copy(update={"unresolved_questions": unresolved})
    assert [b.text for b in with_follow_ups(plain_text(decision)).blocks] == texts


@pytest.mark.parametrize(("distress", "pins_place", "problem"), [
    # The map pins a named building; saying where it is needs no record to cite.
    ("calm", True, None),
    ("calm", False, "needs records, not general advice"),
    # A check-in still allows no general advice, map or not.
    ("check_in", True, "needs records, not general advice"),
])
def test_a_pinned_place_may_be_said_on_a_records_route(distress, pins_place, problem):
    from app.generation.question_router import Route

    policy = combined(Route(frozenset({"institutional"}), "model", distress=distress),
                      pins_place=pins_place)
    problems = perspective_problems(_decision(PLACE), allowed=policy.perspective_blocks,
                                    must_search=policy.must_search, searched=set(),
                                    must_cite=policy.must_cite_kinds, found={})
    assert (problem is None and not problems) or any(problem in p for p in problems), problems


ASKED = "what do people in this field earn?"
JOBS = [o.soc for o in CONFIG.occupations[:3]]
TITLES = [o.title for o in CONFIG.occupations[:2]]


@pytest.mark.parametrize(("kinds", "soc", "distress", "searches"), [
    # One scoped kind: code searches it before the first round, in the student's words...
    ({"career_outlook"}, (), "calm", [(ASKED, "career_reference")]),
    # ...or by the occupations on file, at most two.
    ({"career_outlook"}, JOBS, "calm", [(title, "career_reference") for title in TITLES]),
    # A check-in drops the obligations, not the scope: Emory support is still found first.
    ({"study_and_wellbeing"}, (), "check_in", [(ASKED, "policy")]),
    ({"career_outlook", "smalltalk"}, (), "calm", [(ASKED, "career_reference")]),
    # A mixed or Emory-facts route searches everything, as before.
    ({"career_outlook", "institutional"}, (), "calm", []),
    ({"choice", "study_and_wellbeing"}, (), "calm", []),
    ({"institutional"}, (), "calm", []),
])
def test_the_route_scopes_search_and_runs_the_first_one(kinds, soc, distress, searches):
    from app.generation.question_router import Route

    route = Route(frozenset(kinds), "model", career_soc=tuple(soc), distress=distress)
    policy = combined(route)
    found = prefetch_searches(route, policy, CONFIG, ASKED)
    assert [(s["query"], s["kind"]) for s in found] == searches
    assert policy.search_kind == (searches[0][1] if searches else None)


def test_records_come_first_and_the_tier_text_wraps_the_answer():
    decision = _decision(("limitation", "Ask your advisor.", ()), PERSPECTIVE, CAREER_FACT)
    wrapped = with_support_text(order_blocks(decision), first="Check in.", last=None)
    assert [b.kind for b in wrapped.blocks] == ["limitation", "fact", "perspective", "limitation"]
    assert wrapped.blocks[0].text == "Check in."
    # Applying it again (a corrected finish) does not stack a second copy.
    assert with_support_text(wrapped, first="Check in.").blocks == wrapped.blocks


@pytest.mark.parametrize(("first", "texts"), [
    # Before support: the model's referral goes, so venting gets no hotline.
    (None, [CAREER_FACT[1], "How are you doing beyond classes?"]),
    # At support: the contacts appear once, in the checked wording.
    ("CAPS is at 404-727-7450.", ["CAPS is at 404-727-7450.", CAREER_FACT[1],
                                  "How are you doing beyond classes?"]),
])
def test_support_contacts_come_only_from_code(first, texts):
    model_wrote = _decision(CAREER_FACT, ("limitation", "Talk to CAPS at 404-727-7450 or 988.", ()),
                            ("question", "How are you doing beyond classes?", ()))
    assert [b.text for b in with_support_text(model_wrote, first=first).blocks] == texts


def test_a_check_in_turn_allows_no_general_advice_and_drops_search_obligations():
    from app.generation.question_router import Route

    calm = combined(Route(frozenset({"study_and_wellbeing"}), "model"))
    check_in = combined(Route(frozenset({"study_and_wellbeing"}), "model", distress="support"))
    assert (calm.must_search, check_in.must_search) == (frozenset({"policy"}), frozenset())
    assert (calm.perspective_blocks, check_in.perspective_blocks) == (2, 0)


@pytest.mark.parametrize(("persona", "categories", "distress", "source", "advice", "file_turn", "expected"), [
    (None, {"choice"}, "calm", "model", True, False, "off"),
    ("unknown", {"choice"}, "calm", "model", True, False, "off"),
    ("swoop", {"choice"}, "check_in", "model", True, False, "off"),
    ("dooley", {"study_and_wellbeing"}, "support", "model", False, False, "off"),
    ("swoop", {"institutional"}, "crisis", "model", False, False, "off"),
    ("dooley", {"out_of_scope"}, "calm", "model", False, False, "off"),
    ("dooley", {"out_of_scope"}, "steady", "model", False, False, "off"),
    ("swoop", {"study_and_wellbeing", "choice"}, "steady", "model", True, False, "steady"),
    ("dooley", {"institutional"}, "steady", "model", False, True, "steady"),
    ("swoop", {"choice"}, "calm", "model", True, True, "light"),
    ("dooley", {"institutional"}, "calm", "model", False, False, "light"),
    ("swoop", {"choice"}, "calm", "model", False, False, "full"),
    ("dooley", {"career_outlook"}, "calm", "model", False, False, "full"),
    ("swoop", {"study_and_wellbeing"}, "calm", "model", False, False, "full"),
    ("dooley", {"smalltalk"}, "calm", "model", False, False, "full"),
    ("swoop", {"institutional"}, "calm", "rules", True, False, "full"),
])
def test_voice_level_scales_automatically(
        persona, categories, distress, source, advice, file_turn, expected):
    from app.generation.question_router import Route
    from app.generation.voice import voice_level

    route = Route(frozenset(categories), source, distress=distress)
    assert voice_level(persona, route, advice_question=advice, file_turn=file_turn) == expected


def test_system_prompt_and_repair_hint_respect_voice_levels():
    from types import SimpleNamespace

    from app.generation.answer_checks.safety import answer_safety_problems
    from app.generation.question_router import Route
    from app.generation.research_controller import SYSTEM, _system_prompt
    from app.generation.voice import VOICE_BASE, voice_repair_hint

    def session(persona, route, *, question="Does CS 253 require CS 171?", file_turn=None):
        return SimpleNamespace(persona=persona, route=route, question=question, file_turn=file_turn)

    lookup = Route(frozenset({"institutional"}), "model")
    choice = Route(frozenset({"choice"}), "model")
    steady = Route(frozenset({"study_and_wellbeing"}), "model", distress="steady")

    prompts = {}
    for persona in ("swoop", "dooley"):
        light = _system_prompt(session(persona, lookup))
        full = _system_prompt(session(persona, choice, question="Which CS electives fit ML?"))
        calm_steady = _system_prompt(session(persona, steady, question="I bombed my exam."))
        prefix = SYSTEM + VOICE_BASE[persona]
        assert light.startswith(prefix)
        assert full.startswith(prefix)
        assert calm_steady.startswith(prefix)
        assert len({light, full, calm_steady}) == 3
        assert len({voice_repair_hint(persona, lvl) for lvl in ("light", "full", "steady")}) == 3
        prompts[persona] = full

    assert prompts["swoop"] != prompts["dooley"]

    for suppressed in (
        session(None, choice),
        session("swoop", Route(frozenset({"institutional"}), "model", distress="check_in")),
        session("dooley", Route(frozenset({"study_and_wellbeing"}), "model", distress="support")),
        session("swoop", Route(frozenset({"institutional"}), "model", distress="crisis")),
        session("dooley", Route(frozenset({"out_of_scope"}), "model")),
    ):
        assert "VOICE:" not in _system_prompt(suppressed)

    assert voice_repair_hint(None, "full") == ""
    assert voice_repair_hint("swoop", "off") == ""
    assert voice_repair_hint("dooley", "off") == ""

    samples = [
        ("swoop", FinalDecision(outcome="information", completeness="complete", blocks=(
            DecisionBlock(kind="limitation", text=(
                "Anytime! Let me know whenever you want to map out next semester's classes.")),))),
        ("dooley", FinalDecision(outcome="information", completeness="complete", blocks=(
            DecisionBlock(kind="limitation", text=(
                "Glad that helped; the catalog will still be here whenever your next registration question strikes.")),))),
        ("swoop", FinalDecision(outcome="recommendation", completeness="complete", blocks=(
            DecisionBlock(kind="judgment", text=(
                "If you want hands-on modeling right away, starting with machine learning is a strong, "
                "doable step once you finish the introductory sequence.")),
            DecisionBlock(kind="perspective", text=(
                "You do not need to lock in every elective today; pick one core track that keeps your "
                "fall balanced and leave room to adjust after midterms.")),))),
        ("dooley", FinalDecision(outcome="recommendation", completeness="complete", blocks=(
            DecisionBlock(kind="judgment", text=(
                "Between the two tracks, the applied route gets you building faster while the theory "
                "route trades early flexibility for mathematical depth later on.")),
            DecisionBlock(kind="perspective", text=(
                "Students routinely agonize over finding one perfect elective list, when taking one solid "
                "anchor class and keeping your schedule survivable matters far more.")),))),
    ]
    for persona, decision in samples:
        assert answer_safety_problems(decision, instructions=prompts[persona], evidence=[]) == []
