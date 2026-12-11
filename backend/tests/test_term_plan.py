"""Whether a program fits in N terms: which courses a program's lines ask for, how they
pack, how a written-out schedule checks, and what a reply built on either must say.

The rows are catalog shapes that the planner first misread: lettered requirements in
one sentence, tracks listed side by side, exclusions, a plain comma list of required
courses, a heading followed by the lines it introduces.
"""

from __future__ import annotations

import pytest

from app.advising.research_types import DecisionBlock, FinalDecision
from app.advising.sequence import (
    CourseRequirement,
    SequencePlan,
    check_terms,
    reachable_courses,
)
from app.advising.term_plan import (
    PlanLine,
    fit_terms,
    program_picks,
    requirement_coverage,
    slot_candidates,
)
from app.atlas.requisites import AllOf, AnyOf, Condition, CourseRef
from app.generation.answer_checks.course_claims import plan_check_problems, term_plan_problems

KNOWN = {
    "ECON 101", "ECON 112", "ECON 201", "ECON 212", "ECON 215", "ECON 449", "FIN 201",
    "MATH 111", "MATH 112", "MATH 115", "MATH 211", "MATH 250", "MATH 318", "MATH 321",
    "MATH 500", "PHYS 141", "PHYS 142", "PHYS 151", "PHYS 152", "CS 170", "CS 171",
    "CS 253", "CS 325", "CS 334", "CS 370", "CS 371W", "CS 442", "CS 443", "BIOL 120",
    "BIOL 160", "BIOL 200", "BIOL 141", "BIOL 141L", "BIOL 368L", "CHEM 150", "CHEM 150L",
    "CHEM 202", "CHEM 202L", "CHEM 202Z", "CHEM 203", "CHEM 203L",
}


def line(position, text, codes=(), choose=None, section="Requirements"):
    return PlanLine(position, section, text, choose, tuple(codes))


CS_BS = "Computer Science BS Requirements"
CS_AI = "Computer Science BS with AI Concentration Requirements"
CS_LINES = [
    line(1, "CS 170", ["CS 170"], section=CS_BS),
    line(2, "CS 171", ["CS 171"], section=CS_BS),
    line(3, "CS 253", ["CS 253"], section=CS_BS),
    line(4, "One from the following: CS 370, CS 371W", ["CS 370", "CS 371W"], 1, CS_BS),
    line(5, "CS 170", ["CS 170"], section=CS_AI),
    line(6, "CS 171", ["CS 171"], section=CS_AI),
    line(7, "CS 253", ["CS 253"], section=CS_AI),
    line(8, "CS 371W", ["CS 371W"], section=CS_AI),
    line(9, "Two courses chosen from: CS 442, CS 443", ["CS 442", "CS 443"], 2, CS_AI),
]


@pytest.mark.parametrize(("lines", "prefer", "text", "codes", "slots"), [
    # Lettered requirements run together; "(101), or ... (FIN 201)" is one choice,
    # so a pick of two takes ECON 101 (done) and ECON 112, never FIN 201 as well.
    ([line(2, "A. Two Introductory Courses: Principles of Microeconomics (101), or Business "
              "Economics (FIN 201), and Principles of Macroeconomics (112) B. One Intermediate "
              "Course: Intermediate Microeconomics (201) or Intermediate Macroeconomics (212); "
              "(Mathematics 111 is a prerequisite for Economics 201 and 212.) C. Three Economics "
              "Electives: Electives must be at or above the 200 level. Note that several "
              "economics courses satisfy the GER.",
           ["ECON 101", "ECON 112", "ECON 201", "ECON 212", "FIN 201", "MATH 111"]),
      line(3, "D. MATH 111", ["MATH 111"]),
      line(7, "Economics 449, Economics Internship, is offered to majors and minors only. "
              "This counts for only 2 credit hours and will not count toward minor.",
           ["ECON 449"])],
     ["ECON 101"], "", ["ECON 101", "ECON 112", "ECON 201", "MATH 111"],
     [("ECON", 3, 200, 499)]),
    # A plain comma list in the requirements is required, not a menu.
    ([line(1, "Math 211, 250, 318, 321",
           ["MATH 211", "MATH 250", "MATH 318", "MATH 321"]),
      line(2, "Two additional Mathematics courses at the 300 level or higher", choose=2)],
     [], "", ["MATH 211", "MATH 250", "MATH 318", "MATH 321"], [("MATH", 2, 300, 499)]),
    # Clauses are separate requirements; an OR takes one whole route.
    ([line(13, "Non-chemistry requirements:: PHYS 141 and PHYS 142 OR PHYS151 and PHYS 152; "
               "MATH 111",
           ["PHYS 141", "PHYS 142", "PHYS 151", "PHYS 152", "MATH 111"])],
     [], "", ["PHYS 141", "PHYS 142", "MATH 111"], []),
    # The student's own course is the choice taken.
    ([line(36, "Calculus I (MATH 111 or MATH 115 or equivalent test credit)",
           ["MATH 111", "MATH 115"])],
     ["MATH 115"], "", ["MATH 115"], []),
    # Named courses after "excluding" are the ones that do not count.
    ([line(5, "Biology 141 and 141L", ["BIOL 141", "BIOL 141L"]),
      line(7, "Four elective classes from the biology course listings (excluding Biology "
              "120, 160), no more than one of which is cross-listed", ["BIOL 120", "BIOL 160"], 4)],
     [], "", ["BIOL 141", "BIOL 141L"], [("BIOL", 4, 100, 499)]),
    # A heading followed by the lines it counts is not a slot of its own; a section for
    # some students only is another path.
    ([line(1, "Two foundational courses each with a lab", choose=2),
      line(2, "CHEM 150 + CHEM 150L", ["CHEM 150", "CHEM 150L"]),
      line(3, "CHEM 202 + CHEM 202L", ["CHEM 202", "CHEM 202L"]),
      line(4, "enroll in 202Z in the fall of their first year", ["CHEM 202Z"],
           section="Students who earn credit for CHEM 150 through the AP or IB exams")],
     [], "", ["CHEM 150", "CHEM 150L", "CHEM 202", "CHEM 202L"], []),
    # Two tracks listed side by side: the first unless the student names the other.
    (CS_LINES, [], "Can I finish the CS BS in 4 semesters?",
     ["CS 170", "CS 171", "CS 253", "CS 370"], []),
    (CS_LINES, [], "the CS BS with the AI concentration",
     ["CS 170", "CS 171", "CS 253", "CS 371W", "CS 442", "CS 443"], []),
    # Suggested areas for the electives are a menu, up to the next notes heading.
    ([line(1, "Mathematics 111", ["MATH 111"]),
      line(2, "Economics 101, 112 and 201", ["ECON 101", "ECON 112", "ECON 201"]),
      line(3, "400 Level ECON Elective"),
      line(4, "Areas of Specialization"),
      line(5, "Four courses to include:", choose=4, section="Four courses to include"),
      line(6, "Behavioral Economics (Econ 415)", ["ECON 415"], section="Four courses to include"),
      line(7, "TWO of the following: ECON 310, ECON 315", ["ECON 310", "ECON 315"], 2,
           "Four courses to include"),
      line(8, "Additional Information", section="Four courses to include"),
      # Notes that name the requirements' courses are not a second track.
      line(9, "ECON 101, ECON 112 and ECON 201 are prerequisites for higher courses.",
           ["ECON 101", "ECON 112", "ECON 201"], section="Four courses to include")],
     [], "the economics major", ["MATH 111", "ECON 101", "ECON 112", "ECON 201"],
     [("ECON", 1, 400, 499)]),
])
def test_a_program_asks_for_one_course_per_choice_and_counts_what_it_does_not_name(
        lines, prefer, text, codes, slots):
    picks = program_picks(lines, KNOWN.__contains__, prefer, track_text=text)
    assert list(picks.codes) == codes
    assert [(s.subject, s.count, s.min_level, s.max_level) for s in picks.slots] == slots


@pytest.mark.parametrize(("home", "text", "choose", "codes"), [
    # "300 level or higher" is undergraduate: MATH 500 is a graduate course.
    (line(1, "Math 111", ["MATH 111"]), "Two Mathematics courses at the 300 level or higher", 2,
     ["MATH 318", "MATH 321"]),
    # A lab slot takes only lab sections, and an ordinary slot never takes one.
    (line(1, "Biology 141", ["BIOL 141"]), "One upper level laboratory course", 1, ["BIOL 368L"]),
    (line(1, "Biology 141", ["BIOL 141"]), "One upper level biology elective", 1, []),
])
def test_a_level_slot_takes_only_courses_of_its_kind(home, text, choose, codes):
    picks = program_picks([home, line(2, text, choose=choose)], KNOWN.__contains__)
    assert slot_candidates(picks.slots[0], sorted(KNOWN), taken=set(picks.codes)) == codes


def test_a_prerequisite_chain_longer_than_the_terms_does_not_fit():
    chain = SequencePlan(
        stages=(("MATH 111",), ("MATH 210",), ("DATASCI 210",), ("DATASCI 220",)),
        blockers=(), complete=True,
        prerequisites=(("MATH 210", "MATH 111"), ("DATASCI 210", "MATH 210"),
                       ("DATASCI 220", "DATASCI 210")))
    three = fit_terms(chain, asked_terms=3, placeholders=["[track course] #1"])
    assert three.fits is False
    assert three.minimum_terms == 4
    assert three.chain == ("MATH 111", "MATH 210", "DATASCI 210", "DATASCI 220")
    # A slot with no known prerequisites fills spare room; it never adds a term.
    assert "[track course] #1" in three.packing.terms[0]
    assert fit_terms(chain, asked_terms=4).fits is True


def test_electives_never_push_a_prerequisite_chain_back_a_term():
    # The electives sort before MATH 111 and need nothing; the chain still goes first.
    plan = SequencePlan(
        stages=(("DATASCI 302W", "DATASCI 305W", "MATH 111"), ("MATH 210",), ("DATASCI 210",)),
        blockers=(), complete=True,
        prerequisites=(("MATH 210", "MATH 111"), ("DATASCI 210", "MATH 210")))
    fit = fit_terms(plan, asked_terms=3, max_courses=2)
    assert fit.fits is True
    assert "MATH 111" in fit.packing.terms[0]


def test_a_term_away_holds_no_courses_and_can_push_the_chain_back():
    chain = SequencePlan(
        stages=(("MATH 111",), ("MATH 210",), ("DATASCI 210",)), blockers=(), complete=True,
        prerequisites=(("MATH 210", "MATH 111"), ("DATASCI 210", "MATH 210")))
    away = fit_terms(chain, asked_terms=3, away=[2])
    assert away.fits is False
    assert away.minimum_terms == 4
    assert away.packing.terms[1] == ()
    assert away.packing.terms[2] == ("MATH 210",)
    # Away after the courses are done costs nothing.
    assert fit_terms(chain, asked_terms=4, away=[4]).fits is True


def _course(code, prerequisites=None, corequisites=None):
    status = "parsed" if prerequisites or corequisites else "none"
    return CourseRequirement(code, code, status, prerequisites, corequisites)


COURSES = {course.code: course for course in (
    _course("MATH 111"), _course("MATH 210", CourseRef("MATH 111")), _course("DATASCI 150"),
    # The routes a parsed requirement really has: two campuses, and words.
    _course("DATASCI 210", AnyOf((
        AllOf((CourseRef("MATH_OX 210"), CourseRef("DATASCI 150"))),
        AllOf((CourseRef("MATH 210"), CourseRef("DATASCI 150"))),
        Condition("equivalent transfer credit")))),
    _course("CHEM 150"), _course("CHEM 150L", corequisites=CourseRef("CHEM 150")),
    _course("BIOL 141"), _course("CS 170"), _course("CS 171"))}


@pytest.mark.parametrize(("terms", "seasons", "completed", "found"), [
    # A chain in order passes, and each course says what it builds on.
    ([["MATH 111"], ["MATH 210"]], ["Fall", "Spring"], [], {("MATH 210", "MATH 111 @1")}),
    (([["MATH 210"]]), ["Fall"], ["MATH 111"], {("MATH 210", "MATH 111 @0")}),
    ([["MATH 111", "MATH 210"]], ["Fall"], [], {("MATH 210", "prerequisite_too_late")}),
    # The closest route: one course a term late, one never taken; never the words.
    ([["MATH 111", "DATASCI 210"], ["MATH 210"]], ["Fall", "Spring"], [],
     {("DATASCI 210", ("prerequisite_missing MATH 210,DATASCI 150 late=MATH 210 "
                       "absent=DATASCI 150")), ("MATH 210", "MATH 111 @1")}),
    # A corequisite goes in the same term or earlier.
    ([["CHEM 150", "CHEM 150L"]], ["Fall"], [], {("CHEM 150L", "CHEM 150 @1")}),
    ([["CHEM 150L"], ["CHEM 150"]], ["Fall", "Spring"], [],
     {("CHEM 150L", "corequisite_too_late")}),
    ([["BIOL 141"]], ["Spring"], [], {("BIOL 141", "not_offered")}),
    # Fewer summers are captured: a summer course not seen is a caution.
    ([["BIOL 141"]], ["Summer"], [], {("BIOL 141", "caution not_seen_in_summer")}),
    ([["CHEM 150"], ["CS 170"], ["CS 170"], ["XYZ 101"]],
     ["Fall", "Spring", "Fall", "Spring"], ["CHEM 150"],
     {("CHEM 150", "already_completed"), ("CS 170", "repeated"), ("XYZ 101", "not_a_course")}),
    ([["MATH 111", "DATASCI 150", "BIOL 141", "CHEM 150", "CS 170", "CS 171"]], ["Fall"], [],
     {(None, "over_course_cap"), (None, "over_credit_cap")}),
])
def test_a_written_schedule_is_checked_course_by_course(terms, seasons, completed, found):
    check = check_terms(terms, seasons, courses=COURSES, completed=completed,
                        campus_equivalents={"MATH 210": frozenset({"MATH_OX 210"}),
                                            "MATH_OX 210": frozenset({"MATH 210"})},
                        offered={"BIOL 141": frozenset({"fall"})})
    seen = set()
    for term in check.terms:
        seen |= {(None, p["kind"]) for p in term.problems}
        for course in term.courses:
            seen |= {(course.code, f"{code} @{where}") for code, where in course.builds_on}
            seen |= {(course.code, "caution " + c["kind"]) for c in course.cautions}
            for p in course.problems:
                label = p["kind"]
                if p["kind"].endswith("_missing"):
                    label += (f" {','.join(p['needs'])} late={','.join(p.get('too_late', {}))}"
                              f" absent={','.join(p.get('not_in_schedule', ()))}")
                seen.add((course.code, label))
    assert seen == found


REACH = {course.code: course for course in (
    _course("MATH 112", CourseRef("MATH 111")),
    _course("MATH 211", AnyOf((CourseRef("MATH 112"), CourseRef("MATH 112Z")))),
    _course("MATH 221", AnyOf((CourseRef("MATH 111"), CourseRef("MATH 112")))),
    _course("CS 350", AllOf((CourseRef("CS 253"), CourseRef("CS 255")))),
    _course("CS 334", AllOf((CourseRef("CS 253"), CourseRef("CS 224"), CourseRef("MATH 221")))),
    _course("CS 485", Condition("permission of the instructor")))}


@pytest.mark.parametrize(("completed", "target", "found"), [
    # What is open, and what the rest still lack on the closest route.
    (["MATH 111", "CS 253"], None, {
        "MATH 112": ("open", ("MATH 111",), ()), "MATH 211": ("one_away", (), ("MATH 112",)),
        "MATH 221": ("open", ("MATH 111",), ()), "CS 350": ("one_away", ("CS 253",), ("CS 255",)),
        "CS 334": ("further", ("CS 253",), ("CS 224", "MATH 221")),
        "CS 485": ("condition", (), ())}),
])
def test_what_a_student_can_take_follows_the_graph(completed, target, found):
    reached = {r.code: (r.status, r.uses, r.missing)
               for r in reachable_courses(list(REACH), courses=REACH, completed=completed)}
    assert reached == found


def test_a_course_that_every_route_needs_is_required_and_its_variants_count():
    reached = {r.code: r.target for r in reachable_courses(
        list(REACH), courses=REACH, completed=["MATH 111"], target="MATH 112")}
    # MATH 112Z is MATH 112 in another form; MATH 221 can be reached through MATH 111.
    assert reached["MATH 211"] == "required"
    assert reached["MATH 221"] == "one_option"
    assert reached["CS 350"] is None


@pytest.mark.parametrize(("planned", "completed", "missing"), [
    # The schedule's own pick among a choice is the one that counts.
    (["CS 171", "CS 253", "CS 371W"], ["CS 170"], []),
    (["CS 171", "CS 370"], ["CS 170"], ["CS 253"]),
])
def test_a_written_schedule_covers_the_program_lines_it_takes(planned, completed, missing):
    coverage = requirement_coverage(CS_LINES, KNOWN.__contains__, planned, completed)
    assert [code for row in coverage["missing"] for code in row["needs"]] == missing
    assert coverage["verdict"] == ("incomplete" if missing else "covered")
    assert not coverage["not_counted"]


def _reply(*blocks):
    return FinalDecision(outcome="information", completeness="complete",
                         blocks=tuple(DecisionBlock(kind=kind, text=text, evidence_ids=ids)
                                      for kind, text, ids in blocks))


PLAN = {"fits": False, "minimum_terms": 4, "asked_terms": 3, "asked": "fit",
        "chain_evidence_ids": ["e3", "e4"], "program_line_evidence_ids": ["e1"]}


@pytest.mark.parametrize(("plan", "reply", "problem"), [
    (PLAN, _reply(("fact", "No. The courses need four semesters: MATH 111, then MATH 210.",
                   ("e3", "e4"))), None),
    # The computed answer must be the cited one.
    (PLAN, _reply(("fact", "No, it takes four semesters.", ("e9",))), "executed_term_plans"),
    # "Probably not" is not an answer: a plan that does not fit says how many it needs.
    (PLAN, _reply(("fact", "No, not in three semesters.", ("e3",))), "needs 4"),
    # Two programs that need different numbers of semesters are not "neither is faster".
    ({**PLAN, "asked": "compare", "programs": ["CS (BA)"], "minimum_terms": 3},
     _reply(("fact", "Neither is faster; the BA takes 3 terms.", ("e3",))), "say which is faster"),
    ({**PLAN, "fits": True, "asked": "how_many"},
     _reply(("fact", "Yes, 4 semesters is the minimum.", ("e3",))), "open with the number"),
    # A fit question gets the computed answer first, not a schedule with no verdict.
    ({**PLAN, "fits": True, "asked_terms": 4},
     _reply(("fact", "The spring term would be MATH 111 and DATASCI 150.", ("e3",))),
     "open the first block with yes"),
])
def test_a_term_fit_reply_answers_from_the_plan(plan, reply, problem):
    plans = [plan] if plan.get("asked") != "compare" else [
        {**plan, "programs": ["CS (BS)"], "minimum_terms": 4}, plan]
    problems = term_plan_problems(reply, plans)
    if problem is None:
        assert problems == []
    else:
        assert any(problem in item for item in problems), problems


CHECK = {"schedule_verdict": "has_problems",
         "course_evidence_ids": {"MATH 210": "e3", "DATASCI 210": "e4"},
         "terms": [{"term": 1, "courses": [
             {"code": "DATASCI 210", "problems": [{"kind": "prerequisite_missing"}]}]}]}


@pytest.mark.parametrize(("check", "reply", "problem"), [
    (CHECK, _reply(("fact", "Not as written: DATASCI 210 needs MATH 210 a term earlier.",
                    ("e4",))), None),
    (CHECK, _reply(("fact", "Yes, that works, though DATASCI 210 is early.", ("e4",))),
     "do not open with yes"),
    # "Something is off" is not enough: the student needs to know what to move.
    (CHECK, _reply(("fact", "No, one course comes before its prerequisite.", ("e3",))),
     "DATASCI 210 (term 1: prerequisite missing)"),
    (CHECK, _reply(("fact", "No: DATASCI 210 needs MATH 210 first.", ("e9",))),
     "course_evidence_ids"),
    ({**CHECK, "schedule_verdict": "works", "terms": []},
     _reply(("fact", "No, that will not work.", ("e3",))), "do not say it fails"),
])
def test_a_schedule_reply_answers_from_its_check(check, reply, problem):
    problems = plan_check_problems(reply, [check])
    if problem is None:
        assert problems == []
    else:
        assert any(problem in item for item in problems), problems
