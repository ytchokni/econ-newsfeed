"""The "Suggested for you" list: researchers who often write with the ones a user follows.

The usual "people you may know" rule on a co-authorship graph: a candidate
is a co-author of the researchers the user follows (``user_follows``), scored
by the distinct papers they share with that set times how many followed
researchers they write with, so a frequent co-author of one follow and a
co-author of several both rank high. Authors of the user's tracked papers
(``user_tracked_papers``) add a smaller bonus and fill the list when there
are few co-authors.

Papers with more than ``MAX_AUTHORS_PER_PAPER`` authors are left out: a large
consortium paper says little about who works together, and it would flood the
list. Candidates must be listed in the directory (``_directory_conditions``:
not hidden, a real name rather than initials, an OpenAlex ID or a tracked
page, at least one paper), so the list never shows junk records.

Only names and counts are returned, never dates (the public site shows no
paper history, #393). Results are cached per user for a few minutes, keyed by
the follows and tracked papers, so a new follow changes the list at once.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field

from backend.database.connection import fetch_all
from backend.database.researchers import _directory_conditions
from backend.database.tracked_papers import get_tracked_paper_ids
from backend.database.users import get_followed_researcher_ids

SUGGESTIONS_LIMIT = 12
# The most recent follows used as seeds; bounds the authorship scan.
MAX_SEEDS = 100
MAX_AUTHORS_PER_PAPER = 15
TRACKED_PAPER_WEIGHT = 0.5
# Followed researchers named in a reason; the rest are counted.
NAMED_COAUTHORS = 2
# Candidates checked against the directory rules per query, and in all.
_ELIGIBILITY_CHUNK = 500
_MAX_CANDIDATES_CHECKED = 3000

CACHE_TTL_SECONDS = 600
_CACHE_MAX_ENTRIES = 2048
_cache: dict[tuple, tuple[float, list[dict]]] = {}
_cache_lock = threading.Lock()


@dataclass
class Candidate:
    researcher_id: int
    # followed researcher id -> distinct papers shared with them
    papers_by_seed: dict[int, set[int]] = field(default_factory=dict)
    tracked_papers: set[int] = field(default_factory=set)

    @property
    def joint_papers(self) -> int:
        return len(set().union(*self.papers_by_seed.values())) if self.papers_by_seed else 0

    @property
    def coauthor_count(self) -> int:
        return len(self.papers_by_seed)

    @property
    def score(self) -> float:
        return self.joint_papers * self.coauthor_count + TRACKED_PAPER_WEIGHT * len(self.tracked_papers)

    def named_seeds(self, seed_order: list[int]) -> list[int]:
        """Followed co-authors, most joint papers first, then most recently followed."""
        rank = {sid: i for i, sid in enumerate(seed_order)}
        return sorted(self.papers_by_seed,
                      key=lambda sid: (-len(self.papers_by_seed[sid]), rank.get(sid, len(rank))))


def rank_candidates(
    coauthor_rows: list[dict],
    tracked_rows: list[dict],
    exclude_ids: set[int],
) -> list[Candidate]:
    """Score candidates from authorship rows; best first.

    ``coauthor_rows``: one row per (candidate_id, seed_id, paper_id) where the
    candidate and a followed researcher share the paper. Every author of a
    seed's paper appears as a candidate of that seed, so the rows also give
    each paper's author count. ``tracked_rows``: (researcher_id, paper_id) for
    every author of every tracked paper.
    """
    authors_by_paper: dict[int, set[int]] = defaultdict(set)
    for row in coauthor_rows:
        authors_by_paper[row["paper_id"]].update((row["candidate_id"], row["seed_id"]))
    for row in tracked_rows:
        authors_by_paper[row["paper_id"]].add(row["researcher_id"])
    large = {pid for pid, authors in authors_by_paper.items() if len(authors) > MAX_AUTHORS_PER_PAPER}

    candidates: dict[int, Candidate] = {}

    def candidate(rid: int) -> Candidate:
        return candidates.setdefault(rid, Candidate(rid))

    for row in coauthor_rows:
        rid, pid = row["candidate_id"], row["paper_id"]
        if rid in exclude_ids or pid in large:
            continue
        candidate(rid).papers_by_seed.setdefault(row["seed_id"], set()).add(pid)
    for row in tracked_rows:
        rid, pid = row["researcher_id"], row["paper_id"]
        if rid in exclude_ids or pid in large:
            continue
        candidate(rid).tracked_papers.add(pid)

    return sorted(
        candidates.values(),
        key=lambda c: (-c.score, -c.joint_papers, -len(c.tracked_papers), c.researcher_id),
    )


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def describe(candidate: Candidate, seed_order: list[int], names: dict[int, str]) -> str:
    """The reason line: "Co-author of Ana Lee and Bo Kim · 5 joint papers"."""
    if candidate.papers_by_seed:
        named = [names[sid] for sid in candidate.named_seeds(seed_order) if sid in names][:NAMED_COAUTHORS]
        more = candidate.coauthor_count - len(named)
        if not named:
            who = _plural(candidate.coauthor_count, "researcher you follow", "researchers you follow")
        elif more > 0:
            who = f"{', '.join(named)} and {more} more you follow"
        else:
            who = " and ".join(named)
        return f"Co-author of {who} · {_plural(candidate.joint_papers, 'joint paper', 'joint papers')}"
    n = len(candidate.tracked_papers)
    return "Author of a paper you track" if n == 1 else f"Author of {n} papers you track"


def _coauthor_rows(seed_ids: list[int]) -> list[dict]:
    if not seed_ids:
        return []
    placeholders = ",".join(["%s"] * len(seed_ids))
    # a1 by idx_researcher, a2 by idx_publication. uq_researcher_pub makes
    # every row distinct already.
    return fetch_all(
        f"""SELECT a2.researcher_id AS candidate_id, a1.researcher_id AS seed_id,
                   a1.publication_id AS paper_id
            FROM authorship a1
            JOIN authorship a2 ON a2.publication_id = a1.publication_id
                              AND a2.researcher_id <> a1.researcher_id
            WHERE a1.researcher_id IN ({placeholders})""",
        tuple(seed_ids),
    )


def _tracked_rows(paper_ids: list[int]) -> list[dict]:
    if not paper_ids:
        return []
    placeholders = ",".join(["%s"] * len(paper_ids))
    return fetch_all(
        f"SELECT researcher_id, publication_id AS paper_id FROM authorship "
        f"WHERE publication_id IN ({placeholders})",
        tuple(paper_ids),
    )


def _eligible(ids: list[int]) -> dict[int, dict]:
    """Candidates listed in the directory, with their display fields."""
    conditions, params = _directory_conditions(institution=None, field_slug=None, position=None, preset=None)
    placeholders = ",".join(["%s"] * len(ids))
    rows = fetch_all(
        f"""SELECT r.id, r.first_name, r.last_name,
                   COALESCE(i.name, r.affiliation) AS affiliation
            FROM researchers r
            LEFT JOIN institutions i ON i.id = r.institution_id
            WHERE {' AND '.join(conditions)} AND r.id IN ({placeholders})""",
        tuple(params) + tuple(ids),
    )
    return {int(row["id"]): row for row in rows}


def _seed_names(seed_ids: list[int]) -> dict[int, str]:
    if not seed_ids:
        return {}
    placeholders = ",".join(["%s"] * len(seed_ids))
    rows = fetch_all(
        f"SELECT id, CONCAT_WS(' ', first_name, last_name) AS name FROM researchers "
        f"WHERE id IN ({placeholders}) AND hidden = FALSE",
        tuple(seed_ids),
    )
    return {int(r["id"]): r["name"] for r in rows if r["name"]}


def _compute(followed: list[int], tracked: list[int], limit: int) -> list[dict]:
    seeds = followed[:MAX_SEEDS]
    ranked = rank_candidates(_coauthor_rows(seeds), _tracked_rows(tracked), exclude_ids=set(followed))
    ranked = ranked[:_MAX_CANDIDATES_CHECKED]

    chosen: list[tuple[Candidate, dict]] = []
    for start in range(0, len(ranked), _ELIGIBILITY_CHUNK):
        chunk = ranked[start:start + _ELIGIBILITY_CHUNK]
        eligible = _eligible([c.researcher_id for c in chunk])
        chosen.extend((c, eligible[c.researcher_id]) for c in chunk if c.researcher_id in eligible)
        if len(chosen) >= limit:
            break
    chosen = chosen[:limit]

    named_ids = sorted({sid for c, _ in chosen for sid in c.named_seeds(seeds)[:NAMED_COAUTHORS]})
    names = _seed_names(named_ids)
    items = []
    for c, row in chosen:
        coauthors = [{"id": sid, "name": names[sid]}
                     for sid in c.named_seeds(seeds) if sid in names][:NAMED_COAUTHORS]
        items.append({
            "id": c.researcher_id,
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "affiliation": row["affiliation"],
            "reason": describe(c, seeds, names),
            "coauthors": coauthors,
            "coauthor_count": c.coauthor_count,
            "joint_papers": c.joint_papers,
            "tracked_papers": len(c.tracked_papers),
        })
    return items


def get_suggested_researchers(user_id: int, limit: int = SUGGESTIONS_LIMIT) -> list[dict]:
    """Researchers to suggest to this user, best first (at most ``limit``)."""
    followed = get_followed_researcher_ids(user_id)
    tracked = get_tracked_paper_ids(user_id)
    if not followed and not tracked:
        return []
    key = (user_id, limit, tuple(followed), tuple(sorted(tracked)))
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    items = _compute(followed, tracked, limit)
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX_ENTRIES:
            for stale in [k for k, (exp, _) in _cache.items() if exp <= now] or list(_cache)[: _CACHE_MAX_ENTRIES // 4]:
                _cache.pop(stale, None)
        # One entry per user: drop the user's older keys.
        for old in [k for k in _cache if k[0] == user_id]:
            _cache.pop(old, None)
        _cache[key] = (now + CACHE_TTL_SECONDS, items)
    return items


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
