"""The site never shows a journal abbreviation ("JOLE", "ReStud", "AEJ: Macro")."""
from unittest.mock import patch

import pytest

from backend.api import _format_feed_event, _format_publication
from backend.database.journal_names import (
    JOURNAL_ABBREVIATIONS,
    display_venue,
    full_name_for,
    journal_filter_keys,
)
from backend.database.top_presets import journal_key
from backend.digest import _event_label


@pytest.mark.parametrize(("stored", "shown"), [
    ("JOLE", "Journal of Labor Economics"),
    ("JoLE", "Journal of Labor Economics"),
    ("ReStud", "The Review of Economic Studies"),
    ("REStud", "The Review of Economic Studies"),
    ("RESTAT", "The Review of Economics and Statistics"),
    ("QJE", "The Quarterly Journal of Economics"),
    ("AER", "American Economic Review"),
    ("AEJ: Macroeconomics", "American Economic Journal: Macroeconomics"),
    ("AEJ:Macro", "American Economic Journal: Macroeconomics"),
    ("AEJ Applied", "American Economic Journal: Applied Economics"),
    ("AEJ: Policy", "American Economic Journal: Economic Policy"),
    ("JPE Micro", "Journal of Political Economy Microeconomics"),
    ("JPE: Macro", "Journal of Political Economy Macroeconomics"),
    ("AER P&P", "AEA Papers and Proceedings"),
    ("J FINANC QUANT ANAL", "Journal of Financial and Quantitative Analysis"),
    ("Econ. Inq.", "Economic Inquiry"),
    ("JEBO", "Journal of Economic Behavior & Organization"),
    ("PNAS", "Proceedings of the National Academy of Sciences"),
    # Prefixes and citation detail stay; only the abbreviation is written out.
    ("Forthcoming, QJE", "Forthcoming, The Quarterly Journal of Economics"),
    ("forthcoming in the QJE", "forthcoming in the Quarterly Journal of Economics"),
    ("QJE, 2024, 139(2)", "The Quarterly Journal of Economics, 2024, 139(2)"),
    ("JME 2025", "Journal of Monetary Economics 2025"),
    ("CEPR DP 123; QJE", "CEPR DP 123; The Quarterly Journal of Economics"),
    # A bracketed abbreviation of the same journal is dropped.
    ("Review of Financial Studies (RFS)", "Review of Financial Studies"),
    ("Review of Financial Studies (RFS), 2024", "Review of Financial Studies, 2024"),
    ("Journal of Law, Economics, and Organization (JLEO)",
     "Journal of Law, Economics, and Organization"),
    ("PNAS (Proceedings of the National Academy of Sciences)",
     "Proceedings of the National Academy of Sciences"),
    ("JEEM: Journal of Environmental Economics and Management",
     "Journal of Environmental Economics and Management"),
])
def test_abbreviations_are_written_out(stored, shown):
    assert display_venue(stored) == shown


@pytest.mark.parametrize("venue", [
    None,
    "",
    "Journal of Labor Economics",
    "Quarterly Journal of Economics",
    "Econometrica",
    # Official titles and other names that merely contain capitals.
    "PNAS Nexus",
    "ILR Review",
    "IMF Economic Review",
    "LABOUR",
    "JCMS: Journal of Common Market Studies",
    "CESifo WP 10865",
    "NBER Working Paper 31234",
    "Journal of Finance: Insights and Perspectives",
    # Ambiguous abbreviations are left alone.
    "JLE",
    "JAE",
    "CJE",
    "ET",
    "JCE",
    "ET, forthcoming",
    # Short abbreviations count only in capitals: these are words.
    "Red",
    "Te",
    "red",
    "Jet",
    "Ej",
    "Res",
    # A bracket naming another journal is not dropped.
    "Journal of Finance (RFS)",
])
def test_everything_else_is_left_as_stored(venue):
    assert display_venue(venue) == venue


@pytest.mark.parametrize(("full", "abbreviations"), JOURNAL_ABBREVIATIONS)
def test_every_listed_abbreviation_shows_its_full_title(full, abbreviations):
    assert display_venue(full) == full
    for abbreviation in abbreviations:
        assert display_venue(abbreviation) == full
        assert display_venue(abbreviation.upper()) == full
        if 2 <= len(abbreviation) <= 3:
            assert display_venue(abbreviation.capitalize()) == abbreviation.capitalize()
        assert full_name_for(abbreviation) == full
        assert journal_key(abbreviation) in journal_filter_keys(full)
        assert journal_filter_keys(abbreviation) == journal_filter_keys(full)


def test_full_titles_are_not_abbreviations():
    for full, _ in JOURNAL_ABBREVIATIONS:
        assert full == full.strip()
        assert any(len(word) > 4 for word in full.split()), full


def test_unlisted_names_filter_on_their_own_key():
    assert journal_filter_keys("Journal of Finance: Insights and Perspectives") == [
        "journal of finance insights and perspectives",
    ]
    assert journal_filter_keys("  ..  ") == []


def _row(**overrides):
    row = {
        "id": 1, "paper_id": 1, "title": "T", "year": "2025", "venue": "JOLE",
        "source_url": "https://x.org", "discovered_at": None, "status": "accepted",
        "event_id": 9, "event_type": "status_change", "created_at": None,
        "event_venue": "Forthcoming, ReStud",
    }
    return {**row, **overrides}


def test_api_responses_carry_full_names():
    publication = _format_publication(_row(), [])
    event = _format_feed_event(_row(), [])

    assert publication["venue"] == "Journal of Labor Economics"
    assert event["venue"] == "Journal of Labor Economics"
    assert event["event_venue"] == "Forthcoming, The Review of Economic Studies"


def test_publications_endpoint_names_an_abbreviated_journal_filter(client):
    with (
        patch("backend.api.search_feed_events", return_value=([], 0)) as search,
        patch("backend.api.get_authors_for_papers", return_value={}),
        patch("backend.api.get_coauthors_for_papers", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
    ):
        response = client.get("/api/publications?journal=JOLE")

    body = response.json()
    assert response.status_code == 200
    # The filter itself is passed on as given; the SQL groups the spellings.
    assert search.call_args.kwargs["journal"] == "JOLE"
    assert body["journal"] == "JOLE"
    assert body["journal_name"] == "Journal of Labor Economics"


def test_publications_endpoint_without_journal_names_none(client):
    with (
        patch("backend.api.search_feed_events", return_value=([], 0)),
        patch("backend.api.get_authors_for_papers", return_value={}),
        patch("backend.api.get_coauthors_for_papers", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
    ):
        body = client.get("/api/publications").json()

    assert body["journal"] is None
    assert body["journal_name"] is None


def test_digest_names_the_journal_in_full():
    label = _event_label([
        {"event_type": "status_change", "old_status": "working_paper",
         "new_status": "accepted", "venue": "ReStud"},
    ])

    assert label.endswith("at The Review of Economic Studies")


def test_report_counts_rows_per_abbreviation():
    from scripts.report_journal_abbreviations import summarize

    result = summarize({
        "papers": [("JOLE", 3), ("Journal of Labor Economics", 9), ("CESifo WP", 2),
                   ("Review of Financial Studies (RFS)", 1)],
        "feed_events": [("JoLE, 2025", 2), ("NBER WP 1; ReStud", 1)],
    })
    counts = result["counts"]

    assert counts[("Journal of Labor Economics", "jole")] == {"papers": 3, "feed_events": 2}
    assert counts[("The Review of Economic Studies", "restud")] == {"feed_events": 1}
    assert counts[("The Review of Financial Studies", "review of financial studies rfs")] == {"papers": 1}
    assert len(counts) == 3


@pytest.mark.parametrize(("stored", "shown"), [
    ("Journal of Applied Econometrics (JAE)", "Journal of Applied Econometrics"),
    ("Journal of Labor Economics (JLE), 2024", "Journal of Labor Economics, 2024"),
    ("The Journal of Law and Economics (JLE)", "The Journal of Law and Economics"),
    ("J ECONOMETRICS", "Journal of Econometrics"),
    ("REV ASSET PRICING STUD", "The Review of Asset Pricing Studies"),
])
def test_ambiguous_abbreviations_are_dropped_next_to_the_full_name(stored, shown):
    assert display_venue(stored) == shown


def test_ambiguous_abbreviations_group_only_with_the_full_name():
    assert "journal of labor economics jle" in journal_filter_keys("Journal of Labor Economics")
    assert "jle" not in journal_filter_keys("Journal of Labor Economics")
    assert journal_filter_keys("JLE") == ["jle"]


@pytest.mark.parametrize(("stored", "shown"), [
    ("RED", "Review of Economic Dynamics"),
    ("TE", "Theoretical Economics"),
    ("JoE", "Journal of Econometrics"),
    ("JOE", "Journal of Econometrics"),
    ("Forthcoming, TE", "Forthcoming, Theoretical Economics"),
    ("QJE.", "The Quarterly Journal of Economics"),
    ("Econometric Theory (ET)", "Econometric Theory"),
    ("Economic Theory (ET), 2025", "Economic Theory, 2025"),
    ("Journal of Cultural Economics (JCE)", "Journal of Cultural Economics"),
    ("Journal of Comparative Economics (JCE)", "Journal of Comparative Economics"),
    # JME and JIE alone are Monetary and International Economics; the full
    # name beside them can say otherwise.
    ("JME", "Journal of Monetary Economics"),
    ("JIE", "Journal of International Economics"),
    ("JME (Journal of Mathematical Economics)", "Journal of Mathematical Economics"),
    ("Journal of Mathematical Economics (JME)", "Journal of Mathematical Economics"),
    ("JIE (Journal of Industrial Economics)", "The Journal of Industrial Economics"),
    ("Journal of Industrial Economics (JIE), 2024", "Journal of Industrial Economics, 2024"),
])
def test_review_cases(stored, shown):
    assert display_venue(stored) == shown


def test_et_and_jce_group_only_next_to_the_full_name():
    assert journal_filter_keys("ET") == ["et"]
    assert journal_filter_keys("JCE") == ["jce"]
    assert "et" not in journal_filter_keys("Econometric Theory")
    assert "econometric theory et" in journal_filter_keys("Econometric Theory")
    assert "economic theory et" in journal_filter_keys("Economic Theory")
    assert "jce" not in journal_filter_keys("Journal of Cultural Economics")


def test_jme_alone_stays_with_monetary_economics():
    assert "jme" in journal_filter_keys("Journal of Monetary Economics")
    assert "jme" not in journal_filter_keys("Journal of Mathematical Economics")
    assert "journal of mathematical economics jme" in journal_filter_keys(
        "Journal of Mathematical Economics")
