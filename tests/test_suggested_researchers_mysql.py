"""'Suggested for you' against a real MySQL server: the queries and the directory guard.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); see
tests/test_email_login_mysql.py for running it locally.
"""
from __future__ import annotations

import uuid

import pytest

from backend.database.schema import _TABLE_DEFINITIONS
from tests.test_email_login_mysql import HOST, _admin_connection, _server_params

# id, first, last, hidden, openalex id
RESEARCHERS = [
    (1, "Ana", "Lee", False, "A1"),        # followed
    (2, "Bo", "Kim", False, "A2"),         # followed
    (10, "Cara", "Diaz", False, "A10"),    # writes with both follows
    (11, "Dan", "Eck", False, "A11"),      # three papers with Ana
    (12, "Eve", "Fox", False, "A12"),      # one paper with Bo
    (13, "Null", "Gray", True, "A13"),     # hidden placeholder
    (14, "H.", "T.", False, "A14"),        # initials-only stub
    (15, "Ida", "Hale", False, None),      # no OpenAlex ID and no page: not listed
    (16, "Jo", "Ito", False, "A16"),       # only on a tracked paper
]
# paper id -> author ids
PAPERS = {
    100: [1, 2, 10],
    101: [1, 10],
    200: [1, 11], 201: [1, 11], 202: [1, 11],
    300: [2, 12],
    400: [1, 13, 14, 15],
    500: [16, 99],
    # A consortium paper: 17 authors, ignored.
    600: [1] + list(range(1000, 1016)),
}


@pytest.fixture
def db(monkeypatch):
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    from mysql.connector.pooling import MySQLConnectionPool
    import backend.database.connection as connection
    from backend.database import suggestions

    name = f"suggest_{uuid.uuid4().hex[:8]}"
    admin = _admin_connection()
    cur = admin.cursor()
    cur.execute(f"CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    cur.execute(f"USE {name}")
    for ddl in _TABLE_DEFINITIONS.values():
        cur.execute(ddl)
    # Added by a create_tables migration, not the base DDL.
    cur.execute("ALTER TABLE researchers ADD COLUMN openalex_author_id VARCHAR(64) DEFAULT NULL")
    for rid, first, last, hidden, oa in RESEARCHERS:
        cur.execute("INSERT INTO researchers (id, first_name, last_name, hidden, openalex_author_id) "
                    "VALUES (%s, %s, %s, %s, %s)", (rid, first, last, hidden, oa))
    cur.execute("INSERT INTO researchers (id, first_name, last_name, openalex_author_id) VALUES "
                + ",".join(f"({i}, 'Big', 'Team{i}', 'B{i}')" for i in [99, *range(1000, 1016)]))
    for pid, authors in PAPERS.items():
        cur.execute("INSERT INTO papers (id, title, title_hash, status) VALUES (%s, %s, %s, 'working_paper')",
                    (pid, f"Paper {pid}", f"h{pid}"))
        for order, rid in enumerate(authors, 1):
            cur.execute("INSERT INTO authorship (researcher_id, publication_id, author_order) "
                        "VALUES (%s, %s, %s)", (rid, pid, order))
    cur.execute("INSERT INTO users (id, google_id, email) VALUES (1, 'g1', 'one@example.com'), "
                "(2, 'g2', 'two@example.com')")
    cur.execute("INSERT INTO user_follows (user_id, researcher_id) VALUES (1, 1), (1, 2)")
    cur.execute("INSERT INTO user_tracked_papers (user_id, paper_id) VALUES (1, 500), (2, 500)")
    admin.commit()
    admin.autocommit = True

    pool = MySQLConnectionPool(
        pool_name=f"sg_{uuid.uuid4().hex[:8]}", pool_size=3,
        database=name, charset="utf8mb4", collation="utf8mb4_unicode_ci", **_server_params(),
    )
    monkeypatch.setattr(connection, "_pool", pool)
    suggestions.clear_cache()
    try:
        yield cur
    finally:
        suggestions.clear_cache()
        try:
            pool._remove_connections()
        except Exception:
            pass
        cur.execute(f"DROP DATABASE {name}")
        admin.close()


def test_ranks_coauthors_of_follows_and_drops_junk(db):
    from backend.database.suggestions import get_suggested_researchers

    items = get_suggested_researchers(1)
    # 10: 2 papers x 2 follows = 4; 11: 3 x 1; 12: 1 x 1; 16: tracked paper only (0.5).
    # 13 hidden, 14 initials, 15 unlisted, 99 and the consortium authors are left out.
    assert [i["id"] for i in items] == [10, 11, 12, 16, 99]
    by_id = {i["id"]: i for i in items}
    assert by_id[10]["reason"] == "Co-author of Ana Lee and Bo Kim · 2 joint papers"
    assert by_id[11]["reason"] == "Co-author of Ana Lee · 3 joint papers"
    assert by_id[16]["reason"] == "Author of a paper you track"
    assert by_id[10]["affiliation"] is None and by_id[10]["first_name"] == "Cara"


def test_followed_researchers_are_never_suggested(db):
    from backend.database.suggestions import get_suggested_researchers
    from backend.database.users import add_follow

    add_follow(1, 10)
    ids = [i["id"] for i in get_suggested_researchers(1)]
    assert 10 not in ids and 1 not in ids and 2 not in ids
    assert ids[0] == 11


def test_tracked_papers_alone_give_suggestions(db):
    from backend.database.suggestions import get_suggested_researchers

    assert [i["id"] for i in get_suggested_researchers(2)] == [16, 99]
