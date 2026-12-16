"""Schema creation, migrations, and seeding."""
from __future__ import annotations

import logging

import mysql.connector
from mysql.connector import Error

from backend.config import db_config
from backend.database.connection import get_connection, execute_query
from backend.database.snapshots import STATUS_ORDER


def create_database() -> None:
    """Create the database if it doesn't exist."""
    conn = None
    try:
        conn = mysql.connector.connect(
            host=db_config['host'],
            user=db_config['user'],
            password=db_config['password']
        )
        cursor = conn.cursor()
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{db_config['database']}`")
        logging.info(f"Database '{db_config['database']}' created or already exists.")
    except Error as e:
        logging.error("Error creating database: %s", type(e).__name__)
    finally:
        if conn is not None and conn.is_connected():
            cursor.close()
            conn.close()


def _migrate_fk_cascade(cursor: object, table: str, column: str, ref_table: str,
                        ref_column: str) -> None:
    """Ensure FK on (table.column -> ref_table.ref_column) has ON DELETE CASCADE.
    Idempotent: skips if CASCADE already in place."""
    cursor.execute(
        "SELECT rc.CONSTRAINT_NAME, rc.DELETE_RULE "
        "FROM information_schema.REFERENTIAL_CONSTRAINTS rc "
        "JOIN information_schema.KEY_COLUMN_USAGE kcu "
        "  ON rc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
        "  AND rc.CONSTRAINT_SCHEMA = kcu.CONSTRAINT_SCHEMA "
        "WHERE kcu.TABLE_SCHEMA = DATABASE() AND kcu.TABLE_NAME = %s "
        "AND kcu.COLUMN_NAME = %s AND kcu.REFERENCED_TABLE_NAME = %s",
        (table, column, ref_table),
    )
    row = cursor.fetchone()
    if row and row[1] == 'CASCADE':
        return

    cursor.execute(
        "SELECT CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
        "AND COLUMN_NAME = %s AND REFERENCED_TABLE_NAME IS NOT NULL",
        (table, column),
    )
    for (name,) in cursor.fetchall():
        cursor.execute(f"ALTER TABLE `{table}` DROP FOREIGN KEY `{name}`")

    cursor.execute(
        f"ALTER TABLE `{table}` ADD FOREIGN KEY (`{column}`) "
        f"REFERENCES `{ref_table}`(`{ref_column}`) ON DELETE CASCADE"
    )


# v3: a new_paper event dated from a page's first-seen version
# (feed_events.first_seen_baseline, backend.pipeline.page_history) needs one
# archived version instead of two. Keep scripts/monitor.py's copy equal.
SNAPSHOT_GUARD_TRIGGER = "trg_feed_events_snapshot_guard_v3"
# Earlier guards, dropped once the current one is installed.
_SUPERSEDED_SNAPSHOT_GUARDS = ("trg_feed_events_snapshot_guard", "trg_feed_events_snapshot_guard_v2")
REQUIRED_SCHEMA_QUERY = """SELECT (
    (SELECT COUNT(*) FROM information_schema.TRIGGERS
     WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s) = 1
    AND (SELECT COUNT(*) FROM information_schema.COLUMNS
         WHERE TABLE_SCHEMA = DATABASE() AND
           ((TABLE_NAME = 'feed_events' AND COLUMN_NAME = 'recorded_at') OR
            (TABLE_NAME = 'html_content' AND COLUMN_NAME = 'has_stored_content') OR
            (TABLE_NAME = 'html_content' AND COLUMN_NAME = 'extraction_retry_at') OR
            (TABLE_NAME = 'html_content' AND COLUMN_NAME = 'extracted_untruncated') OR
            (TABLE_NAME = 'researchers' AND COLUMN_NAME = 'hidden') OR
            (TABLE_NAME = 'researchers' AND COLUMN_NAME = 'institution_id') OR
            (TABLE_NAME = 'user_notification_prefs' AND COLUMN_NAME = 'digest_choice_pending') OR
            (TABLE_NAME = 'users' AND COLUMN_NAME = 'sessions_revoked_at') OR
            (TABLE_NAME = 'feed_events' AND COLUMN_NAME = 'first_seen_baseline') OR
            (TABLE_NAME = 'html_snapshots' AND COLUMN_NAME = 'text_compressed'))) = 10
    AND (SELECT COUNT(DISTINCT INDEX_NAME) FROM information_schema.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'html_content'
           AND INDEX_NAME IN ('idx_extraction_state', 'idx_extracted_at')) = 2
    AND (SELECT COUNT(DISTINCT TABLE_NAME, INDEX_NAME) FROM information_schema.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE() AND INDEX_TYPE = 'FULLTEXT' AND
           ((TABLE_NAME = 'papers' AND INDEX_NAME = 'ft_title_abstract') OR
            (TABLE_NAME = 'researchers' AND INDEX_NAME = 'ft_name'))) = 2
    AND (SELECT COUNT(*) FROM information_schema.TABLES
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME IN ('digest_deliveries', 'enrichment_daily_budget', 'institutions',
                              'researcher_affiliation_checks',
                              'researcher_affiliation_changes', 'researcher_bio_quotes',
                              'revoked_sessions', 'user_tracked_papers')) = 8
) AS schema_ready"""


def _ensure_digest_opt_in_schema(cursor) -> None:
    """Make the weekly digest opt-in for accounts created from now on.

    Adds the sign-up question's columns and turns the column default off.
    Stored rows keep their ``digest_enabled`` value: existing users'
    choices are not changed, and they are not asked again
    (``digest_choice_pending`` is FALSE for them).
    """
    for col, definition in (
        ("digest_choice_pending", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("digest_choice_at", "DATETIME DEFAULT NULL"),
    ):
        try:
            cursor.execute(f"ALTER TABLE user_notification_prefs ADD COLUMN {col} {definition}")
        except Exception as e:
            if getattr(e, 'errno', None) != 1060:
                logging.warning("Migration warning for user_notification_prefs.%s: %s", col, e)
    try:
        cursor.execute(
            "ALTER TABLE user_notification_prefs ALTER COLUMN digest_enabled SET DEFAULT FALSE"
        )
    except Exception as e:
        logging.warning("Migration: user_notification_prefs.digest_enabled default: %s", e)


def _ensure_snapshot_guard(cursor) -> None:
    """Install the new guard before removing its predecessor; never fail open."""
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.TRIGGERS "
        "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s",
        (SNAPSHOT_GUARD_TRIGGER,),
    )
    if cursor.fetchone()[0] != 1:
        cursor.execute(f"""CREATE TRIGGER {SNAPSHOT_GUARD_TRIGGER}
                            BEFORE INSERT ON feed_events
                            FOR EACH ROW
                            BEGIN
                                DECLARE v_source_url VARCHAR(2048) CHARACTER SET utf8mb4
                                    COLLATE utf8mb4_unicode_ci;
                                DECLARE v_snapshot_count INT DEFAULT 0;
                                DECLARE v_required INT DEFAULT 2;

                                IF NEW.event_type = 'new_paper' THEN
                                    SELECT COALESCE(NEW.event_source_url, source_url) INTO v_source_url
                                    FROM papers WHERE id = NEW.paper_id;

                                    IF v_source_url IS NOT NULL
                                       AND v_source_url NOT LIKE 'newsletter://%' THEN
                                        SELECT COALESCE(MAX(cnt), 0) INTO v_snapshot_count
                                        FROM (
                                            SELECT COUNT(*) AS cnt
                                            FROM html_snapshots
                                            WHERE url_id IN (
                                                SELECT id FROM researcher_urls
                                                WHERE url = v_source_url
                                                    COLLATE utf8mb4_unicode_ci
                                            )
                                            GROUP BY url_id
                                        ) sub;
                                    END IF;

                                    IF NEW.first_seen_baseline THEN
                                        SET v_required = 1;
                                    END IF;
                                    IF v_snapshot_count < v_required THEN
                                        SIGNAL SQLSTATE '45000'
                                        SET MESSAGE_TEXT = 'new_paper blocked: source URL lacks baseline snapshots';
                                    END IF;
                                END IF;
                            END
        """)
    for name in _SUPERSEDED_SNAPSHOT_GUARDS:
        cursor.execute(f"DROP TRIGGER IF EXISTS {name}")


def _ensure_content_metadata(cursor) -> None:
    """Index content presence so queue counts never scan MEDIUMTEXT payloads."""
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'html_content' AND COLUMN_NAME = 'has_stored_content'"
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute("""ALTER TABLE html_content
            ADD COLUMN has_stored_content BOOLEAN GENERATED ALWAYS AS
            ((content IS NOT NULL AND OCTET_LENGTH(content) > 0)
             OR (raw_html IS NOT NULL AND OCTET_LENGTH(raw_html) > 0)) VIRTUAL""")
    for name, columns in (
        ('idx_extraction_state', 'has_stored_content, url_id, content_hash, extracted_hash'),
        ('idx_extracted_at', 'extracted_at'),
        # Covers the cooled-down-page lookup in get_urls_needing_extraction,
        # which must not read MEDIUMTEXT rows.
        ('idx_extraction_retry', 'extraction_retry_at, url_id, extraction_failed_hash, content_hash'),
    ):
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'html_content' AND INDEX_NAME = %s", (name,),
        )
        if cursor.fetchone()[0] == 0:
            cursor.execute(f"ALTER TABLE html_content ADD INDEX {name} ({columns}), ALGORITHM=INPLACE, LOCK=NONE")


# The feed shows each paper once, at its latest visible event
# (papers.latest_visible_event_sql): a NOT EXISTS probe on the same paper's
# later events, ordered by (created_at, id), that also reads event_type and the
# statuses. This index matches that order and covers those columns, so the
# probe never reads the table rows. Not part of REQUIRED_SCHEMA_QUERY: the
# query is correct without it, only slower.
FEED_LATEST_EVENT_INDEX = "idx_paper_latest"
FEED_LATEST_EVENT_INDEX_COLUMNS = "paper_id, created_at, id, event_type, old_status, new_status"


def _ensure_feed_latest_event_index(cursor) -> None:
    """Add FEED_LATEST_EVENT_INDEX to feed_events once (online, idempotent).

    Best effort: a failure is logged and startup goes on.
    """
    try:
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'feed_events' AND INDEX_NAME = %s", (FEED_LATEST_EVENT_INDEX,),
        )
        if cursor.fetchone()[0] == 0:
            cursor.execute("SELECT @@SESSION.lock_wait_timeout")
            previous_wait = cursor.fetchone()[0]
            # LOCK=NONE still takes a brief exclusive metadata lock at the start
            # and end. Behind a long transaction on feed_events it would wait
            # (default: a year) and queue every feed query behind it: give up
            # after 30 s instead; the next boot retries.
            cursor.execute("SET SESSION lock_wait_timeout = 30")
            try:
                cursor.execute(
                    f"ALTER TABLE feed_events ADD INDEX {FEED_LATEST_EVENT_INDEX} "
                    f"({FEED_LATEST_EVENT_INDEX_COLUMNS}), ALGORITHM=INPLACE, LOCK=NONE"
                )
            finally:
                cursor.execute("SET SESSION lock_wait_timeout = %s", (previous_wait,))
    except Exception as e:
        if getattr(e, 'errno', None) != 1061:
            logging.warning("Migration warning for feed_events.%s: %s", FEED_LATEST_EVENT_INDEX, e)


_TABLE_DEFINITIONS = {
    "researchers": """
        CREATE TABLE IF NOT EXISTS researchers (
            id INT AUTO_INCREMENT PRIMARY KEY,
            last_name VARCHAR(255) NOT NULL,
            first_name VARCHAR(255) NOT NULL,
            position VARCHAR(255),
            affiliation VARCHAR(255),
            description TEXT,
            description_updated_at DATETIME DEFAULT NULL,
            hidden BOOLEAN NOT NULL DEFAULT FALSE,
            institution_id INT DEFAULT NULL,
            INDEX idx_name (last_name, first_name),
            INDEX idx_affiliation (affiliation),
            INDEX idx_institution (institution_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # One row per institution (backend/institutions.py): researchers.affiliation
    # keeps the string as found, researchers.institution_id points here. No
    # foreign key: deleting an institution must never cascade to researchers.
    "institutions": """
        CREATE TABLE IF NOT EXISTS institutions (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(255) NOT NULL,
            name_key VARCHAR(255) NOT NULL,
            curated BOOLEAN NOT NULL DEFAULT FALSE,
            ror_id VARCHAR(64) DEFAULT NULL,
            openalex_id VARCHAR(64) DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_name_key (name_key),
            INDEX idx_name (name)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "researcher_urls": """
        CREATE TABLE IF NOT EXISTS researcher_urls (
            id INT AUTO_INCREMENT PRIMARY KEY,
            researcher_id INT NOT NULL,
            page_type VARCHAR(255) NOT NULL,
            url VARCHAR(2048) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            consecutive_failures INT NOT NULL DEFAULT 0,
            deactivated_at DATETIME DEFAULT NULL,
            deactivation_reason VARCHAR(255) DEFAULT NULL,
            ownership_flag VARCHAR(32) DEFAULT NULL,
            ownership_flagged_at DATETIME DEFAULT NULL,
            scrape_checked_at DATETIME DEFAULT NULL,
            UNIQUE KEY uq_researcher_url (researcher_id, url(500)),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE,
            INDEX idx_is_active (is_active)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "papers": """
        CREATE TABLE IF NOT EXISTS papers (
            id INT AUTO_INCREMENT PRIMARY KEY,
            source_url VARCHAR(2048),
            title TEXT,
            title_hash CHAR(64) DEFAULT NULL,
            year VARCHAR(4),
            venue TEXT,
            abstract TEXT DEFAULT NULL,
            discovered_at DATETIME,
            status ENUM('published', 'accepted', 'revise_and_resubmit', 'reject_and_resubmit', 'working_paper', 'work_in_progress') DEFAULT NULL,
            draft_url VARCHAR(2048) DEFAULT NULL,
            draft_url_status ENUM('unchecked', 'valid', 'invalid', 'timeout') DEFAULT 'unchecked',
            draft_url_checked_at DATETIME DEFAULT NULL,
            is_seed BOOLEAN NOT NULL DEFAULT FALSE,
            doi VARCHAR(255) DEFAULT NULL,
            openalex_id VARCHAR(255) DEFAULT NULL,
            enrichment_attempted_at DATETIME DEFAULT NULL,
            INDEX idx_enrichment_queue (openalex_id, enrichment_attempted_at),
            UNIQUE KEY uq_title_hash (title_hash),
            INDEX idx_discovered_at (discovered_at),
            INDEX idx_status (status),
            INDEX idx_year (year),
            INDEX idx_is_seed (is_seed)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "html_content": """
        CREATE TABLE IF NOT EXISTS html_content (
            id INT AUTO_INCREMENT PRIMARY KEY,
            url_id INT NOT NULL,
            content MEDIUMTEXT,
            content_hash VARCHAR(64),
            timestamp DATETIME,
            researcher_id INT,
            extracted_at DATETIME,
            extracted_hash VARCHAR(64),
            extraction_failures INT NOT NULL DEFAULT 0,
            extraction_failed_hash VARCHAR(64) DEFAULT NULL,
            extraction_retry_at DATETIME DEFAULT NULL,
            extracted_untruncated BOOLEAN NOT NULL DEFAULT FALSE,
            content_changed_at DATETIME DEFAULT NULL,
            UNIQUE KEY uq_url_id (url_id),
            INDEX idx_url_id_ts (url_id, timestamp),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE,
            FOREIGN KEY (url_id) REFERENCES researcher_urls(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "html_snapshots": """
        CREATE TABLE IF NOT EXISTS html_snapshots (
            id INT AUTO_INCREMENT PRIMARY KEY,
            url_id INT NOT NULL,
            text_content_hash VARCHAR(64) NOT NULL,
            raw_html_hash VARCHAR(64) NOT NULL,
            raw_html_compressed MEDIUMBLOB NOT NULL,
            text_compressed MEDIUMBLOB DEFAULT NULL,
            snapshot_at DATETIME NOT NULL,
            first_seen_at DATETIME DEFAULT NULL,
            UNIQUE KEY uq_url_snapshot (url_id, text_content_hash),
            FOREIGN KEY (url_id) REFERENCES researcher_urls(id) ON DELETE CASCADE,
            INDEX idx_url_id_snapshot (url_id, snapshot_at DESC)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "authorship": """
        CREATE TABLE IF NOT EXISTS authorship (
            id INT AUTO_INCREMENT PRIMARY KEY,
            researcher_id INT NOT NULL,
            publication_id INT NOT NULL,
            author_order INT,
            UNIQUE KEY uq_researcher_pub (researcher_id, publication_id),
            INDEX idx_researcher (researcher_id),
            INDEX idx_publication (publication_id),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE,
            FOREIGN KEY (publication_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "research_fields": """
        CREATE TABLE IF NOT EXISTS research_fields (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(255) NOT NULL,
            slug VARCHAR(255) NOT NULL,
            UNIQUE KEY uq_slug (slug)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "researcher_fields": """
        CREATE TABLE IF NOT EXISTS researcher_fields (
            researcher_id INT NOT NULL,
            field_id INT NOT NULL,
            PRIMARY KEY (researcher_id, field_id),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE,
            FOREIGN KEY (field_id) REFERENCES research_fields(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "jel_codes": """
        CREATE TABLE IF NOT EXISTS jel_codes (
            code VARCHAR(10) NOT NULL PRIMARY KEY,
            name VARCHAR(255) NOT NULL,
            parent_code VARCHAR(10) DEFAULT NULL,
            INDEX idx_parent (parent_code)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "researcher_jel_codes": """
        CREATE TABLE IF NOT EXISTS researcher_jel_codes (
            researcher_id INT NOT NULL,
            jel_code VARCHAR(10) NOT NULL,
            classified_at DATETIME NOT NULL,
            PRIMARY KEY (researcher_id, jel_code),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE,
            FOREIGN KEY (jel_code) REFERENCES jel_codes(code) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Incremental JEL classification state: one row per researcher the job
    # has looked at. input_hash fingerprints the bio/papers/topics that were
    # sent to the LLM, so unchanged researchers are never sent twice.
    "researcher_jel_state": """
        CREATE TABLE IF NOT EXISTS researcher_jel_state (
            researcher_id INT NOT NULL PRIMARY KEY,
            input_hash CHAR(64) DEFAULT NULL,
            source VARCHAR(16) NOT NULL,
            used_bio BOOLEAN NOT NULL DEFAULT FALSE,
            model VARCHAR(100) DEFAULT NULL,
            checked_at DATETIME NOT NULL,
            attempts INT NOT NULL DEFAULT 0,
            INDEX idx_checked_at (checked_at),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Latest provider quota/account refusal per caller (e.g. 'extraction'),
    # so lower-priority LLM jobs (JEL classification) can yield to extraction.
    "llm_quota_signals": """
        CREATE TABLE IF NOT EXISTS llm_quota_signals (
            source VARCHAR(32) NOT NULL PRIMARY KEY,
            limited_at DATETIME NOT NULL,
            retry_after_seconds INT DEFAULT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Weekly top-5 journal coverage (backend/coverage/top5_job.py), shown on /about.
    # One row per attempt; status 'failed' rows only throttle boot-time catch-ups.
    "top5_coverage_runs": """
        CREATE TABLE IF NOT EXISTS top5_coverage_runs (
            id INT AUTO_INCREMENT PRIMARY KEY,
            computed_at DATETIME NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'ok',
            error VARCHAR(500) DEFAULT NULL,
            from_year SMALLINT NOT NULL,
            until_year SMALLINT NOT NULL,
            articles INT DEFAULT NULL,
            observed INT DEFAULT NULL,
            tracked_articles INT DEFAULT NULL,
            tracked_observed INT DEFAULT NULL,
            summary JSON DEFAULT NULL,
            duration_seconds INT DEFAULT NULL,
            INDEX idx_computed_at (computed_at),
            INDEX idx_status_computed_at (status, computed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Paced bio backfill (issue #258): last attempt per researcher, so a HOME
    # page with no usable bio is not sent to the LLM again until it changes.
    "researcher_bio_backfill": """
        CREATE TABLE IF NOT EXISTS researcher_bio_backfill (
            researcher_id INT NOT NULL PRIMARY KEY,
            url_id INT DEFAULT NULL,
            content_hash VARCHAR(64) DEFAULT NULL,
            outcome VARCHAR(16) NOT NULL,
            attempted_at DATETIME NOT NULL,
            attempts INT NOT NULL DEFAULT 0,
            INDEX idx_attempted_at (attempted_at),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # One row per researcher: the last read of their own homepage for the
    # employer it states (backend/pipeline/page_affiliation.py).
    # homepage_affiliation is the stored value the page last set or confirmed;
    # later reads that find no employer leave it, so the mark lasts while
    # researchers.affiliation still equals it.
    "researcher_affiliation_checks": """
        CREATE TABLE IF NOT EXISTS researcher_affiliation_checks (
            researcher_id INT NOT NULL PRIMARY KEY,
            url_id INT DEFAULT NULL,
            content_hash VARCHAR(64) DEFAULT NULL,
            outcome VARCHAR(16) NOT NULL,
            page_affiliation VARCHAR(255) DEFAULT NULL,
            homepage_affiliation VARCHAR(255) DEFAULT NULL,
            checked_at DATETIME NOT NULL,
            INDEX idx_checked_at (checked_at),
            INDEX idx_outcome (outcome),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Append-only: every affiliation/job-title change made from a homepage,
    # with the values before, so scripts/undo_page_affiliations.py can
    # restore them. undone_at closes a row: undo_outcome 'restored', or
    # 'drifted' when the values had changed since and were left alone.
    "researcher_affiliation_changes": """
        CREATE TABLE IF NOT EXISTS researcher_affiliation_changes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            researcher_id INT NOT NULL,
            url_id INT DEFAULT NULL,
            content_hash VARCHAR(64) DEFAULT NULL,
            previous_affiliation VARCHAR(255) DEFAULT NULL,
            new_affiliation VARCHAR(255) DEFAULT NULL,
            previous_position VARCHAR(255) DEFAULT NULL,
            new_position VARCHAR(255) DEFAULT NULL,
            changed_at DATETIME NOT NULL,
            undone_at DATETIME DEFAULT NULL,
            undo_outcome VARCHAR(16) DEFAULT NULL,
            INDEX idx_researcher (researcher_id, id),
            INDEX idx_changed_at (changed_at),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Every bio quoted word for word from a researcher's homepage
    # (backend/pipeline/bio_quote.py): researchers.description is a quote when
    # SHA2(description, 256) is listed here for that researcher, else AI-written.
    "researcher_bio_quotes": """
        CREATE TABLE IF NOT EXISTS researcher_bio_quotes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            researcher_id INT NOT NULL,
            text_hash CHAR(64) NOT NULL,
            source_url VARCHAR(2048) DEFAULT NULL,
            quoted_at DATETIME NOT NULL,
            UNIQUE KEY uq_researcher_text (researcher_id, text_hash),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "paper_topics": """
        CREATE TABLE IF NOT EXISTS paper_topics (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            openalex_topic_id VARCHAR(255) NOT NULL,
            topic_name VARCHAR(500) NOT NULL,
            subfield_name VARCHAR(255) DEFAULT NULL,
            field_name VARCHAR(255) DEFAULT NULL,
            domain_name VARCHAR(255) DEFAULT NULL,
            score DECIMAL(5,4) DEFAULT NULL,
            UNIQUE KEY uq_paper_topic (paper_id, openalex_topic_id),
            INDEX idx_paper_id (paper_id),
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "scrape_log": """
        CREATE TABLE IF NOT EXISTS scrape_log (
            id INT AUTO_INCREMENT PRIMARY KEY,
            started_at DATETIME NOT NULL,
            finished_at DATETIME,
            status ENUM('running', 'completed', 'failed', 'interrupted') DEFAULT 'running',
            is_fetch_run BOOLEAN NOT NULL DEFAULT FALSE,
            resumed_count INT NOT NULL DEFAULT 0,
            urls_checked INT DEFAULT 0,
            urls_changed INT DEFAULT 0,
            pubs_extracted INT DEFAULT 0,
            prompt_tokens_total INT DEFAULT 0,
            completion_tokens_total INT DEFAULT 0,
            error_message TEXT,
            INDEX idx_scrape_status (status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "researcher_snapshots": """
        CREATE TABLE IF NOT EXISTS researcher_snapshots (
            id INT AUTO_INCREMENT PRIMARY KEY,
            researcher_id INT NOT NULL,
            position VARCHAR(255),
            affiliation VARCHAR(255),
            description TEXT,
            scraped_at DATETIME NOT NULL,
            source_url VARCHAR(2048),
            content_hash VARCHAR(64),
            INDEX idx_researcher_time (researcher_id, scraped_at),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "paper_snapshots": """
        CREATE TABLE IF NOT EXISTS paper_snapshots (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            title TEXT DEFAULT NULL,
            status ENUM('published', 'accepted', 'revise_and_resubmit', 'reject_and_resubmit', 'working_paper', 'work_in_progress') DEFAULT NULL,
            venue TEXT,
            abstract TEXT,
            draft_url VARCHAR(2048) DEFAULT NULL,
            draft_url_status ENUM('unchecked', 'valid', 'invalid', 'timeout') DEFAULT 'unchecked',
            year VARCHAR(4),
            scraped_at DATETIME NOT NULL,
            source_url VARCHAR(2048),
            content_hash VARCHAR(64),
            INDEX idx_paper_time (paper_id, scraped_at),
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "paper_urls": """
        CREATE TABLE IF NOT EXISTS paper_urls (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            url VARCHAR(2048) NOT NULL,
            discovered_at DATETIME NOT NULL,
            UNIQUE KEY uq_paper_url (paper_id, url(500)),
            INDEX idx_paper_id (paper_id),
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "llm_usage": """
        CREATE TABLE IF NOT EXISTS llm_usage (
            id INT AUTO_INCREMENT PRIMARY KEY,
            called_at DATETIME NOT NULL,
            call_type ENUM('publication_extraction','description_extraction','researcher_disambiguation','jel_classification','diff_extraction') NOT NULL,
            model VARCHAR(100) NOT NULL,
            prompt_tokens INT NOT NULL DEFAULT 0,
            completion_tokens INT NOT NULL DEFAULT 0,
            total_tokens INT NOT NULL DEFAULT 0,
            estimated_cost_usd DECIMAL(10,6) DEFAULT NULL,
            context_url VARCHAR(2048) DEFAULT NULL,
            researcher_id INT DEFAULT NULL,
            scrape_log_id INT DEFAULT NULL,
            INDEX idx_called_at (called_at),
            INDEX idx_call_type (call_type),
            INDEX idx_scrape_log (scrape_log_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "feed_events": """
        CREATE TABLE IF NOT EXISTS feed_events (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            event_type ENUM('new_paper', 'status_change', 'title_change') NOT NULL,
            old_status ENUM('published','accepted','revise_and_resubmit','reject_and_resubmit','working_paper','work_in_progress') DEFAULT NULL,
            new_status ENUM('published','accepted','revise_and_resubmit','reject_and_resubmit','working_paper','work_in_progress') DEFAULT NULL,
            old_title TEXT DEFAULT NULL,
            new_title TEXT DEFAULT NULL,
            event_venue TEXT DEFAULT NULL,
            event_source_url VARCHAR(2048) DEFAULT NULL,
            event_metadata_captured BOOLEAN NOT NULL DEFAULT FALSE,
            first_seen_baseline BOOLEAN NOT NULL DEFAULT FALSE,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            recorded_at DATETIME(6) NULL DEFAULT CURRENT_TIMESTAMP(6),
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE,
            INDEX idx_paper_id (paper_id),
            INDEX idx_created_at (created_at),
            INDEX idx_event_type (event_type)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "review_batch_jobs": """
        CREATE TABLE IF NOT EXISTS review_batch_jobs (
            id INT AUTO_INCREMENT PRIMARY KEY,
            openai_batch_id VARCHAR(255) NOT NULL UNIQUE,
            input_file_id VARCHAR(255) NOT NULL,
            output_file_id VARCHAR(255) DEFAULT NULL,
            status ENUM('submitted','validating','in_progress','finalizing','completed','failed','expired','cancelled') DEFAULT 'submitted',
            event_count INT DEFAULT 0,
            model VARCHAR(100) NOT NULL,
            created_at DATETIME NOT NULL,
            completed_at DATETIME DEFAULT NULL,
            prompt_tokens INT DEFAULT 0,
            completion_tokens INT DEFAULT 0,
            cost_usd DECIMAL(10,6) DEFAULT NULL,
            error_message TEXT DEFAULT NULL,
            INDEX idx_status (status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "openalex_coauthors": """
        CREATE TABLE IF NOT EXISTS openalex_coauthors (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            display_name VARCHAR(500) NOT NULL,
            openalex_author_id VARCHAR(255) DEFAULT NULL,
            UNIQUE KEY uq_paper_name (paper_id, display_name(200)),
            INDEX idx_paper_id (paper_id),
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "paper_links": """
        CREATE TABLE IF NOT EXISTS paper_links (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            url VARCHAR(2048) NOT NULL,
            link_type ENUM('pdf', 'ssrn', 'nber', 'arxiv', 'doi', 'journal',
                            'drive', 'dropbox', 'repository', 'other') DEFAULT NULL,
            doi VARCHAR(255) DEFAULT NULL,
            discovered_at DATETIME NOT NULL,
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE,
            UNIQUE KEY uq_paper_link (paper_id, url(500))
        ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
    """,
    "users": """
        CREATE TABLE IF NOT EXISTS users (
            id INT AUTO_INCREMENT PRIMARY KEY,
            google_id VARCHAR(255) NULL,
            email VARCHAR(255) NOT NULL,
            name VARCHAR(255),
            picture_url TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            -- "Sign out of all devices": sessions signed in until then are refused.
            sessions_revoked_at DATETIME DEFAULT NULL,
            UNIQUE KEY uq_google_id (google_id),
            INDEX idx_email (email)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "user_follows": """
        CREATE TABLE IF NOT EXISTS user_follows (
            user_id INT NOT NULL,
            researcher_id INT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, researcher_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Papers a user tracks ("Track" on a paper card or page). Only the paper's
    # current state is shown to the user; merge_paper_group moves rows to the
    # surviving paper (backend/enrichment/paper_merge.py _CHILD_TABLES).
    "user_tracked_papers": """
        CREATE TABLE IF NOT EXISTS user_tracked_papers (
            user_id INT NOT NULL,
            paper_id INT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, paper_id),
            INDEX idx_paper_id (paper_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "user_notification_prefs": """
        CREATE TABLE IF NOT EXISTS user_notification_prefs (
            user_id INT PRIMARY KEY,
            -- Opt-in: the weekly digest goes out only after the user chose it.
            digest_enabled BOOLEAN DEFAULT FALSE,
            -- TRUE from account creation until the user answers the sign-up question.
            digest_choice_pending BOOLEAN NOT NULL DEFAULT FALSE,
            -- When the user last chose (sign-up question, settings, unsubscribe link).
            digest_choice_at DATETIME DEFAULT NULL,
            last_digest_sent DATETIME,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "digest_deliveries": """
        CREATE TABLE IF NOT EXISTS digest_deliveries (
            user_id INT NOT NULL,
            event_id INT NOT NULL,
            sent_at DATETIME(6) NOT NULL,
            PRIMARY KEY (user_id, event_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (event_id) REFERENCES feed_events(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Signed-out session ids (backend/database/sessions.py).
    "revoked_sessions": """
        CREATE TABLE IF NOT EXISTS revoked_sessions (
            sid VARCHAR(64) NOT NULL PRIMARY KEY,
            user_id INT NOT NULL,
            revoked_at DATETIME NOT NULL,
            INDEX idx_revoked_at (revoked_at),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "email_login_codes": """
        CREATE TABLE IF NOT EXISTS email_login_codes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            email VARCHAR(255) NOT NULL,
            code_hash CHAR(64) NOT NULL,
            created_at DATETIME(6) NOT NULL,
            expires_at DATETIME(6) NOT NULL,
            attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
            consumed_at DATETIME(6) NULL DEFAULT NULL,
            INDEX idx_email_created (email, created_at),
            INDEX idx_created (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Addresses the weekly digest skips: Resend bounces and spam complaints
    # (backend/database/email_suppressions.py). Lower-cased addresses.
    "email_suppressions": """
        CREATE TABLE IF NOT EXISTS email_suppressions (
            email VARCHAR(255) NOT NULL PRIMARY KEY,
            reason VARCHAR(16) NOT NULL,
            detail VARCHAR(255) DEFAULT NULL,
            resend_email_id VARCHAR(64) DEFAULT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "enrichment_daily_budget": """
        CREATE TABLE IF NOT EXISTS enrichment_daily_budget (
            provider VARCHAR(32) NOT NULL,
            budget_day DATE NOT NULL,
            request_count INT UNSIGNED NOT NULL DEFAULT 0,
            PRIMARY KEY (provider, budget_day)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # One row per re-verified (paper, OpenAlex ID): the audit trail of
    # scripts/reverify_openalex_ids.py and its review list (verdict='review').
    "openalex_identifier_checks": """
        CREATE TABLE IF NOT EXISTS openalex_identifier_checks (
            id INT AUTO_INCREMENT PRIMARY KEY,
            paper_id INT NOT NULL,
            openalex_id VARCHAR(255) NOT NULL,
            doi VARCHAR(255) DEFAULT NULL,
            verdict ENUM('verified', 'cleared', 'review') NOT NULL,
            reason VARCHAR(64) NOT NULL,
            work_title TEXT DEFAULT NULL,
            matched_paper_id INT DEFAULT NULL,
            cleared_abstract BOOLEAN NOT NULL DEFAULT FALSE,
            backup JSON DEFAULT NULL,
            restored_at DATETIME DEFAULT NULL,
            checked_at DATETIME NOT NULL,
            UNIQUE KEY uq_paper_work (paper_id, openalex_id),
            INDEX idx_verdict (verdict),
            FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Compact OpenAlex works fetched by scripts/reverify_openalex_ids.py, so a
    # dry run, the --apply run and reruns after a deploy pay the budget once.
    # work IS NULL records that OpenAlex has no such work. Purge when done.
    "openalex_work_cache": """
        CREATE TABLE IF NOT EXISTS openalex_work_cache (
            openalex_id VARCHAR(64) NOT NULL PRIMARY KEY,
            work MEDIUMTEXT DEFAULT NULL,
            fetched_at DATETIME NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "newsletter_emails": """
        CREATE TABLE IF NOT EXISTS newsletter_emails (
            id INT AUTO_INCREMENT PRIMARY KEY,
            gmail_msg_id VARCHAR(255) NOT NULL,
            subject VARCHAR(500),
            papers_saved INT DEFAULT 0,
            processed_at DATETIME NOT NULL,
            UNIQUE KEY uq_gmail_msg_id (gmail_msg_id),
            INDEX idx_processed_at (processed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Researchers who asked to be removed. Only hashes are kept: enough to
    # refuse re-adding the person or their URLs, nothing to display.
    "researcher_optouts": """
        CREATE TABLE IF NOT EXISTS researcher_optouts (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            former_researcher_id INT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_optout_name (name_hash)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "researcher_optout_urls": """
        CREATE TABLE IF NOT EXISTS researcher_optout_urls (
            url_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
            url_key_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
            optout_id INT NOT NULL,
            INDEX idx_optout_url_key (url_key_hash),
            FOREIGN KEY (optout_id) REFERENCES researcher_optouts(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    # Hashed name variants ("A. Name", "Ada M. Name"); see optouts.name_variant_hashes.
    "researcher_optout_names": """
        CREATE TABLE IF NOT EXISTS researcher_optout_names (
            kind VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            name_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            optout_id INT NOT NULL,
            PRIMARY KEY (kind, name_hash, optout_id),
            FOREIGN KEY (optout_id) REFERENCES researcher_optouts(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "url_discoveries": """
        CREATE TABLE IF NOT EXISTS url_discoveries (
            id INT AUTO_INCREMENT PRIMARY KEY,
            researcher_id INT NOT NULL,
            url VARCHAR(2048) DEFAULT NULL,
            subpages JSON DEFAULT NULL,
            confidence FLOAT DEFAULT NULL,
            search_query VARCHAR(512) NOT NULL,
            status ENUM('pending', 'approved', 'rejected', 'no_result') NOT NULL DEFAULT 'pending',
            searched_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            reviewed_at DATETIME DEFAULT NULL,
            INDEX idx_status (status),
            INDEX idx_researcher (researcher_id),
            FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
}


def create_tables() -> None:
    """Create all tables and run migrations."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            for table_query in _TABLE_DEFINITIONS.values():
                cursor.execute(table_query)

    # Migrations under advisory lock
    with get_connection() as conn:
        with conn.cursor(buffered=True) as cursor:
            cursor.execute("SELECT GET_LOCK('econ_migrations', 300)")
            got_lock = cursor.fetchone()[0]
            if got_lock == 1:
                try:
                    _migrations = [
                        ("openalex_identifier_checks", "backup", "JSON DEFAULT NULL"),
                        ("openalex_identifier_checks", "restored_at", "DATETIME DEFAULT NULL"),
                        ("scrape_log", "prompt_tokens_total", "INT DEFAULT 0"),
                        ("scrape_log", "completion_tokens_total", "INT DEFAULT 0"),
                        ("papers", "is_seed", "BOOLEAN NOT NULL DEFAULT FALSE"),
                        ("papers", "doi", "VARCHAR(255) DEFAULT NULL"),
                        ("papers", "openalex_id", "VARCHAR(255) DEFAULT NULL"),
                        ("papers", "enrichment_attempted_at", "DATETIME DEFAULT NULL"),
                        ("feed_events", "event_venue", "TEXT DEFAULT NULL"),
                        ("feed_events", "event_source_url", "VARCHAR(2048) DEFAULT NULL"),
                        ("feed_events", "event_metadata_captured", "BOOLEAN NOT NULL DEFAULT FALSE"),
                        ("feed_events", "recorded_at", "DATETIME(6) NULL DEFAULT NULL"),
                        # new_paper dated from the page's first-seen version
                        # (backend.pipeline.page_history); the snapshot guard
                        # then needs one archived version, not two.
                        ("feed_events", "first_seen_baseline", "BOOLEAN NOT NULL DEFAULT FALSE"),
                        # Page history (backend.pipeline.page_history): newer
                        # snapshots keep the page's normalized text, zlib-compressed,
                        # instead of its raw HTML (raw_html_compressed is then b''),
                        # and when that version was first fetched.
                        ("html_snapshots", "text_compressed", "MEDIUMBLOB DEFAULT NULL"),
                        ("html_snapshots", "first_seen_at", "DATETIME DEFAULT NULL"),
                        # Extraction poison-pill state; survives worker restarts.
                        ("html_content", "extraction_failures", "INT NOT NULL DEFAULT 0"),
                        ("html_content", "extraction_failed_hash", "VARCHAR(64) DEFAULT NULL"),
                        ("html_content", "extraction_retry_at", "DATETIME DEFAULT NULL"),
                        # FALSE for extractions made before chunking (first
                        # CONTENT_MAX_CHARS only); see extract_one_url.
                        ("html_content", "extracted_untruncated", "BOOLEAN NOT NULL DEFAULT FALSE"),
                        # When content_hash last changed (html_content.timestamp moves on
                        # every fetch). Orders the extraction queue; NULL on older rows.
                        ("html_content", "content_changed_at", "DATETIME DEFAULT NULL"),
                        # Resumable fetch passes (scheduler.run_scrape_job): a run
                        # restarted after a deploy skips URLs it already checked.
                        ("researcher_urls", "scrape_checked_at", "DATETIME DEFAULT NULL"),
                        ("scrape_log", "is_fetch_run", "BOOLEAN NOT NULL DEFAULT FALSE"),
                        ("scrape_log", "resumed_count", "INT NOT NULL DEFAULT 0"),
                        # "Sign out of all devices" (backend/database/sessions.py).
                        ("users", "sessions_revoked_at", "DATETIME DEFAULT NULL"),
                    ]
                    for table, col, definition in _migrations:
                        try:
                            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
                            conn.commit()
                        except Exception as e:
                            if getattr(e, 'errno', None) != 1060:
                                logging.warning("Migration warning for %s.%s: %s", table, col, e)

                    # Email-code accounts have no Google identity. A UNIQUE index
                    # admits any number of NULLs, so Google users keep their key.
                    try:
                        cursor.execute(
                            "SELECT IS_NULLABLE FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' "
                            "AND COLUMN_NAME = 'google_id'"
                        )
                        row = cursor.fetchone()
                        if row is not None and row[0] != 'YES':
                            cursor.execute("ALTER TABLE users MODIFY COLUMN google_id VARCHAR(255) NULL")
                            conn.commit()
                    except Exception as e:
                        logging.warning("Migration: users.google_id nullable: %s", e)

                    _ensure_digest_opt_in_schema(cursor)
                    conn.commit()

                    # Historical rows have no known ingestion time. Preserve NULL,
                    # while future inserts record ingestion independently of source date.
                    cursor.execute("ALTER TABLE feed_events MODIFY COLUMN recorded_at DATETIME(6) NULL DEFAULT CURRENT_TIMESTAMP(6)")
                    conn.commit()

                    try:
                        cursor.execute("ALTER TABLE papers ADD INDEX idx_enrichment_queue (openalex_id, enrichment_attempted_at)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration warning for papers.idx_enrichment_queue: %s", e)

                    try:
                        cursor.execute("ALTER TABLE papers ADD INDEX idx_is_seed (is_seed)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration warning for papers.idx_is_seed: %s", e)

                    try:
                        cursor.execute("ALTER TABLE papers ADD FULLTEXT INDEX ft_title_abstract (title, abstract)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration warning for papers.ft_title_abstract: %s", e)

                    try:
                        cursor.execute("ALTER TABLE researchers ADD FULLTEXT INDEX ft_name (first_name, last_name)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration warning for researchers.ft_name: %s", e)

                    try:
                        cursor.execute("ALTER TABLE feed_events ADD INDEX idx_event_type_created (event_type, created_at DESC)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration warning for feed_events.idx_event_type_created: %s", e)

                    try:
                        cursor.execute("ALTER TABLE feed_events ADD INDEX idx_created_paper (created_at DESC, paper_id)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration warning for feed_events.idx_created_paper: %s", e)

                    _cascade_fks = [
                        ("researcher_urls", "researcher_id", "researchers", "id"),
                        ("html_content", "researcher_id", "researchers", "id"),
                        ("html_content", "url_id", "researcher_urls", "id"),
                        ("authorship", "researcher_id", "researchers", "id"),
                        ("authorship", "publication_id", "papers", "id"),
                        ("researcher_fields", "researcher_id", "researchers", "id"),
                        ("researcher_fields", "field_id", "research_fields", "id"),
                    ]
                    for table, col, ref_table, ref_col in _cascade_fks:
                        try:
                            _migrate_fk_cascade(cursor, table, col, ref_table, ref_col)
                            conn.commit()
                        except Exception as e:
                            logging.warning("Migration: CASCADE for %s.%s: %s", table, col, e)

                    # 'interrupted': a fetch pass stopped on SIGTERM, resumed by the next run.
                    try:
                        cursor.execute(
                            "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'scrape_log' "
                            "AND COLUMN_NAME = 'status'"
                        )
                        row = cursor.fetchone()
                        if row is not None and "'interrupted'" not in str(row[0]):
                            cursor.execute(
                                "ALTER TABLE scrape_log MODIFY COLUMN status "
                                "ENUM('running', 'completed', 'failed', 'interrupted') DEFAULT 'running'"
                            )
                            conn.commit()
                    except Exception as e:
                        logging.warning("Migration: scrape_log.status interrupted: %s", e)

                    try:
                        cursor.execute("ALTER TABLE scrape_log ADD INDEX idx_scrape_status (status)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration: scrape_log.idx_scrape_status: %s", e)

                    try:
                        cursor.execute("ALTER TABLE html_content MODIFY content MEDIUMTEXT")
                        conn.commit()
                    except Exception as e:
                        logging.warning("Migration: html_content.content type: %s", e)

                    cursor.execute("SELECT COUNT(*) FROM papers WHERE is_seed = FALSE")
                    total_unseeded = cursor.fetchone()[0]
                    if total_unseeded > 0:
                        cursor.execute("SELECT COUNT(*) FROM papers WHERE is_seed = TRUE")
                        already_seeded = cursor.fetchone()[0]
                        if already_seeded == 0:
                            logging.info("Backfilling seed publications...")
                            backfill_seed_publications()
                            logging.info("Seed backfill complete")

                    _ALL_TABLES = [
                        "researchers", "researcher_urls", "papers", "html_content",
                        "html_snapshots",
                        "authorship", "research_fields", "researcher_fields",
                        "jel_codes", "researcher_jel_codes",
                        "scrape_log", "researcher_snapshots", "paper_snapshots",
                        "paper_urls", "llm_usage", "feed_events", "review_batch_jobs",
                        "openalex_coauthors",
                        "paper_links",
                        "paper_topics",
                        "users",
                        "user_follows",
                        "user_notification_prefs",
                        "newsletter_emails",
                        "url_discoveries",
                    ]
                    for tbl in _ALL_TABLES:
                        try:
                            cursor.execute(
                                f"ALTER TABLE `{tbl}` CONVERT TO CHARACTER SET utf8mb4 "
                                f"COLLATE utf8mb4_unicode_ci"
                            )
                            conn.commit()
                        except Exception as e:
                            logging.warning("Migration: utf8mb4 for %s: %s", tbl, e)

                    # Extend llm_usage.call_type ENUM (jel_classification, diff_extraction).
                    # Without diff_extraction, every diff-path usage INSERT fails with
                    # MySQL 1265 and is silently dropped by log_llm_usage (seen in prod
                    # 2026-06-12: ~350 untracked calls overnight)
                    try:
                        cursor.execute(
                            "ALTER TABLE llm_usage MODIFY COLUMN call_type "
                            "ENUM('publication_extraction','description_extraction',"
                            "'researcher_disambiguation','jel_classification',"
                            "'diff_extraction') NOT NULL"
                        )
                        conn.commit()
                    except Exception as e:
                        logging.warning("Migration: llm_usage.call_type ENUM: %s", e)

                    # Rename papers.url → papers.source_url
                    try:
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'papers' "
                            "AND COLUMN_NAME = 'url'"
                        )
                        if cursor.fetchone()[0] > 0:
                            cursor.execute("ALTER TABLE papers RENAME COLUMN url TO source_url")
                            conn.commit()
                    except Exception as e:
                        logging.warning("Migration: papers.url rename: %s", e)

                    # Rename papers.timestamp → papers.discovered_at
                    try:
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'papers' "
                            "AND COLUMN_NAME = 'timestamp'"
                        )
                        if cursor.fetchone()[0] > 0:
                            cursor.execute("ALTER TABLE papers RENAME COLUMN `timestamp` TO discovered_at")
                            try:
                                cursor.execute("ALTER TABLE papers DROP INDEX idx_timestamp")
                            except Exception:
                                pass
                            cursor.execute("ALTER TABLE papers ADD INDEX idx_discovered_at (discovered_at)")
                            conn.commit()
                    except Exception as e:
                        logging.warning("Migration: papers.timestamp rename: %s", e)

                    try:
                        cursor.execute("""
                            ALTER TABLE html_content
                            ADD COLUMN raw_html MEDIUMTEXT DEFAULT NULL AFTER content
                        """)
                        logging.info("Added raw_html column to html_content")
                        conn.commit()
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: html_content.raw_html: %s", e)

                    # Add doi column to paper_links
                    try:
                        cursor.execute("""
                            ALTER TABLE paper_links
                            ADD COLUMN doi VARCHAR(255) DEFAULT NULL AFTER link_type
                        """)
                        conn.commit()
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: paper_links.doi: %s", e)

                    # Add openalex_author_id to researchers
                    try:
                        cursor.execute("""
                            ALTER TABLE researchers
                            ADD COLUMN openalex_author_id VARCHAR(255) DEFAULT NULL
                        """)
                        conn.commit()
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: researchers.openalex_author_id: %s", e)

                    # Lookups by OpenAlex author ID (one record per ID, issue #259)
                    try:
                        cursor.execute("ALTER TABLE researchers ADD INDEX idx_openalex_author "
                                       "(openalex_author_id), ALGORITHM=INPLACE, LOCK=NONE")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration: researchers.idx_openalex_author: %s", e)

                    # Versioned trigger installs first; any failure aborts startup.
                    _ensure_snapshot_guard(cursor)
                    _ensure_content_metadata(cursor)
                    conn.commit()
                    _ensure_feed_latest_event_index(cursor)
                    conn.commit()

                    # Add title column to paper_snapshots for rename tracking
                    try:
                        cursor.execute("""
                            ALTER TABLE paper_snapshots
                            ADD COLUMN title TEXT DEFAULT NULL AFTER paper_id
                        """)
                        conn.commit()
                        logging.info("Migration: added title column to paper_snapshots")
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: paper_snapshots.title: %s", e)

                    # Add title_change event type to feed_events
                    try:
                        cursor.execute("""
                            ALTER TABLE feed_events MODIFY COLUMN event_type
                            ENUM('new_paper', 'status_change', 'title_change') NOT NULL
                        """)
                        conn.commit()
                        logging.info("Migration: added title_change to feed_events.event_type")
                    except Exception as e:
                        logging.warning("Migration: feed_events.event_type ENUM: %s", e)

                    # Add old_title/new_title columns to feed_events
                    try:
                        cursor.execute("""
                            ALTER TABLE feed_events
                            ADD COLUMN old_title TEXT DEFAULT NULL,
                            ADD COLUMN new_title TEXT DEFAULT NULL
                        """)
                        conn.commit()
                        logging.info("Migration: added old_title/new_title to feed_events")
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: feed_events title columns: %s", e)

                    # Add extraction_errors column to scrape_log
                    try:
                        cursor.execute("""
                            ALTER TABLE scrape_log
                            ADD COLUMN extraction_errors INT DEFAULT 0 AFTER pubs_extracted
                        """)
                        conn.commit()
                        logging.info("Migration: added extraction_errors to scrape_log")
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: scrape_log.extraction_errors: %s", e)

                    # Add URL deactivation / failure-tracking columns to researcher_urls
                    _url_deactivation_columns = [
                        ("researcher_urls", "is_active", "BOOLEAN NOT NULL DEFAULT TRUE"),
                        ("researcher_urls", "consecutive_failures", "INT NOT NULL DEFAULT 0"),
                        ("researcher_urls", "deactivated_at", "DATETIME DEFAULT NULL"),
                        ("researcher_urls", "deactivation_reason", "VARCHAR(255) DEFAULT NULL"),
                        # Page that never names its owner: kept active, owner not
                        # credited, listed for review (issue #262)
                        ("researcher_urls", "ownership_flag", "VARCHAR(32) DEFAULT NULL"),
                        ("researcher_urls", "ownership_flagged_at", "DATETIME DEFAULT NULL"),
                    ]
                    for table, col, definition in _url_deactivation_columns:
                        try:
                            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
                            conn.commit()
                        except Exception as e:
                            if getattr(e, 'errno', None) != 1060:
                                logging.warning("Migration warning for %s.%s: %s", table, col, e)

                    try:
                        cursor.execute("ALTER TABLE researcher_urls ADD INDEX idx_is_active (is_active)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration: researcher_urls.idx_is_active: %s", e)

                    # Capitalize first letter of lowercase paper titles
                    try:
                        _cap_sql = """
                            UPDATE {table}
                            SET title = CONCAT(UPPER(LEFT(title, 1)), SUBSTRING(title, 2))
                            WHERE title REGEXP '^[a-z]'
                        """
                        total = 0
                        for table in ('papers', 'paper_snapshots'):
                            cursor.execute(_cap_sql.format(table=table))
                            total += cursor.rowcount
                        conn.commit()
                        if total:
                            logging.info("Migration: capitalized %d lowercase paper titles", total)
                    except Exception as e:
                        logging.warning("Migration: capitalize titles: %s", e)

                    # Raw snapshots are evidence, never authority to undo a reviewed correction.
                    # Clean up status regression events without rewriting canonical paper status.
                    _S = ",".join(f"'{s}'" for s in STATUS_ORDER)
                    try:
                        cursor.execute(f"""
                            DELETE FROM feed_events
                            WHERE event_type = 'status_change'
                            AND FIELD(new_status, {_S}) < FIELD(old_status, {_S})
                            AND FIELD(new_status, {_S}) > 0
                            AND FIELD(old_status, {_S}) > 0
                        """)
                        deleted = cursor.rowcount
                        conn.commit()
                        if deleted:
                            logging.info(
                                "Migration: cleaned %d status regression events", deleted,
                            )
                    except Exception as e:
                        logging.warning("Migration: status regression cleanup: %s", e)

                    # Remove forward-flapping duplicates: a status_change event
                    # is spurious unless it advances past the highest rank an
                    # earlier event already reached for the same paper.
                    # Not just one-time cleanup: created_at is backdated to the
                    # HTML fetch time, so this enforces monotone rank in *feed
                    # order* on every boot (emission order can differ when the
                    # extraction backlog reorders pages)
                    try:
                        cursor.execute(f"""
                            DELETE b FROM feed_events b
                            JOIN feed_events a
                              ON a.paper_id = b.paper_id
                             AND a.event_type = 'status_change'
                             AND (a.created_at < b.created_at
                                  OR (a.created_at = b.created_at AND a.id < b.id))
                             AND FIELD(a.new_status, {_S}) >= FIELD(b.new_status, {_S})
                             AND FIELD(b.new_status, {_S}) > 0
                            WHERE b.event_type = 'status_change'
                        """)
                        flap_deleted = cursor.rowcount
                        conn.commit()
                        if flap_deleted:
                            logging.info(
                                "Migration: removed %d non-advancing status_change events",
                                flap_deleted,
                            )
                    except Exception as e:
                        logging.warning("Migration: forward-flapping cleanup: %s", e)

                    # Add work_in_progress to papers.status ENUM
                    try:
                        cursor.execute("""
                            ALTER TABLE papers
                            MODIFY COLUMN status ENUM('published', 'accepted', 'revise_and_resubmit',
                                                       'reject_and_resubmit', 'working_paper', 'work_in_progress')
                            DEFAULT NULL
                        """)
                        conn.commit()
                        logging.info("Migration: added work_in_progress to papers.status ENUM")
                    except Exception as e:
                        logging.warning("Migration: papers.status ENUM: %s", e)

                    # Add work_in_progress to paper_snapshots.status ENUM
                    try:
                        cursor.execute("""
                            ALTER TABLE paper_snapshots
                            MODIFY COLUMN status ENUM('published', 'accepted', 'revise_and_resubmit',
                                                       'reject_and_resubmit', 'working_paper', 'work_in_progress')
                            DEFAULT NULL
                        """)
                        conn.commit()
                        logging.info("Migration: added work_in_progress to paper_snapshots.status ENUM")
                    except Exception as e:
                        logging.warning("Migration: paper_snapshots.status ENUM: %s", e)

                    # Add work_in_progress to feed_events.old_status / new_status ENUMs
                    try:
                        cursor.execute("""
                            ALTER TABLE feed_events
                            MODIFY COLUMN old_status ENUM('published','accepted','revise_and_resubmit',
                                                          'reject_and_resubmit','working_paper','work_in_progress')
                            DEFAULT NULL,
                            MODIFY COLUMN new_status ENUM('published','accepted','revise_and_resubmit',
                                                          'reject_and_resubmit','working_paper','work_in_progress')
                            DEFAULT NULL
                        """)
                        conn.commit()
                        logging.info("Migration: added work_in_progress to feed_events status ENUMs")
                    except Exception as e:
                        logging.warning("Migration: feed_events status ENUMs: %s", e)

                    # Add has_top5_pub denormalized flag to researchers
                    try:
                        cursor.execute("""
                            ALTER TABLE researchers
                            ADD COLUMN has_top5_pub BOOLEAN NOT NULL DEFAULT FALSE
                        """)
                        conn.commit()
                        logging.info("Migration: added researchers.has_top5_pub column")
                    except Exception as e:
                        if "Duplicate column name" not in str(e):
                            logging.warning("Migration: researchers.has_top5_pub: %s", e)

                    try:
                        cursor.execute("ALTER TABLE researchers ADD INDEX idx_has_top5_pub (has_top5_pub)")
                        conn.commit()
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1061:
                            logging.warning("Migration: researchers.idx_has_top5_pub: %s", e)

                    # Hidden researchers: placeholder or non-person records kept
                    # for their authorship but shown nowhere (#340). No index:
                    # nearly every row is FALSE, so one would not be used.
                    try:
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                            "AND TABLE_NAME = 'researchers' AND COLUMN_NAME = 'hidden'")
                        if cursor.fetchone()[0] == 0:
                            cursor.execute("SELECT @@SESSION.lock_wait_timeout")
                            previous_wait = cursor.fetchone()[0]
                            # Give up rather than queue every researchers query
                            # behind a long transaction holding the table.
                            cursor.execute("SET SESSION lock_wait_timeout = 30")
                            try:
                                # No ALGORITHM=INSTANT: researchers has a FULLTEXT
                                # index (ft_name), which InnoDB refuses for an
                                # instant ADD COLUMN (error 1846; it took the API
                                # down on 12 Dec 2026). MySQL picks an in-place
                                # rebuild: seconds for this table.
                                cursor.execute("ALTER TABLE researchers ADD COLUMN hidden BOOLEAN "
                                               "NOT NULL DEFAULT FALSE")
                            finally:
                                cursor.execute("SET SESSION lock_wait_timeout = %s", (previous_wait,))
                            conn.commit()
                            logging.info("Migration: added researchers.hidden column")
                    except Exception as e:
                        if getattr(e, 'errno', None) != 1060:
                            # Every hidden = FALSE query fails without the
                            # column: fail startup (and retry) instead of
                            # serving errors. A lock-wait timeout is 1205.
                            logging.error("Migration: researchers.hidden: %s", e)
                            raise

                    # Canonical institution per researcher (backend/institutions.py);
                    # filled on write and by scripts/harmonize_institutions.py.
                    try:
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                            "AND TABLE_NAME = 'researchers' AND COLUMN_NAME = 'institution_id'")
                        if cursor.fetchone()[0] == 0:
                            cursor.execute("SELECT @@SESSION.lock_wait_timeout")
                            previous_wait = cursor.fetchone()[0]
                            cursor.execute("SET SESSION lock_wait_timeout = 30")
                            try:
                                # No ALGORITHM=INSTANT: researchers has a FULLTEXT
                                # index (ft_name), see the hidden column above.
                                cursor.execute("ALTER TABLE researchers ADD COLUMN institution_id INT "
                                               "DEFAULT NULL, ADD INDEX idx_institution (institution_id)")
                            finally:
                                cursor.execute("SET SESSION lock_wait_timeout = %s", (previous_wait,))
                            conn.commit()
                            logging.info("Migration: added researchers.institution_id column")
                    except Exception as e:
                        if getattr(e, 'errno', None) not in (1060, 1061):
                            # Researcher queries join on the column: fail startup
                            # (and retry) instead of serving errors.
                            logging.error("Migration: researchers.institution_id: %s", e)
                            raise

                    # Backfill has_top5_pub from existing data
                    try:
                        from backend.database.top_presets import top5_publication_clause
                        venue_clause, params = top5_publication_clause("p.venue", "p.status")
                        cursor.execute(
                            f"""UPDATE researchers r
                                JOIN (
                                    SELECT DISTINCT a.researcher_id
                                    FROM authorship a
                                    JOIN papers p ON p.id = a.publication_id
                                    WHERE {venue_clause}
                                ) t5 ON t5.researcher_id = r.id
                                SET r.has_top5_pub = TRUE
                                WHERE r.has_top5_pub = FALSE""",
                            params,
                        )
                        backfilled = cursor.rowcount
                        conn.commit()
                        if backfilled:
                            logging.info("Migration: backfilled has_top5_pub for %d researchers", backfilled)
                    except Exception as e:
                        logging.warning("Migration: has_top5_pub backfill: %s", e)

                    # Create feed_event_reviews table for LLM quality review
                    try:
                        cursor.execute("""
                            CREATE TABLE IF NOT EXISTS feed_event_reviews (
                                id INT AUTO_INCREMENT PRIMARY KEY,
                                feed_event_id INT NOT NULL UNIQUE,
                                model VARCHAR(100) NOT NULL,
                                issues JSON DEFAULT NULL,
                                corrections_applied JSON DEFAULT NULL,
                                reviewed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                                INDEX idx_reviewed (reviewed_at),
                                FOREIGN KEY (feed_event_id) REFERENCES feed_events(id) ON DELETE CASCADE
                            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                        """)
                        conn.commit()
                        logging.info("Migration: created feed_event_reviews table (if not exists)")
                    except Exception as e:
                        logging.warning("Migration: feed_event_reviews table: %s", e)

                    # Migrate feed_event_reviews: drop overall_quality, change unique key
                    try:
                        cursor.execute("SHOW COLUMNS FROM feed_event_reviews LIKE 'overall_quality'")
                        if cursor.fetchone():
                            cursor.execute("ALTER TABLE feed_event_reviews DROP COLUMN overall_quality")
                            conn.commit()
                            logging.info("Migration: dropped overall_quality from feed_event_reviews")
                    except Exception as e:
                        logging.warning("Migration: feed_event_reviews drop overall_quality: %s", e)

                    try:
                        cursor.execute("SHOW INDEX FROM feed_event_reviews WHERE Key_name = 'uq_event_model'")
                        if cursor.fetchone():
                            cursor.execute("ALTER TABLE feed_event_reviews DROP INDEX uq_event_model, ADD UNIQUE KEY (feed_event_id)")
                            conn.commit()
                            logging.info("Migration: changed feed_event_reviews unique key to feed_event_id only")
                    except Exception as e:
                        logging.warning("Migration: feed_event_reviews unique key change: %s", e)

                    # Create review_batch_jobs table
                    try:
                        cursor.execute("""
                            CREATE TABLE IF NOT EXISTS review_batch_jobs (
                                id INT AUTO_INCREMENT PRIMARY KEY,
                                openai_batch_id VARCHAR(255) NOT NULL UNIQUE,
                                input_file_id VARCHAR(255) NOT NULL,
                                output_file_id VARCHAR(255) DEFAULT NULL,
                                status ENUM('submitted','validating','in_progress','finalizing','completed','failed','expired','cancelled') DEFAULT 'submitted',
                                event_count INT DEFAULT 0,
                                model VARCHAR(100) NOT NULL,
                                created_at DATETIME NOT NULL,
                                completed_at DATETIME DEFAULT NULL,
                                prompt_tokens INT DEFAULT 0,
                                completion_tokens INT DEFAULT 0,
                                cost_usd DECIMAL(10,6) DEFAULT NULL,
                                error_message TEXT DEFAULT NULL,
                                INDEX idx_status (status)
                            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                        """)
                        conn.commit()
                        logging.info("Migration: created review_batch_jobs table (if not exists)")
                    except Exception as e:
                        logging.warning("Migration: review_batch_jobs table: %s", e)

                    # Drop deprecated batch_jobs table (was Gemini batch extraction, replaced by extraction worker)
                    try:
                        cursor.execute("DROP TABLE IF EXISTS batch_jobs")
                        conn.commit()
                        logging.info("Migration: dropped deprecated batch_jobs table")
                    except Exception as e:
                        logging.warning("Migration: drop batch_jobs: %s", e)

                    # Create url_discoveries table for URL discovery pipeline
                    try:
                        cursor.execute("""
                            CREATE TABLE IF NOT EXISTS url_discoveries (
                                id INT AUTO_INCREMENT PRIMARY KEY,
                                researcher_id INT NOT NULL,
                                url VARCHAR(2048) DEFAULT NULL,
                                subpages JSON DEFAULT NULL,
                                confidence FLOAT DEFAULT NULL,
                                search_query VARCHAR(512) NOT NULL,
                                status ENUM('pending', 'approved', 'rejected', 'no_result') NOT NULL DEFAULT 'pending',
                                searched_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                                reviewed_at DATETIME DEFAULT NULL,
                                INDEX idx_status (status),
                                INDEX idx_researcher (researcher_id),
                                FOREIGN KEY (researcher_id) REFERENCES researchers(id) ON DELETE CASCADE
                            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                        """)
                        conn.commit()
                        logging.info("Migration: created url_discoveries table (if not exists)")
                    except Exception as e:
                        logging.warning("Migration: url_discoveries table: %s", e)

                    # Drop deprecated batch_jobs table and batch columns from llm_usage
                    try:
                        cursor.execute("DROP TABLE IF EXISTS batch_jobs")
                        conn.commit()
                        logging.info("Migration: dropped batch_jobs table")
                    except Exception as e:
                        logging.warning("Migration: drop batch_jobs: %s", e)

                    for col in ("is_batch", "batch_job_id"):
                        try:
                            cursor.execute(
                                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'llm_usage' "
                                f"AND COLUMN_NAME = '{col}'"
                            )
                            if cursor.fetchone()[0] > 0:
                                cursor.execute(f"ALTER TABLE llm_usage DROP COLUMN {col}")
                                conn.commit()
                                logging.info("Migration: dropped llm_usage.%s", col)
                        except Exception as e:
                            logging.warning("Migration: drop llm_usage.%s: %s", col, e)

                finally:
                    cursor.execute("SELECT RELEASE_LOCK('econ_migrations')")
                    cursor.fetchone()
            else:
                raise RuntimeError("Timed out waiting for required database migrations")

    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                REQUIRED_SCHEMA_QUERY,
                (SNAPSHOT_GUARD_TRIGGER,),
            )
            if cursor.fetchone()[0] != 1:
                raise RuntimeError("Required publication schema is incomplete")
    logging.info("All tables created successfully")
    seed_research_fields()
    seed_jel_codes()


def seed_research_fields() -> None:
    """Insert the initial research field taxonomy if not already present."""
    fields = [
        ("Macroeconomics", "macroeconomics"),
        ("Labour Economics", "labour-economics"),
        ("Cultural Economics", "cultural-economics"),
        ("Migration", "migration"),
        ("Political Economy", "political-economy"),
        ("Development Economics", "development-economics"),
        ("International Trade", "international-trade"),
        ("Finance", "finance"),
        ("Health Economics", "health-economics"),
        ("Public Economics", "public-economics"),
        ("Industrial Organisation", "industrial-organisation"),
        ("Econometrics/Methods", "econometrics-methods"),
    ]
    for name, slug in fields:
        execute_query(
            "INSERT IGNORE INTO research_fields (name, slug) VALUES (%s, %s)",
            (name, slug),
        )


def seed_jel_codes() -> None:
    """Insert the standard AEA JEL classification top-level codes."""
    codes = [
        ("A", "General Economics and Teaching"),
        ("B", "History of Economic Thought, Methodology, and Heterodox Approaches"),
        ("C", "Mathematical and Quantitative Methods"),
        ("D", "Microeconomics"),
        ("E", "Macroeconomics and Monetary Economics"),
        ("F", "International Economics"),
        ("G", "Financial Economics"),
        ("H", "Public Economics"),
        ("I", "Health, Education, and Welfare"),
        ("J", "Labor and Demographic Economics"),
        ("K", "Law and Economics"),
        ("L", "Industrial Organization"),
        ("M", "Business Administration and Business Economics; Marketing; Accounting; Personnel Economics"),
        ("N", "Economic History"),
        ("O", "Economic Development, Innovation, Technological Change, and Growth"),
        ("P", "Economic Systems"),
        ("Q", "Agricultural and Natural Resource Economics; Environmental and Ecological Economics"),
        ("R", "Urban, Rural, Regional, Real Estate, and Transportation Economics"),
        ("Y", "Miscellaneous Categories"),
        ("Z", "Other Special Topics"),
    ]
    for code, name in codes:
        execute_query(
            "INSERT IGNORE INTO jel_codes (code, name) VALUES (%s, %s)",
            (code, name),
        )


def backfill_seed_publications() -> int:
    """Mark all existing publications as seed."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE papers SET is_seed = TRUE WHERE is_seed = FALSE")
            conn.commit()
            return cursor.rowcount
