from backend.database import fetch_all
from backend.database.optouts import url_not_opted_out_sql
from backend.database.researchers import (
    FAILURE_REASON, FAILURE_RECHECK_INTERVAL_SQL, FAILURE_RECHECKS_PER_PASS,
    RECHECK_REASONS_SQL, TOO_LARGE_RECHECK_DAYS,
)


class Researcher:
    @staticmethod
    def get_all_researcher_urls(checked_before=None) -> list[dict]:
        """Retrieve researcher URLs the scrape job should fetch.

        Active URLs, plus URLs deactivated as ``response_too_large`` or
        ``login_required`` at least TOO_LARGE_RECHECK_DAYS ago. Both are a
        property of the site's current build, not of the researcher: a site
        moved off a heavy host (e.g. Google Sites) shrinks, a private one can
        be published again, and without a recheck it would stay off forever.
        URLs deactivated after repeated failures (``consecutive_failures``:
        timeouts, blocks, outages) are rechecked FAILURE_RECHECK_DAYS later,
        the wait doubling with each failed recheck, at most
        FAILURE_RECHECKS_PER_PASS a call, most recently deactivated first.
        A successful fetch reactivates a URL; a failing one resets the clock.

        checked_before: only URLs a fetch pass has not processed since this
        time (researcher_urls.scrape_checked_at), so a resumed pass skips
        the URLs it already did before it was interrupted.

        URLs of researchers who opted out are never returned, whichever way
        they became eligible.
        """
        select = "SELECT ru.id, ru.researcher_id, ru.url, ru.page_type FROM researcher_urls ru "
        not_checked, checked_params = "", ()
        if checked_before is not None:
            not_checked = " AND (ru.scrape_checked_at IS NULL OR ru.scrape_checked_at < %s)"
            checked_params = (checked_before,)
        query = (
            select
            + "WHERE (ru.is_active = TRUE "
            f"OR (ru.deactivation_reason IN ({RECHECK_REASONS_SQL}) "
            "AND ru.deactivated_at < NOW() - INTERVAL %s DAY)) "
            "AND " + url_not_opted_out_sql("ru.url") + not_checked
        )
        rows = fetch_all(query + " ORDER BY ru.id", (TOO_LARGE_RECHECK_DAYS,) + checked_params)
        rechecks = fetch_all(
            select
            + "WHERE ru.is_active = FALSE AND ru.deactivation_reason = %s "
            f"AND ru.deactivated_at < NOW() - INTERVAL {FAILURE_RECHECK_INTERVAL_SQL} DAY "
            "AND " + url_not_opted_out_sql("ru.url") + not_checked
            + " ORDER BY ru.deactivated_at DESC, ru.id LIMIT %s",
            (FAILURE_REASON,) + checked_params + (FAILURE_RECHECKS_PER_PASS,),
        )
        return sorted(rows + rechecks, key=lambda r: r["id"])
