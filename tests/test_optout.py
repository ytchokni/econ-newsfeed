"""Researcher opt-out: tombstone checks, crawl/extraction exclusion, removal, crawler identity."""
import json
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.robotparser import RobotFileParser

import pytest

import backend.optout as optout
from backend.discovery.mining_store import source_key
from backend.database import optouts
from backend.database.optouts import full_name_hash, name_hash, url_hash, url_key_hash


# ---------------------------------------------------------------------------
# Tombstone hashing
# ---------------------------------------------------------------------------

def test_name_hash_ignores_case_whitespace_and_unicode_form():
    assert name_hash("José", "García") == name_hash(" JOSÉ ", "garcía")
    assert name_hash("Jane", "Doe") == full_name_hash("jane   doe")
    assert name_hash("Jane", "Doe") != name_hash("Jane", "Dough")


def test_url_key_hash_matches_aliases_but_url_hash_is_exact():
    assert url_key_hash("https://www.janedoe.example/papers/") == url_key_hash("https://janedoe.example/papers")
    assert url_hash("https://janedoe.example/") != url_hash("https://janedoe.example")
    assert url_key_hash("not a url") is None


def test_url_optout_query_checks_exact_and_alias():
    sql, params = optouts.url_optout_query("https://www.janedoe.example/")
    assert "url_hash = %s OR url_key_hash = %s" in sql
    assert params == (url_hash("https://www.janedoe.example/"), url_key_hash("https://janedoe.example"))


# ---------------------------------------------------------------------------
# Crawl and extraction never touch opted-out URLs, whatever their is_active
# ---------------------------------------------------------------------------

def test_crawl_list_excludes_opted_out_urls_including_too_large_rechecks():
    from backend.researcher import Researcher
    with patch("backend.researcher.fetch_all", return_value=[]) as fetch:
        Researcher.get_all_researcher_urls()
    sql, recheck_sql = (" ".join(c.args[0].split()) for c in fetch.call_args_list)
    assert "researcher_optout_urls" in sql and "SHA2(ru.url, 256)" in sql
    # The opt-out guard applies to every way a URL becomes eligible: active,
    # a response_too_large / login_required URL due for its recheck, or a URL
    # deactivated after repeated failures due for its recheck (a successful
    # recheck reactivates it).
    where = sql.split(" WHERE ", 1)[1]
    assert where.startswith("(ru.is_active = TRUE OR (ru.deactivation_reason IN (")
    assert "'response_too_large'" in where and "'login_required'" in where
    assert where.index("researcher_optout_urls") > where.index("INTERVAL %s DAY))")
    assert ") AND NOT EXISTS" in where
    recheck_where = recheck_sql.split(" WHERE ", 1)[1]
    assert recheck_where.startswith("ru.is_active = FALSE AND ru.deactivation_reason = %s")
    assert "DAY AND NOT EXISTS (SELECT 1 FROM researcher_optout_urls" in recheck_where


def test_extraction_queue_excludes_opted_out_urls():
    from backend.database.researchers import get_urls_needing_extraction
    with patch("backend.database.researchers.fetch_all", return_value=[]) as fetch:
        get_urls_needing_extraction((5,))
    sql = fetch.call_args.args[0]
    assert "researcher_optout_urls" in sql and "SHA2(ru.url, 256)" in sql
    assert sql.index("researcher_optout_urls") < sql.index("ORDER BY")


# ---------------------------------------------------------------------------
# Re-adding is refused
# ---------------------------------------------------------------------------

def _optout_hit_for(sql, params=None):
    return {"hit": 1} if "researcher_optouts" in sql or "researcher_optout_urls" in sql else None


def test_coauthor_extraction_does_not_recreate_opted_out_researcher():
    from backend.database.researchers import get_researcher_id
    with patch("backend.database.researchers.fetch_one", side_effect=_optout_hit_for), \
         patch("backend.database.researchers.fetch_all", return_value=[]), \
         patch("backend.database.researchers.execute_query") as execute:
        assert get_researcher_id("Jane", "Doe") is None
    assert not any("INSERT INTO researchers" in c.args[0] for c in execute.call_args_list)


def test_new_researcher_still_created_when_not_opted_out():
    from backend.database.researchers import get_researcher_id
    with patch("backend.database.researchers.fetch_one", return_value=None), \
         patch("backend.database.researchers.fetch_all", return_value=[]), \
         patch("backend.database.researchers.execute_query", return_value=41) as execute:
        assert get_researcher_id("Jane", "Doe") == 41
    assert "INSERT INTO researchers" in execute.call_args.args[0]


def test_add_researcher_url_refuses_opted_out_url():
    from backend.database.researchers import add_researcher_url
    with patch("backend.database.researchers.fetch_one", side_effect=_optout_hit_for), \
         patch("backend.database.researchers.execute_query") as execute:
        add_researcher_url(3, "HOME", "https://www.janedoe.example/")
    execute.assert_not_called()


def test_add_researcher_url_inserts_other_urls():
    from backend.database.researchers import add_researcher_url
    with patch("backend.database.researchers.fetch_one", return_value=None), \
         patch("backend.database.researchers.fetch_all", return_value=[]), \
         patch("backend.database.researchers.execute_query") as execute:
        add_researcher_url(3, "HOME", "https://bob.example/")
    assert "INSERT IGNORE INTO researcher_urls" in execute.call_args.args[0]


def test_searlo_approval_goes_through_the_miner_store_guard():
    """Admin approval delegates to the miner store, whose enqueue/_preflight
    refuse opted-out names and URLs (tests/test_mining_store.py)."""
    from backend.database import discoveries
    with patch("backend.discovery.searlo_review.approve_one",
               return_value={"approved": False, "reason": "URL belongs to a researcher who opted out"}) as approve, \
         patch("backend.database.researchers.execute_query") as insert:
        result = discoveries.approve_discovery(9)
    approve.assert_called_once_with(9)
    insert.assert_not_called()
    assert result["approved"] is False


def _blocked_by(stored_first, stored_last, first, last):
    """Evaluate name_optout_query against a tombstone for stored_first/stored_last."""
    full = {name_hash(stored_first, stored_last)}
    variants = set(optouts.name_variant_hashes(stored_first, stored_last))
    sql, params = optouts.name_optout_query(first, last)
    if params[0] in full:
        return True
    pairs = list(zip(params[1::2], params[2::2]))
    assert sql.count("(kind = %s AND name_hash = %s)") == len(pairs)
    return any(pair in variants for pair in pairs)


@pytest.mark.parametrize("first,last,blocked", [
    ("Ada Maria", "Optout", True),     # exact
    ("Ada M.", "Optout", True),        # same first given name, middle initial
    ("Ada", "Optout", True),           # middle name dropped
    ("A.", "Optout", True),            # initial only
    ("A. M.", "Optout", True),         # initials only
    ("Ádá", "OPTOUT", True),           # accents and case
    ("Anna", "Optout", False),         # different person, same initial
    ("B.", "Optout", False),           # different initial
    ("Ada", "Other", False),           # different last name
])
def test_name_variants_of_opted_out_researcher_are_refused(first, last, blocked):
    assert _blocked_by("Ada Maria", "Optout", first, last) is blocked


def test_initials_only_opt_out_refuses_any_first_name_with_that_initial():
    assert _blocked_by("A.", "Optout", "Anna", "Optout")
    assert not _blocked_by("A.", "Optout", "Bob", "Optout")


def test_variant_tombstone_is_hash_only():
    rows = optouts.name_variant_hashes("Ada Maria", "Optout")
    assert {k for k, _ in rows} == {"initial", "given"}
    assert all(len(h) == 64 and "optout" not in h for _, h in rows)


# ---------------------------------------------------------------------------
# opt_out_researcher
# ---------------------------------------------------------------------------

class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rows = []
        self.lastrowid = 0

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        self.db.calls.append((q, params))
        if q.startswith("SELECT id, first_name, last_name, openalex_author_id FROM researchers"):
            self.rows = [self.db.person] if self.db.person else []
        elif q.startswith("SELECT id, url, page_type FROM researcher_urls"):
            self.rows = self.db.urls
        elif q.startswith("SELECT a.publication_id"):
            self.rows = self.db.papers
        elif q.startswith("SELECT id, researcher_id, name, url, source_url, urls, evidence FROM site_mining_candidates"):
            # With host patterns any row may match (exact matching is in Python).
            self.rows = [{"evidence": "{}", **c} for c in self.db.candidates
                         if len(params) > 1 or c["researcher_id"] in (None, params[0])]
        elif q.startswith("SELECT id, source_url, evidence FROM site_mining_candidates WHERE source_url LIKE"):
            # The host pre-filter; exact matching is in Python.
            self.rows = [{"evidence": "{}", **c} for c in self.db.candidates]
        elif q.startswith("SELECT researcher_id, url FROM researcher_urls WHERE researcher_id <> %s"):
            self.rows = self.db.others
        elif "information_schema.tables" in q:
            self.rows = [{"n": 1}]
        elif q.startswith("INSERT INTO researcher_optouts"):
            self.lastrowid = 77
        self.rows = list(self.rows)

    def executemany(self, sql, seq):
        self.db.calls.append((" ".join(sql.split()), list(seq)))

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, person=True):
        self.calls = []
        self.person = ({"id": 5, "first_name": "Jane", "last_name": "Doe",
                        "openalex_author_id": "A123"} if person else None)
        self.urls = [
            {"id": 1, "url": "https://janedoe.example/", "page_type": "HOME"},
            {"id": 2, "url": "https://janedoe.example/papers", "page_type": "PUBLICATIONS"},
        ]
        self.papers = [{"id": 10, "shared": 0}, {"id": 11, "shared": 1}, {"id": 12, "shared": 0}]
        ideas = "https://ideas.repec.org/e/pdo1.html"
        self.candidates = [
            # Her own candidate (with her IDEAS profile as source).
            {"id": 1, "researcher_id": 5, "name": "Jane Doe", "url": "https://janedoe.example/",
             "source_url": ideas, "urls": "[]"},
            # Unknown-person rows: an alias of her page, her name, her page in a bundle.
            {"id": 2, "researcher_id": None, "name": "J. Doe", "url": "http://www.janedoe.example/papers/",
             "source_url": "https://bob.example/", "urls": None},
            {"id": 3, "researcher_id": None, "name": "jane  DOE", "url": "https://other.example/",
             "source_url": "https://bob.example/", "urls": None},
            # Bundles for someone else listing her page: kept, without her pages.
            {"id": 4, "researcher_id": None, "name": "Lab", "url": "https://lab.example/",
             "source_url": "https://bob.example/",
             "urls": json.dumps([{"url": "https://janedoe.example/", "page_type": "HOME"}]),
             "evidence": json.dumps({"checks": [{"url": "https://lab.example/"},
                                                {"url": "https://janedoe.example/"}],
                                     "anchor": "https://janedoe.example/papers"})},
            {"id": 9, "researcher_id": 9, "name": "Bob Smith", "url": "https://bob.example/cv",
             "source_url": "https://econ.example/people",
             "urls": json.dumps([{"url": "https://bob.example/cv", "page_type": "HOME"},
                                 {"url": "http://janedoe.example/", "page_type": "HOME"}])},
            # Another researcher's candidate proposing her page as its url: deleted.
            {"id": 10, "researcher_id": 9, "name": "Bob Smith", "url": "https://www.janedoe.example/",
             "source_url": "https://econ.example/people", "urls": None},
            # Found on her page, about someone else: kept, without that source_url.
            {"id": 6, "researcher_id": None, "name": "Carol White", "url": "https://carol.example/",
             "source_url": "https://janedoe.example/papers", "urls": None},
            {"id": 7, "researcher_id": 9, "name": "Bob Smith", "url": "https://bob.example/",
             "source_url": "http://www.janedoe.example/", "urls": None},
            # Unrelated.
            {"id": 8, "researcher_id": None, "name": "Dan Green", "url": "https://dan.example/",
             "source_url": "https://bob.example/", "urls": None},
        ]
        # Her pages (or aliases) another researcher also tracks, and one that is not hers.
        self.others = [
            {"researcher_id": 9, "url": "http://janedoe.example/papers/"},
            {"researcher_id": 9, "url": "https://janedoe.example/teaching"},
        ]
        self.commits = self.rollbacks = 0
        self.closed = False

    def cursor(self, **kwargs):
        return FakeCursor(self)

    def start_transaction(self):
        pass

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def sql(self):
        return [q for q, _ in self.calls]


WRITES = ("INSERT", "UPDATE", "DELETE", "CREATE")


def test_dry_run_reports_and_changes_nothing():
    db = FakeConn()
    with patch.object(optout, "get_connection", return_value=db):
        result = optout.opt_out_researcher(5)
    assert result == {
        "researcher_id": 5, "name": "Jane Doe",
        "urls": ["https://janedoe.example/", "https://janedoe.example/papers"],
        "papers_deleted": 2, "papers_kept_for_coauthors": 1,
        "miner_candidates_deleted": 4, "miner_bundles_trimmed": 2, "miner_source_urls_cleared": 2,
        "urls_also_tracked_by_others": [{"researcher_id": 9, "url": "http://janedoe.example/papers/"}],
        "applied": False,
    }
    assert not [q for q in db.sql() if q.startswith(WRITES)]
    assert db.commits == 0 and db.closed


def test_apply_tombstones_and_deletes_plaintext_in_one_commit():
    db = FakeConn()
    with patch.object(optout, "get_connection", return_value=db):
        result = optout.opt_out_researcher(5, apply=True)
    assert result["applied"] and db.commits == 1
    sql = db.sql()

    tomb = next(p for q, p in db.calls if q.startswith("INSERT INTO researcher_optouts"))
    assert tomb == (name_hash("Jane", "Doe"), 5)
    url_rows = next(p for q, p in db.calls if q.startswith("INSERT IGNORE INTO researcher_optout_urls"))
    assert url_rows == [(url_hash(u), url_key_hash(u), 77)
                        for u in ("https://janedoe.example/", "https://janedoe.example/papers")]
    name_rows = next(p for q, p in db.calls if q.startswith("INSERT IGNORE INTO researcher_optout_names"))
    assert name_rows == [(k, h, 77) for k, h in optouts.name_variant_hashes("Jane", "Doe")]
    assert ("DELETE FROM papers WHERE id IN (%s,%s)", [10, 12]) in db.calls
    assert any(q.startswith("UPDATE papers SET source_url = NULL") for q in sql)
    assert any(q.startswith("UPDATE feed_events SET event_source_url = NULL") for q in sql)

    urls = ["https://janedoe.example/", "https://janedoe.example/papers"]
    assert ("DELETE FROM paper_urls WHERE paper_id IN (%s) AND url IN (%s,%s)", [11, *urls]) in db.calls
    assert ("UPDATE paper_snapshots SET source_url = NULL WHERE paper_id IN (%s) AND source_url IN (%s,%s)",
            [11, *urls]) in db.calls
    assert ("UPDATE llm_usage SET context_url = NULL WHERE context_url IN (%s,%s)", urls) in db.calls

    # The miner's plaintext rows about her go; nothing new is written there.
    assert ("DELETE FROM site_mining_candidates WHERE id IN (%s,%s,%s,%s)", [1, 2, 3, 10]) in db.calls
    # Other people's bundles stay, without her pages in urls[] or evidence.
    trims = {p[2]: (json.loads(p[0]), json.loads(p[1])) for q, p in db.calls
             if q.startswith("UPDATE site_mining_candidates SET urls = %s, evidence = %s")}
    assert trims == {
        4: ([], {"checks": [{"url": "https://lab.example/"}], "anchor": ""}),
        9: ([{"url": "https://bob.example/cv", "page_type": "HOME"}], {}),
    }
    # Candidates for other people found on her pages stay, without her address.
    cleared = [p[1] for q, p in db.calls
               if q.startswith("UPDATE site_mining_candidates SET source_url = '', evidence = %s")]
    assert cleared == [6, 7]
    assert not any(q.startswith("INSERT INTO site_mining_candidates") for q in sql)
    keys = next(p for q, p in db.calls if q.startswith("DELETE FROM site_mining_sources"))
    # cached: her pages, the alias row 2 proposes, the page row 3 (her name) proposes,
    # the alias row 10 proposes, and her pages in the bundles (not their other pages).
    pages = [*urls, "http://www.janedoe.example/papers/", "https://other.example/",
             "https://www.janedoe.example/", "http://janedoe.example/"]
    expected = {source_key("cached", u) for u in pages}
    expected.add(source_key("repec_author", "https://ideas.repec.org/e/pdo1.html"))
    expected.add(source_key("openalex_orcid", "openalex:A123"))
    assert set(keys) == expected
    # Pages where she was only mentioned keep their checkpoints.
    assert source_key("cached", "https://bob.example/") not in keys
    assert source_key("cached", "https://lab.example/") not in keys
    assert source_key("cached", "https://bob.example/cv") not in keys
    assert sql[-1] == "DELETE FROM researchers WHERE id = %s"
    assert any(q.startswith("CREATE TABLE IF NOT EXISTS site_mining_candidates") for q in sql)


def test_unknown_researcher_raises_and_rolls_back():
    db = FakeConn(person=False)
    with patch.object(optout, "get_connection", return_value=db), pytest.raises(LookupError):
        optout.opt_out_researcher(5, apply=True)
    assert db.commits == 0 and db.rollbacks >= 1 and db.closed


def test_researcher_without_urls_is_tombstoned_by_name():
    db = FakeConn()
    db.urls = []
    with patch.object(optout, "get_connection", return_value=db):
        result = optout.opt_out_researcher(5, apply=True)
    # Her own and her name's candidates still go; no URL-based deletes run.
    assert result["miner_candidates_deleted"] == 2
    assert not any(q.startswith(("UPDATE llm_usage", "DELETE FROM paper_urls")) for q in db.sql())
    assert any(q.startswith("INSERT INTO researcher_optouts") for q in db.sql())


def test_cli_opt_out_defaults_to_dry_run(capsys):
    from backend import main
    with patch("sys.argv", ["main", "opt-out", "--researcher-id", "5"]), \
         patch.object(main, "create_tables"), \
         patch("backend.optout.opt_out_researcher", return_value={"applied": False}) as run:
        main.main()
    run.assert_called_once_with(5, apply=False)
    assert "Dry run" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Crawler identity
# ---------------------------------------------------------------------------

def test_user_agent_names_bot_and_links_contact_page():
    from backend.crawler_identity import BOT_NAME, with_bot_token
    from backend.pipeline.html_fetcher import SCRAPER_USER_AGENT
    assert BOT_NAME in SCRAPER_USER_AGENT
    assert "/contact)" in SCRAPER_USER_AGENT
    assert with_bot_token(SCRAPER_USER_AGENT) == SCRAPER_USER_AGENT


def test_curl_fallback_sends_the_same_user_agent():
    from unittest.mock import MagicMock
    from backend.pipeline.html_fetcher import HTMLFetcher, SCRAPER_USER_AGENT
    with patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout=b"<html></html>", stderr=b"")
        HTMLFetcher._fetch_with_curl("https://example.com/page")
    cmd = run.call_args[0][0]
    assert cmd[cmd.index("--user-agent") + 1] == SCRAPER_USER_AGENT
    assert cmd.index("--user-agent") < cmd.index("--")


def test_contact_url_uses_public_frontend(monkeypatch):
    from backend.crawler_identity import contact_url
    monkeypatch.setenv("FRONTEND_URL", "https://www.econnewsfeed.org/")
    assert contact_url() == "https://www.econnewsfeed.org/contact"
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    assert contact_url().startswith("https://") and contact_url().endswith("/contact")


def test_robots_rules_for_our_bot_are_honored():
    from backend.pipeline.html_fetcher import HTMLFetcher
    rp = RobotFileParser()
    rp.parse(["User-agent: EconNewsfeedBot", "Disallow: /"])
    with patch.object(HTMLFetcher, "_get_robots_parser", return_value=rp):
        assert HTMLFetcher.is_allowed_by_robots("https://janedoe.example/papers") is False
    rp = RobotFileParser()
    rp.parse(["User-agent: SomeOtherBot", "Disallow: /"])
    with patch.object(HTMLFetcher, "_get_robots_parser", return_value=rp):
        assert HTMLFetcher.is_allowed_by_robots("https://janedoe.example/papers") is True


def test_digest_footer_links_contact_and_privacy():
    import backend.digest as digest
    since, until = datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 6, 8, tzinfo=timezone.utc)
    html = digest._render_digest_html([], None, "https://x.test/u", since, until)
    text = digest._render_digest_text([], None, "https://x.test/u", since, until)
    for page in ("/contact", "/privacy"):
        assert f'href="http://localhost:3000{page}"' in html
        assert f"http://localhost:3000{page}" in text
