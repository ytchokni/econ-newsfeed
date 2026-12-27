"""Causes of what the first repair of the 20-27 Dec 2026 spot-check left:
short titles that end a neighbour's entry, talks on HAL CVs, commissioned
studies as journal outcomes, summary labels in titles and invented accents."""
import sys
from pathlib import Path

import pytest

from backend.database.identity import _norm_text
from backend.pipeline.paper_saver import _PageText, page_spelling
from backend.pipeline.publication import _mostly_non_latin, clean_title
from backend.pipeline.section_filter import demote_hal_talks, drop_neighbour_decisions
from backend.publication_rules import _is_meeting, is_journal_venue, status_change_suppression_reason

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import repair_spot_check_20261227 as repair  # noqa: E402

FILLER = " Research. Working papers. Publications and teaching materials for students of economics." * 4


def _page(text):
    page = _PageText(None, "")
    page._text, page._judged = _norm_text(text), not _mostly_non_latin(text)
    page._raw = " ".join(text.split()).casefold()
    return page


# ── A decision in the entry above ───────────────────────────────────────────

def _claims(neighbour):
    return [{"title": "Sample Bias in Decompositions of Economic Dynamics", "status": "revise_and_resubmit", "venue": None},
            {"title": neighbour, "status": None}]


@pytest.mark.parametrize("above, neighbour, status", [
    # A short title is also a phrase in a line that belongs to this paper
    ("New version on Social Mobility and firm growth (revise and resubmit)", "Social Mobility", "revise_and_resubmit"),
    ("Geography and the Technique Effect with Kevin Andrew (revise and resubmit)", "Geography and the Technique Effect", None),
    ("Why Do Firms Pollute? Evidence with Kevin Andrew (revise and resubmit)", "Why Do Firms Pollute?", None),
])
def test_only_a_title_long_enough_marks_the_entry_above(above, neighbour, status):
    html = f"<ul><li>{above}</li><li>Sample Bias in Decompositions of Economic Dynamics, with N. Najjar</li></ul>"
    assert drop_neighbour_decisions(_claims(neighbour), html)[0]["status"] == status


# ── Talks on a HAL CV ───────────────────────────────────────────────────────

HAL = "https://cv.hal.science/pascal-da-costa"
TALK = "What do people value? Managing ecosystem service trade-offs"


def _hal(**lists):
    return "".join(f'<div class="collapse" id="{k}"><table><tr><td><h3><span>{t}</span></h3></td></tr></table></div>'
                   for k, titles in lists.items() for t in titles)


def _pub(title=TALK, status="published", venue="European Society for Ecological Economics (ESEE)"):
    return {"title": title, "status": status, "venue": venue}


def test_a_hal_talk_is_not_published():  # 738283
    pubs = demote_hal_talks([_pub(), _pub("Nuclear cogeneration", venue="Energy Policy")],
                            _hal(ART=["Nuclear cogeneration"], COMM=[TALK]), HAL)
    assert [(p["status"], p["venue"]) for p in pubs] == [("working_paper", None), ("published", "Energy Policy")]


@pytest.mark.parametrize("html, url, pub", [
    (_hal(ART=[TALK], COMM=[TALK]), HAL, _pub()),                                     # also a journal article
    (_hal(COMM=[TALK]), HAL, _pub(venue="IAEE Proceedings Series")),                  # printed in proceedings
    (_hal(COMM=[TALK]), HAL, _pub(venue="Proc. Material Research Society (E-MRS) meeting")),  # 738323
    (_hal(COMM=[TALK]), HAL, _pub(venue="26th European Conference on Artificial Intelligence (ECAI 2023)")),
    (_hal(COMM=["Another talk"]), HAL, _pub()),                                       # not found
    (_hal(COMM=[TALK]), "https://example.edu/cv", _pub()),                            # not a HAL CV
    (_hal(COMM=[TALK]), HAL, _pub(status="working_paper", venue=None)),
    (None, HAL, _pub()),
])
def test_other_items_keep_their_status(html, url, pub):
    assert demote_hal_talks([pub], html, url) == [pub]


# ── Venues, titles, names ───────────────────────────────────────────────────

@pytest.mark.parametrize("venue, journal", [
    ("European Parliament, Economic Governance and EMU Scrutiny Unit (EGOV), Study", False),     # event 19495
    ("Joint conference of the European Society for the History of Economic Thought (ESHET)", False),
    ("45th Nordic Health Economists' Study Group Meeting", False),
    ("60th ERSA Congress", False),
    ("Journées de méthodologie statistique de l'INSEE", False),
    ("VIIème congrès de l'Afep", False),
    ("Colloque SFER 1999", False),
    ("10th International Symposium on Transport Network Resilience (INSTR)", False),            # event 18831
    ("Measuring Progress Annual Workshop", False),                                              # event 17718
    ("Transportation Research Board (TRB) Annual Meeting", False),
    ("Joint Statistical Meetings", False),
    ("SFC 2023, Société francophone de classification, Jul 2023, Strasbourg, France", False),   # 661729
    ("Congress & the Presidency", True),
    ("Congress and the Presidency", True),
    ("History Workshop Journal", True),
    ("Meeting Globalization's Challenges, Princeton University Press", True),
    ("Social Networks: A Nobel Symposium edited by Tommy Anderson, Oxford University Press", True),
    ("Economic Theory (Symposium on Dynamic Contracts)", True),
    ("Energy Policy, May 2024, 103248", True),
    ("Energy Policy, May 2024, pp. 3-9", True),
    ("Proc. Material Research Society (E-MRS) meeting", True),                                  # 738323
    ("ACM Symposium on Theory of Computing", True),
    ("Workshop on Internet and Network Economics (WINE)", True),
    ("Parliamentary Affairs", True),
    ("Proceedings of the Thirty-Fifth International Joint Conference on Artificial Intelligence", True),
    ("International Conference on Learning Representations (ICLR)", True),
])
def test_a_commissioned_study_or_meeting_is_no_journal(venue, journal):
    assert is_journal_venue(venue) is journal
    assert (status_change_suppression_reason("published", venue, 2026, 2026) is None) is journal


@pytest.mark.parametrize("title, clean", [
    ("Key Insights | Letting the Elephant Dance: Unlocking Exports", "Letting the Elephant Dance: Unlocking Exports"),  # 441644
    ("Key takeaways | Trade in Services", "Trade in Services"),
    ("Key Insights from Two Decades of Trade", "Key Insights from Two Decades of Trade"),
    ("España | Observatorio fiscal", "España | Observatorio fiscal"),
])
def test_a_summary_label_is_not_part_of_the_title(title, clean):
    assert clean_title(title) == clean


@pytest.mark.parametrize("name, text, saved", [
    ("Krûger", "by L. Kruger, S. Jha, and D. Boneh", "Kruger"),             # 728424
    ("García-Peñalosa", "Cecilia Garcia-Peñalosa", "Garcia-Peñalosa"),
    ("Krüger", "by L. Krüger", "Krüger"),
    ("Krüger", "by L. Kruger and M. Krüger", "Krüger"),
    ("Krüger", "by L. Kru\u0308ger", "Krüger"),                              # the same letter, written in two
    ("Müller", "with K. Mueller", "Müller"),
    ("Sørensen", "with P. Sorensen", "Sørensen"),                           # no accent, a letter of its own
    ("Krüger", "with somebody else", "Krüger"),
])
def test_an_accent_the_page_does_not_have_is_dropped(name, text, saved):
    assert page_spelling(name, _page(text + FILLER)) == saved


def test_spelling_is_left_alone_on_a_page_that_cannot_be_judged():
    assert page_spelling("Krûger", _page("L. Kruger")) == "Krûger"


# ── Merging a garbled title into the right paper ────────────────────────────

def _a(i, first, last, tracked=False):
    return {"id": i, "first_name": first, "last_name": last, "tracked": tracked}


FEHR = _a(1, "Ernst", "Fehr", True)


@pytest.mark.parametrize("keep, dup, entry, add, drop_keep, drop_dup", [
    # The same person, once with a name the markup cut or a letter off
    ([_a(2, "Michael W. L.", "Elsby", True)], [_a(3, "Michael W. L.", "Elsb y")], "Michael W. L. Elsb y", [], [], [3]),
    ([_a(2, "Carlos", "Carrillo-Tudela", True)], [_a(3, "Ca rrillo-T udela", "Ca rlos")], "", [], [], [3]),
    ([_a(2, "Marcus", "Holmund")], [_a(3, "Marcus", "Holmlund")], "with Marcus Holmlund", [], [], [3]),
    # The tracked record of one person takes the place of the untracked one
    ([_a(2, "Lelys", "Dinarte", False)], [_a(3, "Lelys I.", "Dinarte", True)], "Lelys Dinarte", [3], [2], []),
    ([_a(2, "Jinyoung", "Hahn")], [_a(3, "Jinyong", "Hahn", True)], "", [3], [2], []),
    # The page's owner is an author; "Kaishu Wu" (paper 302492) is not in the entry
    ([FEHR, _a(2, "Kaishu", "Wu")], [_a(9, "Keyu", "Wu", True)], "with Ernst Fehr", [9], [2], []),
    ([FEHR, _a(2, "Kaishu", "Wu", True)], [_a(9, "Keyu", "Wu", True)], "with Ernst Fehr", [9], [], []),
    # Not in the entry, a look-alike of someone listed, a placeholder, no name
    ([FEHR], [_a(3, "Britta", "Augsburg")], "with Ernst Fehr", [], [], [3]),
    ([_a(2, "Andrea", "Morrison", True)], [_a(3, "Alanna C.", "Morrison")], "A. C. Morrison", [], [], [3]),
    ([FEHR], [_a(3, "Buonanno", "Null")], "Buonanno and Fehr", [], [], [3]),
    ([FEHR], [_a(3, "Chun Chechi", "Spatially Targeted Policies and Values")],
     "Chun Chechi Spatially Targeted Policies and Values", [], [], [3]),
    # A co-author the paper lacks
    ([FEHR], [FEHR, _a(3, "Stefano", "Castriota")], "with Stefano Castriota", [3], [], []),
])
def test_authors_of_a_garbled_duplicate(keep, dup, entry, add, drop_keep, drop_dup):
    plan = repair.plan_authors(keep, dup, _norm_text(entry), owners={9})
    assert {k: [a["id"] for a in v] for k, v in plan.items()} == {"add": add, "drop_keep": drop_keep, "drop_dup": drop_dup}


def test_only_the_text_around_the_title_counts():  # Gollier wrote another paper on the page
    page = _norm_text("Discounting the Future with Christian Gollier. " + FILLER * 3 + " Clean Energy, Clean Politics with Joan Lee")
    entry = repair._entry(["Clean Energy, Clean Politics"], page)
    assert "joan lee" in entry and "gollier" not in entry


def test_a_reviewed_decision_overrides_the_plan():
    keep, dup = [FEHR, _a(2, "Xi", "Zhang", True)], [FEHR, _a(3, "Xin", "Zhang", True), _a(4, "Joan", "Lee")]
    plan = repair.plan_authors(keep, dup, _norm_text("with Joan Lee"))
    plan = repair.apply_override(plan, {"add": {3}, "skip": {4}, "drop_keep": {2}}, keep, dup)
    assert {k: [a["id"] for a in v] for k, v in plan.items()} == {"add": [3], "drop_keep": [2], "drop_dup": [4]}


def test_ranked_journals_are_no_meetings():
    from backend.database.repec_top50 import REPEC_TOP50
    names = [n for _, name, aliases in REPEC_TOP50 for n in (name, *aliases)]
    assert len(names) >= 50 and [n for n in names if _is_meeting(n)] == []


def test_overrides_leave_excluded_records_alone():
    named = {i for o in repair.AUTHOR_OVERRIDES.values() for ids in o.values() for i in ids}
    assert repair.EXCLUDED_RESEARCHERS == {23392, 41349, 41598}
    assert not repair.EXCLUDED_RESEARCHERS & (named | set(repair.AUTHOR_RENAMES))
