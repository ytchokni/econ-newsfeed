"""Weekly digest email — query events, render HTML, send via Resend."""
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

import resend

from backend import mail
from backend.database import Database
from backend.database.users import record_digest_delivery
from backend.database.journal_names import display_venue

logger = logging.getLogger(__name__)

RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
DIGEST_FROM_EMAIL = os.environ.get("DIGEST_FROM_EMAIL", "digest@econ-newsfeed.com")
# Every link in an email points here (https://www.econnewsfeed.org in
# production), never at the API host: mismatched link domains look like spam.
FRONTEND_URL = mail.site_url()
NEXTAUTH_SECRET = os.environ.get("NEXTAUTH_SECRET", "")

# A digest covers at most this far back: from the last send (or, for a first
# digest, from now), never before signup. Without it an account's first digest
# held every event since signup. The 7 days before the last send stay in the
# query so events ingested late are still caught; the delivery ledger keeps
# them from repeating.
DIGEST_LOOKBACK = timedelta(days=7)
# Most events in one email (the newest); the rest are counted in a footer line.
DIGEST_MAX_EVENTS = 50


def digest_window_start(created_at: datetime, last_digest_sent: datetime | None,
                        now: datetime) -> datetime:
    """Earliest ingestion time a user's next digest looks at."""
    return max(created_at, (last_digest_sent or now) - DIGEST_LOOKBACK)


def _cap_events(rows: list[dict]) -> tuple[list[dict], int]:
    """Keep the rows of the newest DIGEST_MAX_EVENTS distinct events, in order.

    The query returns one row per followed author of an event, so a
    co-authored event keeps (or loses) all its rows together, and the count of
    the rest is in events, not rows.
    """
    if len({row["event_id"] for row in rows}) <= DIGEST_MAX_EVENTS:
        return rows, 0
    created = {}
    for row in rows:
        created.setdefault(row["event_id"], row["created_at"])
    newest = sorted(created, key=lambda eid: created[eid], reverse=True)[:DIGEST_MAX_EVENTS]
    keep = set(newest)
    return [row for row in rows if row["event_id"] in keep], len(created) - DIGEST_MAX_EVENTS


def _following_url() -> str:
    """The feed's Following tab: only researchers the user follows."""
    return f"{FRONTEND_URL}/?feed=following"


def _tracked_url() -> str:
    """The account's list of tracked papers."""
    return f"{FRONTEND_URL}/tracked"


def _more_text(more: int) -> str:
    return f"…and {more} more update{'s' if more != 1 else ''} on Econ Newsfeed."


def unsubscribe_link(token: str) -> str:
    """URL used by the email footer and the List-Unsubscribe header.

    GET lands on a confirmation page (link scanners prefetch GET URLs, so GET
    never changes anything); POST is the RFC 8058 one-click unsubscribe.
    """
    return f"{FRONTEND_URL}/api/users/unsubscribe?token={quote(token, safe='')}"


def unsubscribe_mailto(address: str, unsubscribe_url: str) -> str:
    """mailto: fallback for clients without RFC 8058 one-click.

    It reaches a person (the Reply-To mailbox), so the body carries the
    unsubscribe link they can open for the sender.
    """
    query = (f"subject={quote('Unsubscribe from weekly digest')}"
             f"&body={quote('Please unsubscribe me: ' + unsubscribe_url, safe='')}")
    return f"mailto:{address}?{query}"


def unsubscribe_headers(unsubscribe_url: str, mailto: str | None = None) -> dict[str, str]:
    """RFC 2369 / RFC 8058 headers so mail clients show their own unsubscribe button.

    The HTTPS URL comes first and takes the one-click POST (Gmail and Yahoo
    use it); the mailto (only when a monitored Reply-To mailbox is
    configured) is the RFC 2369 fallback for other clients.
    """
    targets = [f"<{unsubscribe_url}>"]
    if mailto:
        targets.append(f"<{unsubscribe_mailto(mailto, unsubscribe_url)}>")
    return {
        "List-Unsubscribe": ", ".join(targets),
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def _group_events(events: list[dict]) -> list[tuple[str, list[list[dict]]]]:
    """Group events by researcher, then by paper (events keep their newest-first
    order), sorted by researcher name. Each paper becomes one digest item."""
    by_researcher: dict[str, dict[int, list[dict]]] = defaultdict(dict)
    for ev in events:
        key = f"{ev['first_name']} {ev['last_name']}"
        by_researcher[key].setdefault(ev['paper_id'], []).append(ev)
    return sorted(((name, list(papers.values())) for name, papers in by_researcher.items()),
                  key=lambda item: item[0])


def _paper_url(ev: dict) -> str:
    return f"{FRONTEND_URL}/papers/{int(ev['paper_id'])}"


# Same wording as the feed's status pills (app/src/lib/publication-utils.ts).
_STATUS_LABELS = {
    "work_in_progress": "Work in Progress",
    "working_paper": "Working Paper",
    "revise_and_resubmit": "Revise & Resubmit",
    "reject_and_resubmit": "Reject & Resubmit",
    "accepted": "Accepted",
    "published": "Published",
}
# Statuses that belong to a journal, so "at <venue>" reads correctly.
_VENUE_STATUSES = {"revise_and_resubmit", "reject_and_resubmit", "accepted", "published"}


def _status_text(status: str | None) -> str:
    if not status:
        return "Unknown"
    return _STATUS_LABELS.get(status, status.replace("_", " ").title())


def _with_venue(text: str, status: str | None, venue: str | None) -> str:
    venue = (display_venue(venue) or "").strip()
    if venue and status in _VENUE_STATUSES:
        return f"{text} at {venue}"
    return text


def _event_label(paper_events: list[dict]) -> str:
    """Describe what happened to one paper, from its events (newest first).

    The label comes from the events, never from the paper's current status,
    which may have moved on since. A paper that appeared and changed status
    within one digest is shown once, as new, at its latest event's status.
    """
    latest = paper_events[0]
    is_new = any(ev.get("event_type") == "new_paper" for ev in paper_events)
    # new_status is the event's status; old rows without it fall back to the paper's.
    status = latest.get("new_status") or latest.get("status")
    venue = latest.get("venue")
    if is_new:
        if status in (None, "working_paper", "work_in_progress"):
            return f"New {_status_text(status or 'working_paper').lower()}"
        return _with_venue(f"New paper · {_status_text(status)}", status, venue)
    old_status = latest.get("old_status")
    change = f"{_status_text(old_status)} → {_status_text(status)}" if old_status \
        else f"Now {_status_text(status)}"
    return _with_venue(change, status, venue)


_LINK_LABELS = {"pdf": "PDF", "ssrn": "SSRN", "nber": "NBER", "arxiv": "arXiv", "doi": "DOI",
                "journal": "journal", "drive": "Google Drive", "dropbox": "Dropbox",
                "repository": "repository"}


def _current_state(status: str | None, venue: str | None) -> str:
    """A tracked paper as it is now, e.g. "Revise & Resubmit at <journal>".

    The one place the digest words a tracked paper's state; it reads the
    paper's current status, never the change or its date.
    """
    return _with_venue(_status_text(status or "working_paper"), status, venue)


def _tracked_items(events: list[dict], links: list[dict]) -> list[dict]:
    """One digest item per tracked paper that changed, in tracking order.

    The label says what the paper is now (its current status and venue) and
    which kind of update there is (new title, new link); it never says when.
    """
    items: dict[int, dict] = {}

    def item_for(row: dict) -> dict:
        return items.setdefault(int(row["paper_id"]), {
            "paper_id": int(row["paper_id"]), "title": row["title"],
            "status": row.get("status"), "venue": row.get("venue"),
            "status_update": False, "title_update": False, "link_types": [],
            "event_ids": [],
        })

    for ev in events:
        item = item_for(ev)
        item["event_ids"].append(ev["event_id"])
        if ev.get("event_type") == "title_change":
            item["title_update"] = True
        else:
            item["status_update"] = True
    for link in links:
        item = item_for(link)
        label = _LINK_LABELS.get(link.get("link_type") or "", "")
        if label not in item["link_types"]:
            item["link_types"].append(label)
    for item in items.values():
        parts = []
        if item["status_update"]:
            parts.append(f"Now {_current_state(item['status'], item['venue'])}")
        if item["title_update"]:
            parts.append("New title")
        if item["link_types"] == [""]:
            parts.append("New link")
        elif len(item["link_types"]) == 1:
            parts.append(f"New {item['link_types'][0]} link")
        elif item["link_types"]:
            parts.append("New links")
        if not item["status_update"]:
            # Say where the paper stands even when only its title or links changed.
            parts.insert(0, _current_state(item["status"], item["venue"]))
        item["label"] = " · ".join(parts)
    return list(items.values())


def _intro(has_tracked: bool, has_followed: bool) -> str:
    if has_tracked and has_followed:
        return "Here's what's new on the papers you track and from the researchers you follow:"
    if has_tracked:
        return "Here's what's new on the papers you track:"
    return "Here's what's new from the researchers you follow:"


_GREETING_TITLES = {"dr", "prof", "mr", "mrs", "ms"}
_GREETING_PARTICLES = {"de", "van", "von", "di", "da", "le", "la"}


def _greeting(user_name: str | None) -> str:
    """"Hi <given name>", or a bare "Hi" when the first word may not be one.

    users.name can hold an email address (some Google accounts report it as
    their name), a "Surname, Given" form, a title, an initial or a surname
    particle; none of those is printed as a greeting.
    """
    name = (user_name or "").strip()
    if not name or "@" in name or "," in name:
        return "Hi"
    first = name.split()[0]
    if (first.endswith(".")
            or first.lower() in _GREETING_TITLES
            or (first.islower() and first in _GREETING_PARTICLES)
            or not any(ch.isalpha() for ch in first)):
        return "Hi"
    return f"Hi {first}"


def _render_digest_html(events: list[dict], user_name: str | None,
                        unsubscribe_url: str, since: datetime, until: datetime,
                        more: int = 0, tracked: list[dict] | None = None) -> str:
    """Render digest events as an HTML email body: tracked papers first, then
    updates grouped by followed researcher."""
    since_str = since.strftime("%B %d")
    until_str = until.strftime("%B %d, %Y")
    greeting = escape(_greeting(user_name))
    tracked = tracked or []
    intro = escape(_intro(bool(tracked), bool(events) or not tracked))

    sections = []
    if tracked:
        items = []
        for item in tracked:
            paper_url = escape(_paper_url(item), quote=True)
            items.append(
                f'<li style="margin-bottom:8px;">'
                f'<a href="{paper_url}" style="color:#2563eb;text-decoration:none;">{escape(item["title"])}</a>'
                f' <span style="color:#6b7280;font-size:13px;">({escape(item["label"])})</span>'
                f'</li>'
            )
        sections.append(
            '<h3 style="margin:16px 0 8px;color:#1a2332;font-size:16px;">Papers you track</h3>'
            f'<ul style="padding-left:20px;margin:0;">{"".join(items)}</ul>'
        )
    for researcher_name, researcher_events in _group_events(events):
        items = []
        for paper_events in researcher_events:
            ev = paper_events[0]
            event_label = escape(_event_label(paper_events))
            paper_url = escape(_paper_url(ev), quote=True)
            items.append(
                f'<li style="margin-bottom:8px;">'
                f'<a href="{paper_url}" style="color:#2563eb;text-decoration:none;">{escape(ev["title"])}</a>'
                f' <span style="color:#6b7280;font-size:13px;">({event_label})</span>'
                f'</li>'
            )
        sections.append(
            f'<h3 style="margin:16px 0 8px;color:#1a2332;font-size:16px;">{escape(researcher_name)}</h3>'
            f'<ul style="padding-left:20px;margin:0;">{"".join(items)}</ul>'
        )

    body_html = "".join(sections) if sections else "<p>No new activity this week.</p>"
    if more:
        body_html += (
            f'<p style="margin-top:16px;"><a href="{escape(_following_url(), quote=True)}" '
            f'style="color:#2563eb;">{escape(_more_text(more))}</a></p>'
        )
    unsub_href = escape(unsubscribe_url, quote=True)
    settings_href = escape(f"{FRONTEND_URL}/settings", quote=True)
    home_href = escape(FRONTEND_URL, quote=True)
    contact_href = escape(f"{FRONTEND_URL}/contact", quote=True)
    privacy_href = escape(f"{FRONTEND_URL}/privacy", quote=True)
    tracked_href = escape(_tracked_url(), quote=True)

    # Footer button: a table cell carries the border and background so the
    # button renders in Outlook (which ignores padding on <a>), while the
    # padded inline-block link makes the whole button clickable elsewhere.
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Econ Newsfeed weekly digest</title>
</head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1a2332;">
  <h1 style="font-size:20px;color:#1a2332;">Econ Newsfeed — Weekly Digest</h1>
  <p style="color:#6b7280;font-size:14px;">{since_str} – {until_str}</p>
  <p>{greeting},</p>
  <p>{intro}</p>
  {body_html}
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:32px 0 20px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;">
    <tr>
      <td style="font-size:13px;line-height:20px;color:#6b7280;padding:0 0 12px;">
        You're receiving this weekly digest because you follow researchers or track papers on
        <a href="{home_href}" style="color:#2563eb;">Econ Newsfeed</a>.
      </td>
    </tr>
    <tr>
      <td style="padding:0 0 12px;">
        <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;">
          <tr>
            <td align="center" bgcolor="#ffffff" style="border:1px solid #9ca3af;border-radius:6px;">
              <a href="{unsub_href}" target="_blank" style="display:inline-block;padding:9px 18px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;font-size:14px;font-weight:600;line-height:18px;color:#1a2332;text-decoration:none;border-radius:6px;">Unsubscribe from weekly digest</a>
            </td>
          </tr>
        </table>
      </td>
    </tr>
    <tr>
      <td style="font-size:13px;line-height:20px;color:#6b7280;">
        <a href="{settings_href}" style="color:#2563eb;">Manage email preferences</a> ·
        <a href="{home_href}" style="color:#2563eb;">Manage your follows</a> ·
        <a href="{tracked_href}" style="color:#2563eb;">Tracked papers</a>
      </td>
    </tr>
    <tr>
      <td style="font-size:12px;line-height:18px;color:#9ca3af;padding:12px 0 0;">
        <a href="{contact_href}" style="color:#6b7280;">Contact &amp; Impressum</a> ·
        <a href="{privacy_href}" style="color:#6b7280;">Privacy</a>
      </td>
    </tr>
  </table>
</body>
</html>"""


def _render_digest_text(events: list[dict], user_name: str | None,
                        unsubscribe_url: str, since: datetime, until: datetime,
                        more: int = 0, tracked: list[dict] | None = None) -> str:
    """Plain-text alternative of the digest, with the same unsubscribe links."""
    tracked = tracked or []
    lines = [
        "Econ Newsfeed — Weekly Digest",
        f"{since.strftime('%B %d')} – {until.strftime('%B %d, %Y')}",
        "",
        f"{_greeting(user_name)},",
        "",
        _intro(bool(tracked), bool(events) or not tracked),
    ]
    if tracked:
        lines += ["", "Papers you track"]
        for item in tracked:
            lines.append(f"- {item['title']} ({item['label']})")
            lines.append(f"  {_paper_url(item)}")
    groups = _group_events(events)
    if not groups and not tracked:
        lines += ["", "No new activity this week."]
    for researcher_name, researcher_events in groups:
        lines += ["", researcher_name]
        for paper_events in researcher_events:
            ev = paper_events[0]
            lines.append(f"- {ev['title']} ({_event_label(paper_events)})")
            lines.append(f"  {_paper_url(ev)}")
    if more:
        lines += ["", f"{_more_text(more)} {_following_url()}"]
    lines += [
        "",
        "--",
        "You're receiving this weekly digest because you follow researchers or track papers on Econ Newsfeed.",
        f"Unsubscribe from the weekly digest: {unsubscribe_url}",
        f"Manage email preferences: {FRONTEND_URL}/settings",
        f"Tracked papers: {_tracked_url()}",
        f"Contact & Impressum: {FRONTEND_URL}/contact",
        f"Privacy: {FRONTEND_URL}/privacy",
    ]
    return "\n".join(lines) + "\n"


def _send_email(to: str, subject: str, html: str, text: str | None = None,
                headers: dict[str, str] | None = None, *,
                from_email: str | None = None) -> bool:
    """Send an email via Resend. Returns True on success.

    Every message has a plain-text part, comes from "Econ Newsfeed <address>"
    and, when a monitored mailbox is configured, carries a Reply-To.
    """
    if not RESEND_API_KEY:
        logger.warning("RESEND_API_KEY not set, skipping email to %s", to)
        return False
    if not text:
        raise ValueError("every email needs a plain-text part")
    resend.api_key = RESEND_API_KEY
    params: dict = {
        "from": mail.with_sender_name(from_email or DIGEST_FROM_EMAIL),
        "to": [to],
        "subject": subject,
        "html": html,
        "text": text,
    }
    reply_to = mail.reply_to()
    if reply_to:
        params["reply_to"] = reply_to
    if headers:
        params["headers"] = headers
    try:
        resend.Emails.send(params)
        return True
    except Exception as e:
        logger.error("Failed to send email to %s: %s: %s", to, type(e).__name__, e)
        return False


def _utc(value) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def run_weekly_digest() -> int:
    """Send weekly digest to all eligible users. Returns number of emails sent."""
    now = datetime.now(timezone.utc)
    if not NEXTAUTH_SECRET:
        # Without the signing secret no working unsubscribe link can be built,
        # and a digest must never go out without one.
        logger.error("Digest: NEXTAUTH_SECRET not set, not sending digests")
        return 0
    recipients = Database.get_digest_recipients()
    if not recipients:
        logger.info("Digest: no eligible recipients")
        return 0

    sent = 0
    for user in recipients:
        created_at = _utc(user["created_at"])
        last_sent = _utc(user["last_digest_sent"]) if user.get("last_digest_sent") else None
        # Query undelivered events by ingestion time from the window start; a
        # later insertion can carry an older source/fetch date. The display
        # range starts at the last send, or at the window start the first time.
        window_start = digest_window_start(created_at, last_sent, now)
        since = last_sent or window_start
        fetched = Database.get_feed_events_for_researchers(
            user["researcher_ids"], window_start, user_id=user["id"],
            legacy_since=since,
        ) if user.get("researcher_ids") else []
        tracked: list[dict] = []
        if user.get("paper_ids"):
            tracked_events, tracked_links = Database.get_tracked_paper_updates(
                user["id"], window_start, links_since=since,
            )
            tracked = _tracked_items(tracked_events, tracked_links)
        if not fetched and not tracked:
            continue
        # A tracked paper's update is listed once, under "Papers you track".
        tracked_ids = {item["paper_id"] for item in tracked}
        events, more = _cap_events([row for row in fetched if row["paper_id"] not in tracked_ids])
        tracked_shown = tracked[:DIGEST_MAX_EVENTS]
        more += len(tracked) - len(tracked_shown)

        unsubscribe_token = Database.generate_unsubscribe_token(
            user["id"], NEXTAUTH_SECRET
        )
        unsubscribe_url = unsubscribe_link(unsubscribe_token)

        since_str = since.strftime("%B %d")
        until_str = now.strftime("%B %d")
        subject = f"Econ Newsfeed — Weekly Digest ({since_str} – {until_str})"

        html = _render_digest_html(
            events, user.get("name"), unsubscribe_url, since, now, more, tracked_shown
        )
        text = _render_digest_text(
            events, user.get("name"), unsubscribe_url, since, now, more, tracked_shown
        )

        if _send_email(user["email"], subject, html, text,
                       unsubscribe_headers(unsubscribe_url, mail.reply_to())):
            # The capped-off events count as delivered too (the email links
            # to them), so they don't pile up into the next digest.
            delivered = [event["event_id"] for event in fetched]
            delivered += [eid for item in tracked for eid in item["event_ids"]]
            record_digest_delivery(user["id"], delivered, now)
            sent += 1
            logger.info("Digest sent to %s (%d events, %d tracked papers, %d more)",
                        user["email"], len(events), len(tracked_shown), more)

    logger.info("Weekly digest complete: %d/%d emails sent", sent, len(recipients))
    return sent
