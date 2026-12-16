"""Exercise storage boundaries without a live database or network access."""
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import unicodedata

import pytest

from backend.discovery import mining_store as module
from backend.discovery.mining_store import MiningStore, candidate_key


def mysql_prefix(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value[:500]).casefold()
                   if not unicodedata.combining(c))


class FakeConnection:
    def __init__(self, *, tables=True, lock=1):
        self.tables = set(module._TABLES) if tables else set()
        self.lock = lock
        self.calls = []
        self.people = {7: {"id": 7, "first_name": "Alice", "last_name": "Economist", "affiliation": None}}
        self.urls = []
        self.candidates = {}
        self.discoveries = []
        self.cached = []
        self.snapshot = None
        self.commits = 0
        self.rollbacks = 0
        self.released = False
        self.closed = False
        self.fail_insert = None
        self.url_inserts = 0
        self.raw_autocommit = False
        self.implicit_transaction = False
        self.optout_names = set()
        self.optout_url_keys = set()

    def __getattr__(self, name):
        # Match PooledMySQLConnection: reads delegate, assignments shadow the
        # wrapper rather than changing the underlying connection/session.
        if name == "autocommit":
            return self.raw_autocommit
        raise AttributeError(name)

    def cursor(self, dictionary=False):
        return FakeCursor(self)

    def start_transaction(self):
        if self.implicit_transaction:
            raise RuntimeError("Transaction already in progress")
        assert self.snapshot is None
        self.snapshot = deepcopy((self.urls, self.candidates))

    def commit(self):
        self.commits += 1
        self.snapshot = None
        self.implicit_transaction = False

    def rollback(self):
        self.rollbacks += 1
        if self.snapshot is not None:
            self.urls, self.candidates = self.snapshot
            self.snapshot = None
        self.implicit_transaction = False

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, connection):
        self.db = connection
        self.rows = []
        self.lastrowid = 0
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def fetchall(self):
        return deepcopy(self.rows)

    def fetchone(self):
        return deepcopy(self.rows[0]) if self.rows else None

    def execute(self, sql, params=None):
        q = " ".join(sql.lower().split())
        p = params or ()
        self.db.calls.append((q, p))
        if not self.db.raw_autocommit and (q.startswith(("insert ", "update ")) or
                                          (q.startswith("select ") and " from " in q)):
            self.db.implicit_transaction = True
            if self.db.snapshot is None:
                self.db.snapshot = deepcopy((self.db.urls, self.db.candidates))
        if q.startswith("set session autocommit"):
            self.db.raw_autocommit = bool(p[0]) if p else q.endswith("= 1")
            if self.db.raw_autocommit:
                self.db.snapshot = None
                self.db.implicit_transaction = False
        elif "get_lock(" in q:
            self.rows = [{"acquired": self.db.lock}]
        elif "release_lock(" in q:
            self.db.released = True
            self.rows = [{"released": 1}]
        elif q.startswith("create table"):
            self.db.tables.add(q.split()[5])
        elif "information_schema.tables" in q:
            # MySQL exposes information_schema's native uppercase column name
            # unless the SELECT explicitly assigns a lower-case alias.
            field = "table_name" if "table_name as table_name" in q else "TABLE_NAME"
            self.rows = [{field: t} for t in self.db.tables]
        elif q.startswith("select") and "from researchers" in q:
            self.rows = [self.db.people[p[0]]] if p and p[0] in self.db.people else list(self.db.people.values()) if not p else []
        elif "from researcher_urls where id=%s and researcher_id=%s and url=%s" in q:
            self.rows = [r for r in self.db.urls if (r["id"], r["researcher_id"], r["url"]) == tuple(p)]
        elif q.startswith("delete from researcher_urls"):
            self.db.urls = [r for r in self.db.urls if r["id"] != p[0]]
        elif q.startswith("update url_discoveries"):
            new_status = p[0] if "set status=%s" in q else "pending"
            target = p[-1]
            for r in self.db.discoveries:
                if r.get("id") == target and (r["status"] == "pending" or new_status == "pending"):
                    r["status"] = new_status
                    self.rowcount = 1
        elif "from researcher_urls ru join html_content" in q:
            if "where ru.id = %s" in q:
                rows = [r for r in self.db.cached if r["url_id"] == p[0]]
            else:
                skipped = set(p[:-1])
                rows = [r for r in self.db.cached if r["url_id"] not in skipped][:p[-1]]
            self.rows = [dict(r, content_hash=hashlib.sha256(r["raw_html"].encode()).hexdigest()) for r in rows]
            if "ru.url,h.raw_html" not in q:
                self.rows = [{k: v for k, v in r.items() if k != "raw_html"} for r in self.rows]
        elif "from researcher_urls" in q:
            self.rows = self.db.urls
            if "left(url,500)" in q:
                self.rows = [r for r in self.rows if mysql_prefix(r["url"]) == mysql_prefix(p[0])]
        elif "as equal_prefix" in q:
            self.rows = [{"equal_prefix": mysql_prefix(p[0]) == mysql_prefix(p[1])}]
        elif "from url_discoveries" in q:
            self.rows = self.db.discoveries
            if "where id=%s" in q:
                self.rows = [r for r in self.db.discoveries if r.get("id") == p[0]]
            elif "status = 'rejected'" in q:
                self.rows = [r for r in self.db.discoveries if r.get("status", "rejected") == "rejected"]
        elif q.startswith("delete from site_mining_candidates"):
            row = self.db.candidates.get(p[0])
            if row and row["source_kind"] == p[1] and row["status"] == "review" and row["updated_at"] == p[2]:
                del self.db.candidates[p[0]]
                self.rowcount = 1
        elif "from site_mining_candidates" in q:
            rows = list(self.db.candidates.values())
            if "evidence like" in q:
                rows = [r for r in rows if r["source_kind"] != p[0] and p[1].strip("%") in r["evidence"]]
            elif "where source_kind=%s" in q:
                rows = [r for r in rows if r["source_kind"] == p[0]]
            elif "candidate_key = %s" in q:
                rows = [r for r in rows if r["candidate_key"] == p[0]]
            elif "where id=%s" in q:
                rows = [r for r in rows if r["id"] == p[0]]
            elif "status = 'rejected'" in q:
                rows = [dict(r, subpages=r.get("urls")) for r in rows if r["status"] == "rejected"]
            elif "$.identity_hold" in q:
                rows = [r for r in rows if r["status"] in {"review", "rejected"}
                        and json.loads(r["evidence"]).get("identity_hold")]
            elif "status in ('pending','retry')" in q:
                rows = [r for r in rows if r["status"] in {"pending", "retry"}
                        and r["next_attempt_at"] <= module._utcnow()
                        and r["id"] not in p[:-1]][:p[-1]]
            self.rows = rows
        elif q.startswith("insert into site_mining_candidates") and "(id,candidate_key" not in q:
            self.lastrowid = max(self.db.candidates, default=0) + 1
            self.db.candidates[self.lastrowid] = dict(
                id=self.lastrowid, candidate_key=p[0], researcher_id=p[1], name=p[2],
                url=p[3], source_url=p[4], source_kind=p[5], evidence=p[6],
                status="pending", attempts=0, updated_at=module._utcnow(),
                next_attempt_at=module._utcnow(), urls=None,
            )
            self.rowcount = 1
        elif q.startswith("update site_mining_candidates set candidate_key=%s"):
            row = self.db.candidates.get(p[1])
            if row and row["candidate_key"] == p[2] and (len(p) < 4 or row["source_kind"] == p[3]):
                row["candidate_key"] = p[0]
                self.rowcount = 1
        elif q.startswith("update site_mining_candidates") and "attempts=%s" in q and "coalesce(%s" in q:
            row = self.db.candidates.get(p[6])
            if row and row["updated_at"] == p[7] and row["source_kind"] != p[8]:
                row.update(status=p[0], reason=p[1], urls=p[2], evidence=p[3], attempts=p[4],
                           next_attempt_at=p[5] or module._utcnow(), updated_at=module._utcnow() + timedelta(seconds=1))
                self.rowcount = 1
        elif q.startswith("update site_mining_candidates") and "cast(%s as json)" in q:
            row = self.db.candidates.get(p[7])
            if row and json.loads(row["evidence"]) == json.loads(p[8]):
                row.update(status=p[0], reason=p[1], urls=p[2], evidence=p[3], attempts=p[4],
                           next_attempt_at=p[5], updated_at=p[6])
                self.rowcount = 1
        elif q.startswith("insert into site_mining_candidates") and "(id,candidate_key" in q:
            self.db.candidates[p[0]] = dict(zip(
                ("id", "candidate_key", "researcher_id", "name", "url", "source_url", "source_kind", "evidence",
                 "status", "reason", "urls", "attempts", "next_attempt_at", "created_at", "updated_at"), p))
            self.rowcount = 1
        elif q.startswith("update site_mining_candidates"):
            if "set status='review',reason" in q:
                row = self.db.candidates[p[-1]]
                if row["status"] == "approved" and ("source_kind='searlo_review'" not in q
                                                    or row["source_kind"] == "searlo_review"):
                    row.update(status="review", reason=p[0])
                    self.rowcount = 1
            elif "set status='pending'" in q:
                row = self.db.candidates[p[2]]
                if row["status"] in {"approved", "review"}:
                    row.update(status="pending", evidence=p[0], source_url=p[1], attempts=0,
                               updated_at=module._utcnow(), next_attempt_at=module._utcnow(), urls=None)
                    self.rowcount = 1
            else:
                row = self.db.candidates[p[-1]]
                if row["status"] in {"pending", "retry"}:
                    row.update(status=p[0], reason=p[1], urls=p[2], evidence=p[3],
                               next_attempt_at=p[5], attempts=row["attempts"] + p[4])
                    self.rowcount = 1
        elif q.startswith("insert into researcher_urls"):
            self.db.url_inserts += 1
            if self.db.fail_insert == self.db.url_inserts:
                raise RuntimeError("simulated insert failure")
            self.lastrowid = max((r["id"] for r in self.db.urls), default=0) + 1
            self.db.urls.append(dict(id=self.lastrowid, researcher_id=p[0], url=p[1], page_type=p[2], is_active=1))
            self.rowcount = 1
        elif "from site_mining_sources" in q:
            self.rows = []
        elif "from researcher_optouts" in q:
            self.rows = [{"name_hash": h} for h in self.db.optout_names]
        elif "from researcher_optout_urls" in q:
            self.rows = [{"url_key_hash": h} for h in self.db.optout_url_keys]
        else:
            raise AssertionError(f"Unhandled SQL: {q}")


@pytest.fixture
def db(monkeypatch):
    db = FakeConnection()
    monkeypatch.setattr(module, "get_connection", lambda: db)
    return db


def candidate(kind="cached_link"):
    return dict(researcher_id=7, name="Alice Economist", url="https://alice-economist.example/",
                source_url="https://coauthor.example/", source_kind=kind,
                evidence={"paper_match": "A verified research paper"})


def bundle():
    return [{"url": "https://alice-economist.example/", "page_type": "HOME"},
            {"url": "https://alice-economist.example/research", "page_type": "RESEARCH"}]


def queued(store, kind="cached_link"):
    assert store.enqueue(candidate(kind))
    return store.due_candidates(1)[0]


def approve(store, row, pages=None):
    return store.approve_bundle(row, pages or bundle(), ("Alice", "Economist"))


def url_row(url, rid=7, active=1, identifier=100):
    return dict(id=identifier, researcher_id=rid, url=url, page_type="HOME", is_active=active)


def test_dry_run_with_absent_tables_has_no_ddl_or_dml(db):
    db.tables.clear()
    with MiningStore(apply=False) as store:
        row = queued(store)
        result = approve(store, row)
        store.checkpoint("cached", row["source_url"], "abc")
        assert not store.source_due("cached", row["source_url"])
        assert store.start_run() is None
        store.finish_run(None, {})
        assert len(result["inserted"]) == 2
        assert store.due_candidates(5) == []
        assert store.status() == {"counts": {}, "recent_runs": [], "review": []}
    assert not db.urls and not db.candidates
    assert all(q.startswith(("select ", "set session autocommit")) for q, _ in db.calls)
    assert db.released and db.closed


def test_dry_run_handles_mysql_information_schema_column_casing(db):
    with MiningStore(apply=False) as store:
        assert store._tables == set(module._TABLES)
    assert any("select table_name as table_name from information_schema.tables" in q
               for q, _ in db.calls)


def test_pool_wrapper_session_autocommit_persists_queue_before_bundle(db):
    with MiningStore(apply=True) as store:
        assert db.raw_autocommit
        assert "autocommit" not in db.__dict__
        row = queued(store)
        # Standalone queue writes survive a rollback, as they must before a
        # bundle's separate explicit transaction or a process interruption.
        db.rollback()
        assert row["id"] in db.candidates
        assert not db.implicit_transaction
        assert len(approve(store, row)["inserted"]) == 2
    assert not db.raw_autocommit
    assert db.candidates[row["id"]]["status"] == "approved"
    assert len(db.urls) == 2


def test_lock_unavailable_causes_no_schema_changes(db):
    db.lock = 0
    with MiningStore(apply=True) as store:
        assert not store.acquired
        assert store.status() == {"skipped": "another_mining_job_is_running"}
        with pytest.raises(RuntimeError, match="no run lock"):
            store.enqueue(candidate())
    assert not db.released and db.closed
    assert not any(q.startswith("create") for q, _ in db.calls)


def test_apply_creates_exactly_three_tables_and_releases_lock_on_error(db):
    with pytest.raises(ValueError, match="caller failed"):
        with MiningStore(apply=True):
            raise ValueError("caller failed")
    assert len([q for q, _ in db.calls if q.startswith("create")]) == 3
    assert db.released and db.closed


def test_duplicate_enqueue_never_resets_rejected_candidate(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        store.save_result(row, "rejected", "Wrong person")
        assert not store.enqueue(candidate())
        assert db.candidates[row["id"]]["status"] == "rejected"


def test_approval_is_atomic_idempotent_and_saves_verification_evidence(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        row["evidence"]["checks"] = [{"identity": True, "paper_match": "matched"}]
        first = approve(store, row)
        second = approve(store, row)
        assert len(first["inserted"]) == 2
        assert len(second["existing"]) == 2 and not second["inserted"]
        assert db.candidates[row["id"]]["status"] == "approved"
        assert json.loads(db.candidates[row["id"]]["evidence"])["checks"]
        assert db.commits == 2
    assert len(db.urls) == 2


@pytest.mark.parametrize("existing,reason", [
    (url_row("https://alice-economist.example/research", rid=8), "another researcher"),
    (url_row("https://alice-economist.example/research", active=0), "inactive"),
    (url_row("http://www.alice-economist.example/research"), "alias"),
    (url_row("https://alice-economist.example/older-work", rid=8), "Site scope"),
    (url_row("https://alice-economist.example/Research"), "collation"),
])
def test_ownership_and_inactive_conflicts_hold_entire_bundle(db, existing, reason):
    db.urls.append(existing)
    with MiningStore(apply=True) as store:
        result = approve(store, queued(store))
        assert result["held"] and reason in result["reason"]
        assert db.url_inserts == 0
        assert db.candidates[1]["status"] == "review"
    assert db.urls == [existing]


def test_rejected_legacy_discovery_subpage_holds_bundle(db):
    db.discoveries = [{"url": "https://other.example/", "subpages": json.dumps([bundle()[1]])}]
    with MiningStore(apply=True) as store:
        result = approve(store, queued(store))
        assert result["held"] and "previously rejected" in result["reason"]
    assert db.url_inserts == 0


def test_unknown_researcher_and_name_drift_cannot_insert(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        db.people[7]["last_name"] = "Different"
        result = approve(store, row)
        assert result["held"] and "identity changed" in result["reason"]
    assert db.url_inserts == 0


def test_bundle_requires_home_and_same_owner_scope(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        result = approve(store, row, [bundle()[1]])
        assert result["held"] and "HOME" in result["reason"]
    assert db.url_inserts == 0


def test_unrelated_research_site_cannot_join_home_bundle(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        result = approve(store, row, [bundle()[0], {"url": "https://someone-else.example/research", "page_type": "RESEARCH"}])
        assert result["held"] and "outside" in result["reason"]
    assert db.url_inserts == 0


def test_case_collision_within_bundle_is_checked_before_first_url_write(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        result = approve(store, row, bundle() + [{"url": "https://alice-economist.example/Research", "page_type": "PUBLICATIONS"}])
        assert result["held"] and "within bundle" in result["reason"]
    assert db.url_inserts == 0


def test_mid_bundle_failure_rolls_back_urls_and_candidate_approval(db):
    db.fail_insert = 2
    with pytest.raises(RuntimeError, match="simulated insert failure"):
        with MiningStore(apply=True) as store:
            approve(store, queued(store))
    assert db.urls == []
    assert db.candidates[1]["status"] == "pending"
    assert db.commits == 0 and db.released and db.closed


def test_different_people_on_same_campus_host_do_not_collide(db):
    db.urls = [url_row("https://economics.example.edu/people/bob", rid=8)]
    pages = [{"url": "https://economics.example.edu/people/alice", "page_type": "HOME"},
             {"url": "https://economics.example.edu/people/alice/research", "page_type": "RESEARCH"}]
    with MiningStore(apply=True) as store:
        result = approve(store, queued(store), pages)
        assert not result["held"] and len(result["inserted"]) == 2


def test_raw_html_hash_is_used_and_dry_batches_do_not_starve(db):
    db.cached = [dict(url_id=i, researcher_id=7, url=f"https://alice-economist.example/{i}",
                      raw_html=f'<a href="{i}">Unchanged visible text</a>') for i in range(1, 4)]
    with MiningStore(apply=False) as store:
        first = list(store.cached_sources(2))
        second = list(store.cached_sources(2))
    assert [r["url_id"] for r in first + second] == [1, 2, 3]
    query = next(q for q, _ in db.calls if "join html_content" in q)
    assert "sha2(h.raw_html,256)" in query
    assert "h.content_hash" not in query and "s.next_check_at" in query
    assert first[0]["content_hash"] != first[1]["content_hash"]
    assert "ru.url,h.raw_html" not in query
    assert len([q for q, _ in db.calls if "where ru.id = %s" in q]) == 3


def test_dry_persisted_queue_progresses_past_overlay_decisions(db):
    with MiningStore(apply=True) as store:
        for i in range(3):
            assert store.enqueue(dict(candidate(), url=f"https://alice-economist.example/{i}"))
    with MiningStore(apply=False) as store:
        ids = []
        for _ in range(3):
            row = store.due_candidates(1)[0]
            ids.append(row["id"])
            store.save_result(row, "review", "needs checking")
    assert ids == [1, 2, 3]
    assert all(r["status"] == "pending" for r in db.candidates.values())


def test_directory_profile_weekly_refresh_preserves_rejections(db):
    with MiningStore(apply=True) as store:
        row = queued(store, "directory_profile")
        store.save_result(row, "review", "profile inspected")
        assert not store.enqueue(candidate("directory_profile"))
        db.candidates[row["id"]]["updated_at"] -= timedelta(days=8)
        assert store.enqueue(candidate("directory_profile"))
        assert db.candidates[row["id"]]["status"] == "pending"
        store.save_result(row, "rejected", "wrong person")
        db.candidates[row["id"]]["updated_at"] -= timedelta(days=8)
        assert not store.enqueue(candidate("directory_profile"))
    assert candidate_key(candidate()) != candidate_key(candidate("directory_profile"))


def test_approved_candidate_cannot_be_repurposed_for_more_urls(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        approve(store, row)
        result = approve(store, row, bundle() + [{"url": "https://alice-economist.example/publications", "page_type": "PUBLICATIONS"}])
        assert result["held"] and "different bundle" in result["reason"]
        assert len(db.urls) == 2


def test_identity_hold_blocks_other_sites_for_conflated_researcher(db):
    with MiningStore(apply=True) as store:
        hold = dict(candidate(), url="https://a-homonym.example/", evidence={"identity_hold": True})
        assert store.enqueue(hold)
        hold = store.due_candidates(1)[0]
        store.save_result(hold, "review", "Researcher record combines multiple people")
        result = approve(store, queued(store))
        assert result["held"] and "identity audit hold" in result["reason"]
        assert db.url_inserts == 0


def test_weekly_profile_refresh_does_not_reset_identity_hold(db):
    with MiningStore(apply=True) as store:
        held = dict(candidate("directory_profile"), evidence={"identity_hold": True})
        assert store.enqueue(held)
        row = store.due_candidates(1)[0]
        store.save_result(row, "review", "Unresolved identity")
        db.candidates[row["id"]]["updated_at"] -= timedelta(days=8)
        assert not store.enqueue(candidate("directory_profile"))
        assert db.candidates[row["id"]]["status"] == "review"


def test_budget_deferral_does_not_spend_retry_attempt(db):
    with MiningStore(apply=True) as store:
        row = queued(store)
        store.save_result(row, "retry", "Network batch budget exhausted", retry_hours=1, count_attempt=False)
        assert db.candidates[row["id"]]["attempts"] == 0
        assert db.candidates[row["id"]]["status"] == "retry"
        assert store.due_candidates(1) == []


def test_directory_generation_refreshes_late_verified_profile_once_per_visit(db):
    old = dict(candidate("directory_profile"), evidence={"directory_generation": "2026-10-01T08:00:00Z"})
    new = dict(candidate("directory_profile"), evidence={"directory_generation": "2026-10-08T08:00:00Z"})
    with MiningStore(apply=True) as store:
        assert store.enqueue(old)
        row = store.due_candidates(1)[0]
        # Last week's queued profile was verified just before the new seed visit.
        store.save_result(row, "review", "Profile checked late")
        db.candidates[row["id"]]["updated_at"] = module._utcnow()
        assert not store.enqueue(old)
        assert store.enqueue(new)
        refreshed = store.due_candidates(1)[0]
        assert refreshed["evidence"]["directory_generation"] == "2026-10-08T08:00:00Z"
        store.save_result(refreshed, "review", "This visit finished")
        # Age alone cannot turn the same seed generation into a new visit.
        db.candidates[row["id"]]["updated_at"] -= timedelta(days=9)
        assert not store.enqueue(new)
        assert not store.enqueue(candidate("directory_profile"))


# --- Researcher opt-out: the miner never re-adds an opted-out researcher ----

def test_enqueue_refuses_opted_out_name(db):
    from backend.database.optouts import full_name_hash
    db.optout_names.add(full_name_hash("alice  ECONOMIST"))
    with MiningStore(apply=True) as store:
        assert not store.enqueue(candidate())
    assert not db.candidates


def test_enqueue_refuses_opted_out_url_alias(db):
    from backend.database.optouts import url_key_hash
    db.optout_url_keys.add(url_key_hash("http://www.alice-economist.example"))
    with MiningStore(apply=True) as store:
        assert not store.enqueue(candidate())
    assert not db.candidates


def test_preflight_holds_bundle_with_url_opted_out_after_enqueue(db):
    from backend.database.optouts import url_key_hash
    with MiningStore(apply=True) as store:
        row = queued(store)
        db.optout_url_keys.add(url_key_hash(bundle()[1]["url"]))
        store._optout_cache = None  # opt-out recorded while the candidate waited
        result = approve(store, row)
        assert result["held"] and "opted out" in result["reason"]
    assert db.url_inserts == 0



def _bare_store(tables=()):
    store = MiningStore(apply=False)
    store.acquired = True
    store._tables = set(tables)
    return store


def test_orcid_lookup_targets_skip_dry_run_checkpoints_and_use_sql_source_key(monkeypatch):
    store = _bare_store(module._TABLES)
    seen = []
    rows = [{"id": i, "first_name": "A", "last_name": "B", "openalex_author_id": f"A{i}"} for i in (1, 2, 3)]
    monkeypatch.setattr(store, "_all", lambda sql, params=None: seen.append((sql, params)) or rows)
    monkeypatch.setattr(store, "_one", lambda sql, params=None: {"found": 1})
    store.checkpoint("openalex_orcid", "openalex:A1", "")
    assert [r["id"] for r in store.orcid_lookup_targets(2)] == [2, 3]
    sql, params = seen[0]
    # Same key as mining_store.source_key(kind, url), computed in MySQL.
    assert "SHA2(CONCAT('openalex_orcid',CHAR(10),'openalex:',r.openalex_author_id),256)" in sql
    assert "NOT EXISTS (SELECT 1 FROM researcher_urls" in sql and "EXISTS (SELECT 1 FROM authorship" in sql
    assert params == (3,)  # over-reads by the number of in-memory checkpoints
    assert module.source_key("openalex_orcid", "openalex:A1") == hashlib.sha256(b"openalex_orcid\nopenalex:A1").hexdigest()


def test_orcid_lookup_targets_without_mining_tables_and_zero_limit(monkeypatch):
    store = _bare_store()
    seen = []
    monkeypatch.setattr(store, "_all", lambda sql, params=None: seen.append(sql) or [])
    monkeypatch.setattr(store, "_one", lambda sql, params=None: None)
    assert store.orcid_lookup_targets(0) == [] and seen == []
    store.orcid_lookup_targets(5)
    assert "site_mining_sources" not in seen[0] and "openalex_author_id IS NOT NULL" in seen[0]


def test_unlinked_researchers_require_papers_and_no_url_row(monkeypatch):
    store = _bare_store()
    seen = []
    monkeypatch.setattr(store, "_all", lambda sql, params=None: seen.append(sql) or [])
    store.unlinked_researchers()
    assert "NOT EXISTS (SELECT 1 FROM researcher_urls u WHERE u.researcher_id = r.id)" in seen[0]
    assert "EXISTS (SELECT 1 FROM authorship a WHERE a.researcher_id = r.id)" in seen[0]


def test_researcher_has_urls_sees_dry_run_inserts(monkeypatch):
    store = _bare_store()
    monkeypatch.setattr(store, "_one", lambda sql, params=None: None)
    assert store.researcher_has_urls(5) is False
    store._dry_url_rows.append({"id": -1, "researcher_id": 5, "url": "https://x.example/", "page_type": "HOME", "is_active": 1})
    assert store.researcher_has_urls(5) is True
    monkeypatch.setattr(store, "_one", lambda sql, params=None: {"found": 1})
    assert store.researcher_has_urls(6) is True


def test_orcid_targets_need_an_author_id_confirmed_by_a_checked_paper(monkeypatch):
    """Pre-16-Oct author IDs can be wrong (#266): require a verified or later-enriched paper."""
    store = _bare_store()
    seen = []
    monkeypatch.setattr(store, "_all", lambda sql, params=None: seen.append(sql) or [])
    monkeypatch.setattr(store, "_one", lambda sql, params=None: {"found": 1})
    store.orcid_lookup_targets(5)
    sql = " ".join(seen[0].split())
    assert "JOIN openalex_coauthors oc ON oc.paper_id = p.id AND oc.openalex_author_id = r.openalex_author_id" in sql
    assert "WHERE a2.researcher_id = r.id" in sql
    assert f"p.enrichment_attempted_at >= '{module.OPENALEX_VERIFIED_SINCE}'" in sql
    assert "c.verdict = 'verified'" in sql and "c.openalex_id = p.openalex_id" in sql
    # Without the #284 table only post-cutoff enrichment confirms an ID.
    seen.clear()
    monkeypatch.setattr(store, "_one", lambda sql, params=None: None)
    store.orcid_lookup_targets(5)
    assert "openalex_identifier_checks" not in seen[0] and "enrichment_attempted_at >=" in seen[0]


def test_verified_since_matches_reverification_cutoff():
    from backend.enrichment.identifier_verification import CUTOFF
    assert module.OPENALEX_VERIFIED_SINCE == CUTOFF


def test_registry_and_own_site_candidates_get_a_head_start_but_still_age():
    now = module._utcnow()

    def row(identifier, kind, waited_hours):
        return {"id": identifier, "source_kind": kind, "next_attempt_at": now - timedelta(hours=waited_hours)}

    rows = [row(1, "cached_link", 100), row(2, "repec", 0), row(3, "known_site", 0),
            row(4, "cached_link", 400), row(5, "directory_profile", 100)]
    order = [r["id"] for r in sorted(rows, key=module.candidate_order_key)]
    # A cached link waiting longer than the repec head start still goes first.
    assert order == [4, 2, 3, 1, 5]


def test_due_candidates_sql_orders_by_the_same_head_starts(db):
    with MiningStore(apply=True) as store:
        store.due_candidates(5)
    sql = next(q for q, _ in db.calls if "status in ('pending','retry')" in q)
    for kind, hours in module.CANDIDATE_HEAD_START_HOURS.items():
        assert f"when '{kind}' then {hours}" in sql
    assert "order by next_attempt_at - interval (case source_kind" in sql


def test_dry_run_due_candidates_follow_the_head_starts(db):
    with MiningStore(apply=False) as store:
        assert store.enqueue(candidate("cached_link"))
        assert store.enqueue(dict(candidate("repec"), url="https://alice-registry.example/"))
        kinds = [r["source_kind"] for r in store.due_candidates(5)]
    assert kinds == ["repec", "cached_link"]


def test_owned_active_url_returns_the_stored_spelling_of_an_active_own_url(db):
    db.urls = [url_row("http://alice-economist.example", rid=7, identifier=1),
               url_row("https://alice-economist.example/old", rid=7, active=0, identifier=2),
               url_row("https://bob.example/", rid=8, identifier=3)]
    with MiningStore(apply=False) as store:
        assert store.owned_active_url(7, "https://alice-economist.example/") == "http://alice-economist.example"
        assert store.owned_active_url(7, "https://alice-economist.example/old") is None
        assert store.owned_active_url(7, "https://bob.example/") is None
        assert store.owned_active_url(None, "https://alice-economist.example/") is None


def test_owned_active_url_refuses_a_page_flagged_as_not_naming_its_owner(db):
    db.urls = [dict(url_row("https://alice-economist.example/", rid=7, identifier=1),
                    ownership_flag="owner_not_named")]
    with MiningStore(apply=False) as store:
        assert store.owned_active_url(7, "https://alice-economist.example/") is None
