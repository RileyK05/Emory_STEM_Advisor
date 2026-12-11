"""Program requirement parsing and import. Deterministic; no models."""

import json

import pytest

from app.db import queries
from app.programs.importer import import_programs, program_id
from app.programs.requirements import choose_count, course_mentions, parse_program, to_record
from tests.test_atlas_import import _import as import_atlas_sample

# Shapes copied from the 2026-2027 catalog PDF.
CS_BS = """Computer Science (BS)
DEGREE AWARDED BS
HOURS TO COMPLETE 56
COURSES REQUIRED 18
DEPARTMENT CONTACT Computer Science
Requirements
Computer Science BS Requirements:
• Math 111
• CS 170
• One from the following: CS 370, CS 371W
• Three additional 300-level CS courses (one of the three courses may be chosen from Math 315,
Math 346, or Math 362)
Electives (select 2 courses required, 6 CU)
• Econ 312: Economics of Digital Assets (3 CU)
"""


@pytest.mark.parametrize(("text", "codes"), [
    ("Math 211, 250, 318, 321, 421-422", ["MATH 211", "MATH 250", "MATH 318", "MATH 321",
                                          "MATH 421", "MATH 422"]),
    ("Physics 151-152", ["PHYS 151", "PHYS 152"]),
    # The catalog's own punctuation: a missing comma, a plus, a hyphenated subject.
    ("Physics 212, 220 253, 311", ["PHYS 212", "PHYS 220", "PHYS 253", "PHYS 311"]),
    ("Math 221 (or 321) 250, 315", ["MATH 221", "MATH 321", "MATH 250", "MATH 315"]),
    ("CHEM 202 + 202L", ["CHEM 202", "CHEM 202L"]),
    ("LING-333, 340 and 401", ["LING 333", "LING 340", "LING 401"]),
    ("Ital 301/302", ["ITAL 301", "ITAL 302"]),
    ("DANC 212R - Topics in Dance, 213R - African Dance, or 215R - Kuchipudi",
     ["DANC 212R", "DANC 213R", "DANC 215R"]),
    ("Biology 141 and 141L plus Biology 142 and 142L", ["BIOL 141", "BIOL 141L", "BIOL 142",
                                                        "BIOL 142L"]),
    ("Biol/Psych 320, Biol 356/NBB 358", ["BIOL 320", "PSYC 320", "BIOL 356", "NBB 358"]),
    ("Anthropology 201 and Anthropology 202", ["ANT 201", "ANT 202"]),
    ("Anthropology 270S", ["ANT 270S"]),
    ("ENVS 230 [or ENVS OX 230*]", ["ENVS 230", "ENVS_OX 230"]),
    ("ECON 480/CS 480: Computing Methods", ["ECON 480", "CS 480"]),
    ("DATASCI 220 or QTM 220", ["DATASCI 220"]),  # one course under its renamed subject
    # Not codes: levels, counts, and capitalized words that aren't subjects.
    ("Any 300-level CS classroom course", []),
    ("Enrollment in ALL 300-level and above", []),
    ("at least 18 credit hours, 3 courses at the 200 level", []),
    # A non-subject word before a number must not carry the previous subject.
    ("Math 211, 250, and Environmental 350", ["MATH 211", "MATH 250"]),
    # A subject never crosses into another course's parenthesis, and neither a
    # stray HTML entity nor a credit count is a course.
    ("Business Economics (FIN 201), and Macroeconomics (112)", ["FIN 201"]),
    ("list:andamp;#160; Math 212", ["MATH 212"]),
    ("CS 170, 120 credit hours", ["CS 170"]),
    ("Two QTM 100-level courses", []),
    ("MATH 200-300 level", []),
    # Student spellings answer a question (retrieval/seams/prereq.py) but are
    # not catalog subjects: the parser of record reads the literal subject and
    # never remaps them to MATH or CS.
    ("MTH 111 and CMPSC 170", ["MTH 111", "CMPSC 170"]),
    # Oxford's mark after the number, as four program lines print it; the prose
    # reader already read these, so the lines now link to their Oxford course.
    ("IDS 201_OX", ["IDS_OX 201"]),
    ("Introduction to American Studies (AMST 201 or AMST 201_OX)", ["AMST 201", "AMST_OX 201"]),
    ("IDS 216W or IDS 216_OX", ["IDS 216W", "IDS_OX 216"]),
])
def test_course_mentions(text, codes):
    assert list(course_mentions(text)) == codes


def test_choose_count_only_when_explicit():
    assert choose_count("One from the following: CS 370, CS 371W") == 1
    assert choose_count("Electives (select 2 courses required, 6 CU)") == 2
    assert choose_count("Two courses chosen from: CS 442, CS 443") == 2
    # "Three additional 300-level CS courses" is covered by the written-count
    # table in test_program_rule_drafts.py.
    assert choose_count("One course from each of the following three areas") is None
    assert choose_count("One course in each of the following divisions") is None
    assert choose_count("One Study Abroad course may be counted for the minor.") is None
    assert choose_count(
        "Students might consider choosing their four economic electives to fit one of "
        "the following areas of specialization."
    ) is None
    assert choose_count("Choose one course from each area") is None
    # A credit value must not be read as the count.
    assert choose_count("MATH 351 (3 credits) or one of the following") == 1
    assert choose_count("MATH 111 (4 credits) Two courses from the following") == 2


def test_parse_program_metadata_sections_and_wrapped_lines():
    program = parse_program("Computer Science (BS)", CS_BS)
    assert (program.kind, program.degree, program.hours, program.courses_required,
            program.department) == ("major", "BS", "56", "18", "Computer Science")
    by_text = {item.text: item for item in program.items}
    wrapped = next(i for i in program.items if i.text.startswith("Three additional"))
    assert wrapped.courses == ("MATH 315", "MATH 346", "MATH 362")  # joined across the wrap
    choice = by_text["One from the following: CS 370, CS 371W"]
    assert (choice.section, choice.choose) == ("Computer Science BS Requirements", 1)
    assert by_text["Econ 312: Economics of Digital Assets (3 CU)"].section == (
        "Electives (select 2 courses required, 6 CU)")
    assert program.courses[:3] == ("MATH 111", "CS 170", "CS 370")


def test_parse_program_rejects_a_numeric_degree_and_uses_the_title_marker():
    text = ("ANTHROPOLOGY AND HUMAN BIOLOGY (BS)\nDEGREE AWARDED 85\n"
            "HOURS TO COMPLET 56\nCOURSES REQUIRED 16\n"
            "DEPARTMENT CONTACT Anthropology\nRequirements\n• ANT 101\n")
    program = parse_program("ANTHROPOLOGY AND HUMAN BIOLOGY (BS)", text)
    assert (program.kind, program.degree, program.hours, program.courses_required,
            program.department) == ("major", "BS", "56", "16", "Anthropology")


def test_parse_program_tolerates_catalog_metadata_typos():
    """EMO-019: "DEZGREE AWRDED" / "HOURS TO COMPLET" must still parse."""
    text = ("CHEMISTRY (BA)\nDEZGREE AWRDED BA\nHOURS TO COMPLET 56\n"
            "COURSES REQUIRED 18\nDEPARTMENT CONTACTS Chemistry\n"
            "Requirements\nCHEM 150\nCHEM 202\n")
    program = parse_program("CHEMISTRY (BA)", text)
    assert (program.kind, program.degree, program.hours, program.courses_required,
            program.department) == ("major", "BA", "56", "18", "Chemistry")


def _write_programs(tmp_path, *titles_and_texts):
    path = tmp_path / "programs.jsonl"
    lines = [json.dumps(to_record(parse_program(title, text), catalog="Test Catalog",
                                  source_url="https://example.test/catalog.pdf",
                                  first_page=1, last_page=1))
             for title, text in titles_and_texts]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


ECON_MINOR = """Economics (Minor)
DEGREE AWARDED N/A
Requirements
• Econ 101 and Econ 201
• Math 111 or Math 112
"""


def test_import_links_mentions_and_relinks_after_atlas_reimport(db, collection, tmp_path):
    import_atlas_sample(db, collection, tmp_path)
    path = _write_programs(tmp_path, ("Economics (Minor)", ECON_MINOR))
    counts = import_programs(db, collection_id=collection, path=path)
    # A record without a manifest source identity stays unbound: nothing is guessed.
    assert counts == {"programs": 1, "mentions": 4, "resolved": 4, "bound": 0,
                      "evidence_unresolved": 0, "unbound": 1}

    pid = program_id(collection, "Economics (Minor)")
    items = db.execute(queries.get("list_program_items"), {"program_id": pid}).fetchall()
    assert [list(i["courses"]) for i in items] == [[], ["ECON 101", "ECON 201"],
                                                   ["MATH 111", "MATH 112"]]
    requiring = db.execute(queries.get("programs_requiring_course"),
                           {"collection_id": collection, "code": "MATH 112"}).fetchall()
    assert [r["title"] for r in requiring] == ["Economics (Minor)"]

    # Re-importing the atlas replaces the course rows; program links follow.
    import_atlas_sample(db, collection, tmp_path)
    again = db.execute(queries.get("program_mention_counts"),
                       {"collection_id": collection}).fetchone()
    assert (again["mentions"], again["resolved"]) == (4, 4)

    # Re-importing programs replaces them rather than duplicating.
    assert import_programs(db, collection_id=collection, path=path)["programs"] == 1
    total = db.execute(queries.get("list_programs"), {"collection_id": collection}).fetchall()
    assert len(total) == 1


def test_plural_department_contacts_span_lines():
    text = ("ECONOMICS AND HUMAN HEALTH (BA)\nDEGREE AWARDED BA\nHOURS TO COMPLETE 45\n"
            "DEPARTMENT CONTACTS Human Health\nEconomics\nRequirements\n• Econ 101\n")
    program = parse_program("ECONOMICS AND HUMAN HEALTH (BA)", text)
    assert program.department == "Human Health; Economics"
    assert program.items[0].text == "Requirements"


def test_duplicate_catalog_programs_keep_first_and_conflicts_fail():
    from app.programs.catalog_pdf import CatalogSection
    from scripts.scrape_programs import dedupe_programs

    body = "Requirements\n• Arabic 101, 102\n"
    first = CatalogSection("Arabic (Minor)", "Arabic (Minor)\nDEPARTMENT CONTACT MESAS\n" + body,
                           45, 45)
    again = CatalogSection("Arabic (Minor)", "Arabic (Minor)\nDEPARTMENT CONTACTS MESAS\n" + body,
                           93, 94)
    assert dedupe_programs([first, again]) == [first]
    changed = CatalogSection("Arabic (Minor)", "Arabic (Minor)\nRequirements\n• Arabic 201\n",
                             93, 94)
    with pytest.raises(ValueError, match="two different programs"):
        dedupe_programs([first, changed])


def test_reimport_keeps_saved_release(db, collection, tmp_path):
    """An identical program reimport leaves the published release and saved audit in place."""
    from tests.helpers import api_client

    title = "Pocket Major (BA)"
    text = "Pocket Major (BA)\nDEGREE AWARDED BA\nRequirements\n• CS 170\n"
    identity = _ingest_catalog_file(db, collection, tmp_path, title, text, name="pocket.md")
    record = to_record(parse_program(title, text), catalog="Test Catalog",
                       source_url="https://example.test/catalog.pdf", first_page=3, last_page=4)
    record["source"] = identity
    path = tmp_path / "pocket.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert import_programs(db, collection_id=collection, path=path)["bound"] == 1
    pid = program_id(collection, title)
    client = api_client(db, collection)
    draft = client.post(f"/api/admin/programs/{pid}/rules/draft", json={"notes": "reviewed"})
    assert draft.status_code == 201, draft.text
    release_id = draft.json()["releaseId"]
    assert client.post(f"/api/admin/programs/{pid}/rules/{release_id}/approve", json={}).status_code == 200
    published = client.post(f"/api/admin/programs/{pid}/rules/{release_id}/publish", json={})
    assert published.status_code == 200, published.text
    db.commit()
    reviews_before = db.execute(
        "SELECT count(*) AS n FROM program_rule_reviews WHERE release_id = %s", (release_id,),
    ).fetchone()["n"]

    assert import_programs(db, collection_id=collection, path=path)["bound"] == 1

    release = db.execute(
        "SELECT status FROM program_rule_releases WHERE release_id = %s", (release_id,),
    ).fetchone()
    reviews_after = db.execute(
        "SELECT count(*) AS n FROM program_rule_reviews WHERE release_id = %s", (release_id,),
    ).fetchone()["n"]
    assert release["status"] == "published"
    assert reviews_after == reviews_before


def test_import_commits_even_inside_an_open_transaction(db, collection, tmp_path, migrated_dsn):
    from app.db.connection import connect

    path = _write_programs(tmp_path, ("Economics (Minor)", ECON_MINOR))
    db.execute("SELECT 1")  # leaves an implicit transaction open, as a CLI lookup does
    import_programs(db, collection_id=collection, path=path)
    other = connect(migrated_dsn)
    try:
        rows = other.execute(queries.get("list_programs"),
                             {"collection_id": collection}).fetchall()
    finally:
        other.close()
    assert [r["title"] for r in rows] == ["Economics (Minor)"]


def test_nbb_shapes_short_lines_stay_separate_and_suffixes_parse():
    text = ("NEUROSCIENCE AND BEHAVIOUR BIOLOGY (BS)\nDEGREE AWARDED BS\nRequirements\n"
            "NBB 301 (Bio 360) Introduction to Neurobiology\n"
            "NBB 401/402W Perspectives in Neuroscience and Behavior\n"
            "Elective Course\n"
            "*Chem 202z/202zL,\n")
    program = parse_program("NEUROSCIENCE AND BEHAVIOUR BIOLOGY (BS)", text)
    assert [(i.text, i.courses) for i in program.items[1:]] == [
        ("NBB 301 (Bio 360) Introduction to Neurobiology", ("NBB 301", "BIOL 360")),
        ("NBB 401/402W Perspectives in Neuroscience and Behavior", ("NBB 401", "NBB 402W")),
        ("Elective Course", ()),
        ("*Chem 202z/202zL,", ("CHEM 202Z", "CHEM 202ZL")),
    ]


def _ingest_catalog_file(db, collection, tmp_path, title, text, *, name=None):
    """Write and ingest a catalog program file the way the scraper and ingest CLI do."""
    import hashlib

    from app.ingest.pipeline import ingest_file
    from app.programs.catalog_pdf import CatalogSection
    from scripts.scrape_programs import catalog_origin_key, render_section
    from tests.fakes import FakeEmbedder, whitespace_tokens
    from tests.helpers import MODEL, lenient_config

    path = tmp_path / (name or "program.md")
    path.write_text(render_section(CatalogSection(title, text, 3, 4), catalog="Test Catalog",
                                   catalog_id="CAT1"), encoding="utf-8", newline="\n")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    ingest_file(db, collection_id=collection, path=path, content_type="text/markdown",
                count_tokens=whitespace_tokens, embedder=FakeEmbedder(8), embed_model=MODEL,
                config=lenient_config(), origin_key=catalog_origin_key(title))
    db.commit()
    return {"origin_key": catalog_origin_key(title), "content_sha256": sha, "catalog_id": "CAT1"}


@pytest.mark.parametrize("case, status", [
    ("exact identity", "bound"),
    ("degree stated only by the title", "bound"),
    ("wrong content hash", "unbound"),
    ("superseded version", "unbound"),
    ("line absent from source", "evidence_unresolved"),
])
def test_program_binds_only_to_its_exact_current_source(db, collection, tmp_path, case, status):
    text = CS_BS
    if case == "degree stated only by the title":
        text = CS_BS.replace("DEGREE AWARDED BS", "DEGREE AWARDED 85")
    identity = _ingest_catalog_file(db, collection, tmp_path, "Computer Science (BS)", text)
    if case == "wrong content hash":
        identity = {**identity, "content_sha256": "0" * 64}
    if case == "superseded version":
        # A newer catalog file for the same program replaces the bound version.
        _ingest_catalog_file(db, collection, tmp_path, "Computer Science (BS)",
                             CS_BS + "• CS 999\n", name="program-v2.md")
    if case == "line absent from source":
        text = CS_BS.replace("• CS 170", "• CS 171")
    record = to_record(parse_program("Computer Science (BS)", text), catalog="Test Catalog",
                       source_url="https://example.test/catalog.pdf", first_page=3, last_page=4)
    record["source"] = identity
    path = tmp_path / "programs.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    counts = import_programs(db, collection_id=collection, path=path)
    assert counts[status] == 1
    assert db.execute(queries.get("research_programs_naming_courses"), {
        "collection_id": collection, "codes": ["MATH 111"],
    }).fetchone()["programs"] == ["Computer Science (BS)"]
    lines = db.execute(queries.get("research_program_lines_naming_courses"), {
        "collection_id": collection, "codes": ["CS 370"],
    }).fetchall()
    assert [(row["program"], row["line"], row["choose"]) for row in lines] == [
        ("Computer Science (BS)", "One from the following: CS 370, CS 371W", 1)]
    pid = program_id(collection, "Computer Science (BS)")
    binding = db.execute(queries.get("get_program_binding"), {"program_id": pid}).fetchone()
    assert binding["binding_status"] == status
    unsupported = db.execute(queries.get("list_program_items_without_evidence"),
                             {"program_id": pid}).fetchall()
    if status == "unbound":
        assert binding["source_id"] is None
        assert len(unsupported) == len(record["items"])  # every line stays a lead
        return
    # Every supported line's evidence is the exact text in its chunk, by digest.
    import hashlib
    evidence = db.execute(queries.get("list_program_item_evidence"),
                          {"program_id": pid}).fetchall()
    for row in evidence:
        chunk = db.execute("SELECT text FROM chunks WHERE chunk_id = %(c)s",
                           {"c": row["chunk_id"]}).fetchone()["text"]
        exact = chunk[row["span_start"]:row["span_end"]]
        assert hashlib.sha256(exact.encode()).hexdigest() == row["text_digest"]
    fields = {row["field"] for row in db.execute(
        queries.get("list_program_field_evidence"), {"program_id": pid}).fetchall()}
    assert fields == {"title", "degree", "hours", "courses_required", "department"}
    if status == "bound":
        assert unsupported == []
    else:
        assert [row["text"] for row in unsupported] == ["CS 171"]


@pytest.mark.parametrize("stage", ["draft", "approve", "publish"])
def test_rule_release_requires_verified_title_and_degree_identity(
        db, collection, tmp_path, stage):
    from fastapi import HTTPException

    from app.programs.review_service import ProgramReviewService

    title = "Computer Science (BS)"
    identity = _ingest_catalog_file(db, collection, tmp_path, title, CS_BS)
    record = to_record(parse_program(title, CS_BS), catalog="Test Catalog",
                       source_url="https://example.test/catalog.pdf", first_page=3, last_page=4)
    record["source"] = identity
    path = tmp_path / "programs.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    import_programs(db, collection_id=collection, path=path)
    pid = program_id(collection, title)

    if stage == "draft":
        # The title says BS, but the source header reports 85. Parsing the title
        # as a fallback must not make the degree releasable.
        malformed = CS_BS.replace("DEGREE AWARDED BS", "DEGREE AWARDED 85")
        identity = _ingest_catalog_file(db, collection, tmp_path, title, malformed,
                                        name="malformed-degree.md")
        record = to_record(parse_program(title, malformed), catalog="Test Catalog",
                           source_url="https://example.test/catalog.pdf",
                           first_page=3, last_page=4)
        record["source"] = identity
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        import_programs(db, collection_id=collection, path=path)
        with pytest.raises(HTTPException, match="identity evidence"):
            ProgramReviewService.create_rule_draft(db, pid, None)
        return

    release = ProgramReviewService.create_rule_draft(db, pid, None)
    if stage == "publish":
        ProgramReviewService.approve_rule_release(db, release["release_id"], None)
    db.execute(
        "DELETE FROM program_field_evidence WHERE program_id = %s AND field = 'degree'", (pid,),
    )
    with pytest.raises(HTTPException, match="identity evidence"):
        if stage == "approve":
            ProgramReviewService.approve_rule_release(db, release["release_id"], None)
        else:
            ProgramReviewService.publish_rule_release(db, release["release_id"], None)


def test_rule_release_allows_unresolved_requirement_items_with_supported_identity(
        db, collection, tmp_path):
    from app.programs.review_service import ProgramReviewService

    title = "Computer Science (BS)"
    identity = _ingest_catalog_file(db, collection, tmp_path, title, CS_BS)
    projected = CS_BS.replace("• CS 170", "• CS 171")
    record = to_record(parse_program(title, projected), catalog="Test Catalog",
                       source_url="https://example.test/catalog.pdf", first_page=3, last_page=4)
    record["source"] = identity
    path = tmp_path / "programs.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert import_programs(db, collection_id=collection, path=path)["evidence_unresolved"] == 1

    pid = program_id(collection, title)
    release = ProgramReviewService.create_rule_draft(db, pid, None)
    assert ProgramReviewService.approve_rule_release(db, release["release_id"], None)["status"] == "approved"
    assert ProgramReviewService.publish_rule_release(db, release["release_id"], None)["status"] == "published"


@pytest.mark.parametrize("change", ["same", "changed", "removed", "unbound"])
def test_program_refresh_retains_released_rules(db, collection, tmp_path, change):
    from app.programs.review_service import ProgramReviewService

    title = "Computer Science (BS)"
    identity = _ingest_catalog_file(db, collection, tmp_path, title, CS_BS)
    record = to_record(parse_program(title, CS_BS), catalog="Test Catalog",
                       source_url="https://example.test/catalog.pdf", first_page=3, last_page=4)
    record["source"] = identity
    path = tmp_path / "programs.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    import_programs(db, collection_id=collection, path=path)
    pid = program_id(collection, title)
    release = ProgramReviewService.create_rule_draft(db, pid, None)
    ProgramReviewService.approve_rule_release(db, release["release_id"], None)
    ProgramReviewService.publish_rule_release(db, release["release_id"], None)
    db.commit()

    if change == "changed":
        record["items"][1]["text"] += " (review updated wording)"
    elif change == "unbound":
        record["source"] = {**identity, "content_sha256": "0" * 64}
    if change == "removed":
        # A genuinely removed program is a non-empty import that no longer
        # contains its title. An empty file is rejected before any retirement.
        other_title = "Other Program (BA)"
        other_text = CS_BS.replace("Computer Science (BS)", other_title)
        other_identity = _ingest_catalog_file(
            db, collection, tmp_path, other_title, other_text, name="other.md"
        )
        other = to_record(
            parse_program(other_title, other_text), catalog="Test Catalog",
            source_url="https://example.test/catalog.pdf", first_page=3, last_page=4,
        )
        other["source"] = other_identity
        path.write_text(json.dumps(other) + "\n", encoding="utf-8")
    else:
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    import_programs(db, collection_id=collection, path=path)

    retained = db.execute(queries.get("get_program_rule_release"), {
        "release_id": release["release_id"],
    }).fetchone()
    assert retained["rules_tree"] == release["rules_tree"]
    assert retained["status"] == ("published" if change == "same" else "archived")
    usable = db.execute(queries.get("get_current_rule_release"), {"program_id": pid}).fetchone()
    assert (usable is not None) == (change == "same")
    listed = db.execute(queries.get("list_programs"), {"collection_id": collection}).fetchall()
    active_ids = {row["program_id"] for row in listed}
    if change == "removed":
        assert pid not in active_ids
        assert [row["title"] for row in listed] == ["Other Program (BA)"]
    else:
        assert active_ids == {pid}


def test_alignment_steps_over_separator_gaps_but_never_long_holes():
    from uuid import uuid4

    from app.programs.binding import SourceChunk, SourceText

    def text(chunks):
        return SourceText([SourceChunk(uuid4(), None, start, start + len(body), body)
                           for start, body in chunks])

    # The chunker drops the newline between two locator regions from both chunks.
    joined = text([(0, "Choose any 4 courses"), (21, "at the 300 level.")])
    found = joined.find("Choose any 4 courses at the 300 level.")
    assert found == (0, 38) and len(joined.support(*found)) == 2
    holed = text([(0, "Choose any 4 courses"), (30, "at the 300 level.")])
    found = holed.find("Choose any 4 courses at the 300 level.")
    assert found is None or holed.support(*found) == ()


@pytest.mark.parametrize("text,subject,expected", [
    ("209 Perception and Action", "PSYC", ["PSYC 209"]),
    ("Ballet (221R, 321R)", "DANC", ["DANC 221R", "DANC 321R"]),
    ("one elective numbered 212 or higher", "PSYC", []),
    ("209 Perception and Action", None, []),
    ("300 or 400 level electives", "PSYC", []),
    ("A total of 128 academic hours", "PSYC", []),
    ("Psychology 209 and 212", "PSYC", ["PSYC 212"]),
    ("999 is not a course here", "PSYC", []),
], ids=["number_alone", "suffixed", "floor", "no_home_subject", "level", "hours",
        "already_named", "unknown_number"])
def test_a_bare_number_is_a_course_only_when_the_subject_has_it(text, subject, expected):
    from app.programs.importer import bare_course_mentions

    known = {"PSYC 209", "PSYC 212", "PSYC 128", "PSYC 300", "DANC 221R", "DANC 321R"}
    assert bare_course_mentions(text, subject, known, {"PSYC 209"} if "and 212" in text else set()
                                ) == expected


_TITLES = ["Computer Science (BS)", "Computer Science (BA)", "Biology (BS)", "Biology (BA)",
           "Applied Mathematics and Statistics (BS)", "Mathematics (BS)",
           "Neuroscience and Behavioral Biology (BS)", "Mathematics (Minor)",
           "Computer Science (Minor)", "Mathematics and Computer Science (BS)"]


@pytest.mark.parametrize(("text", "named"), [
    # Acronyms and short forms name a program, as research reads them (2026-11-21).
    ("Make a checklist for the CS BS.", ["Computer Science (BS)"]),
    ("AMS BS checklist", ["Applied Mathematics and Statistics (BS)"]),
    ("math BS tracker", ["Mathematics (BS)"]),
    # NBB contains "Biology (BS)"'s words; the longer title wins.
    ("NBB BS requirements", ["Neuroscience and Behavioral Biology (BS)"]),
    # A subject before a course number is a course, never a program.
    ("I took CS 170; make a checklist for the Biology BS.", ["Biology (BS)"]),
    ("Plan Math 111 then the bio BS", ["Biology (BS)"]),
    # Several programs come back in the order the request names them.
    ("Compare the CS BS and the Biology BS", ["Computer Science (BS)", "Biology (BS)"]),
    ("Make a checklist for my major.", []),
    # A title is named in one place, not from words spread across the question.
    ("I'm a CS BS student who took MATH 111. Can I add a math minor too?",
     ["Computer Science (BS)", "Mathematics (Minor)"]),
    ("I'm in the CS BS but I keep thinking about switching over to the Biology BS instead",
     ["Computer Science (BS)", "Biology (BS)"]),
])
def test_program_names_in_a_request(text, named):
    from app.programs.naming import program_named_in, programs_named_in

    assert programs_named_in(text, _TITLES) == named
    # One program is "the" program only when it is the only one named.
    assert program_named_in(text, _TITLES) == (named[0] if len(named) == 1 else None)


@pytest.mark.parametrize(("text", "named"), [
    # A program named by subject alone is a major, both degrees where both exist.
    ("can i finish applied math and statistics in 2 years",
     ["Applied Mathematics and Statistics (BS)"]),
    ("I'm a computer science major; can I finish in 3 semesters?",
     ["Computer Science (BS)", "Computer Science (BA)"]),
    # A minor is meant only when the request says minor; none here is one.
    ("can I finish the biology minor in 2 semesters", []),
    ("Make a checklist for my major.", []),
])
def test_program_names_without_a_degree(text, named):
    from app.programs.naming import programs_named_by_subject

    assert programs_named_by_subject(text, _TITLES) == named
