"""A paper's authors come in one order in every view, against a real MySQL.

Two pages that list the same authors differently leave two of them with the same
author_order (paper 246033: Kospentaris 1 from his page, Geromichalos 1 from
his). Sorted by author_order alone, MySQL returned such ties one way or the
other depending on which papers were fetched together.

Runs when TEST_MYSQL_HOST is set (see test_hidden_researchers_mysql.py).
"""
import os
import random
import uuid
from unittest.mock import patch

import pytest

from backend.database import connection, papers
from backend.database.schema import _TABLE_DEFINITIONS
from tests.test_hidden_researchers_mysql import _connect

PAPERS = 40
AUTHORS = 6


@pytest.fixture
def author_ids():
    """{paper_id: researcher ids in the expected order}; authors 1-2 and 4-5 tie."""
    if not os.environ.get("TEST_MYSQL_HOST"):
        pytest.skip("TEST_MYSQL_HOST not set")
    name = f"authors_{uuid.uuid4().hex[:8]}"
    admin = _connect()
    admin.cursor().execute(f"CREATE DATABASE {name}")
    conn = _connect(name)
    cur = conn.cursor()
    for ddl in _TABLE_DEFINITIONS.values():
        cur.execute(ddl)
    rng = random.Random(1)
    people = []
    for n in range(60):
        cur.execute("INSERT INTO researchers (first_name, last_name) VALUES (%s, %s)", (f"First{n}", f"Last{n}"))
        people.append(cur.lastrowid)
    expected = {}
    for n in range(PAPERS):
        cur.execute("INSERT INTO papers (title, source_url) VALUES (%s, 'https://a.example/')", (f"Paper {n}",))
        paper = cur.lastrowid
        expected[paper] = rng.sample(people, AUTHORS)
        cur.executemany("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                        [(r, paper, order) for r, order in zip(expected[paper], (1, 1, 3, 4, 4, 5))])
    conn.commit()
    with patch.object(connection, "get_connection", side_effect=lambda: _connect(name)):
        try:
            yield expected
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {name}")
            admin.close()


def test_tied_authors_keep_one_order_whatever_is_fetched_with_them(author_ids):
    rng = random.Random(2)
    ids = list(author_ids)
    for size in (1, 2, 3, 4, 5, 6, 8, 10, 20, 40):
        for _ in range(3):
            batch = rng.sample(ids, size)
            got = papers.get_authors_for_papers(batch)
            assert {p: [a["id"] for a in got[p]] for p in batch} == {p: author_ids[p] for p in batch}
