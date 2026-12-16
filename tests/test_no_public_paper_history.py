"""A paper's history is not published.

When we found a paper, its earlier statuses and when it changed status (an
R&R, say) stay in the database for the pipeline and admin views, but no
public answer carries them: the Atom feed and the paper sitemap included.
"""
import re
from datetime import datetime
from unittest.mock import patch

from backend.api import _build_atom_feed, _format_feed_event


def _row(**overrides):
    row = {
        "event_id": 7, "event_type": "status_change", "paper_id": 3,
        "old_status": "working_paper", "new_status": "revise_and_resubmit",
        "old_title": "An Older Title", "new_title": "Names and Assimilation",
        "created_at": datetime(2026, 3, 20, 12, 0), "title": "Names and Assimilation",
        "year": "2026", "venue": "Econometrica", "source_url": "https://example.com/p",
        "discovered_at": datetime(2025, 1, 2, 3, 4), "status": "revise_and_resubmit",
        "draft_url": None, "draft_url_status": "unchecked", "abstract": None, "doi": None,
        "event_venue": "Econometrica", "event_source_url": "https://example.com/p",
    }
    row.update(overrides)
    return row


def test_feed_item_carries_only_the_current_state():
    item = _format_feed_event(_row(), [])
    for private in ("discovered_at", "event_date", "old_status", "old_title", "new_title"):
        assert private not in item
    assert item["new_status"] == "revise_and_resubmit"
    assert item["event_venue"] == "Econometrica"


def test_atom_entries_have_no_event_time_and_no_earlier_status():
    items = [
        _format_feed_event(_row(), [{"id": 1, "first_name": "Ran", "last_name": "Abramitzky"}]),
        _format_feed_event(_row(event_id=8, event_type="new_paper", old_status=None,
                                new_status="working_paper", created_at=datetime(2026, 3, 1)), []),
    ]
    xml = _build_atom_feed(items, "https://api.example/api/feed.xml")
    assert "2026-03-20" not in xml and "2026-03-01" not in xml and "2025-01-02" not in xml
    assert "→" not in xml and "working paper →" not in xml.lower()
    assert "Revise and resubmit | Econometrica" in xml
    assert "New paper" in xml
    # Every <updated> is the hour the feed was built.
    stamps = set(re.findall(r"<updated>([^<]+)</updated>", xml))
    assert len(stamps) == 1
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:00:00Z", stamps.pop())


def test_paper_sitemap_has_no_lastmod():
    from backend.database import sitemap

    with patch.object(sitemap, "fetch_all", return_value=[{"id": 1, "lastmod": None}]) as fetch:
        rows = sitemap.get_sitemap_papers(0, 10)
    sql = fetch.call_args.args[0]
    assert "discovered_at" not in sql and "feed_events" not in sql
    assert rows == [{"id": 1, "lastmod": None}]
