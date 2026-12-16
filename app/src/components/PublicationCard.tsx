"use client";

import { useState } from "react";
import Link from "next/link";
import type { Publication } from "@/lib/types";
import { statusPillConfig, chipForStatus, formatAuthor } from "@/lib/publication-utils";
import Highlight from "./Highlight";
import TrackButton from "./TrackButton";

/**
 * A journal name. In the feed it is a button that filters the feed to that
 * journal; elsewhere (no handler) it stays plain text.
 */
function JournalName({
  venue,
  onSelect,
  className,
}: {
  venue: string;
  onSelect?: (venue: string) => void;
  className: string;
}) {
  if (!onSelect) return <span className={className}>{venue}</span>;
  return (
    <button
      type="button"
      onClick={() => onSelect(venue)}
      title={`Show only updates in ${venue}`}
      aria-label={`Show only updates in ${venue}`}
      className={`${className} inline bg-transparent border-none p-0 m-0 text-left cursor-pointer underline decoration-dotted decoration-[var(--line2)] underline-offset-[3px] hover:text-[var(--accent)] hover:decoration-[var(--accent)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)] transition-colors`}
    >
      {venue}
    </button>
  );
}

export default function PublicationCard({
  publication,
  primaryAuthorId,
  onJournalClick,
  highlight,
}: {
  publication: Publication;
  primaryAuthorId?: number;
  /** Makes the journal name a filter button (the newsfeed passes this). */
  onJournalClick?: (venue: string) => void;
  /** Words of the current feed search, marked in the title and names. */
  highlight?: string[];
}) {
  const [abstractOpen, setAbstractOpen] = useState(false);
  const authors = publication.authors.map(formatAuthor);

  const isStatusChange = publication.event_type === "status_change";
  const paperVenue = publication.venue?.trim();
  const venueYear = [paperVenue, publication.year].filter(Boolean).join(", ");
  const eventVenue = (publication.event_venue !== undefined
    ? publication.event_venue
    : publication.venue)?.trim();

  const oldLabel = publication.old_status
    ? statusPillConfig[publication.old_status]?.label ?? publication.old_status
    : null;
  const newLabel = publication.new_status
    ? statusPillConfig[publication.new_status]?.label ?? publication.new_status
    : null;

  const fromChip = oldLabel ? chipForStatus(oldLabel) : null;
  const toChip = newLabel ? chipForStatus(newLabel) : null;

  const statusTag = !isStatusChange && publication.status
    ? statusPillConfig[publication.status]
    : null;

  return (
    <article className="py-[var(--rowpad)] border-b border-[var(--line)]">
      {/* Title with inline links. Links to papers and researchers don't
          prefetch: a feed page holds dozens, and each prefetch is a request
          to Vercel. */}
      <h3 className="m-0 font-sans text-xl font-semibold leading-[1.32] tracking-[-0.005em] text-[var(--ink)] max-w-[62ch]">
        <Link
          href={`/papers/${publication.id}`}
          prefetch={false}
          className="hover:text-[var(--accent)] transition-colors"
        >
          <Highlight text={publication.title} terms={highlight} />
        </Link>
        {publication.draft_available && publication.draft_url && (
          <a
            href={publication.draft_url}
            target="_blank"
            rel="noopener noreferrer"
            className="text-base font-medium text-[var(--ink2)] ml-2.5 whitespace-nowrap hover:text-[var(--accent)] transition-colors"
            onClick={(e) => e.stopPropagation()}
          >
            (Link)
          </a>
        )}
        {publication.doi && (
          <a
            href={`https://doi.org/${publication.doi}`}
            target="_blank"
            rel="noopener noreferrer"
            className="text-base font-medium text-[var(--ink2)] ml-2.5 whitespace-nowrap hover:text-[var(--accent)] transition-colors"
            onClick={(e) => e.stopPropagation()}
          >
            (DOI)
          </a>
        )}
      </h3>

      {/* Authors and venue */}
      <p className="mt-[7px] m-0 text-sm leading-normal text-[var(--ink2)]">
        {authors.map((a, i) => (
          <span key={a.id}>
            {i > 0 && <span className="text-[var(--muted)]">{" · "}</span>}
            <Link
              href={`/researchers/${a.id}`}
              prefetch={false}
              className={primaryAuthorId != null && a.id === primaryAuthorId
                ? "text-[var(--ink)] font-semibold hover:underline"
                : "hover:underline"
              }
            >
              <Highlight text={a.display} terms={highlight} />
            </Link>
            {a.affiliation && (
              <span className="text-[var(--muted)]">{` (${a.affiliation})`}</span>
            )}
          </span>
        ))}
        {!isStatusChange && venueYear && (
          <>
            <span className="text-[var(--muted)]">{"  ·  "}</span>
            {paperVenue && onJournalClick ? (
              <>
                <JournalName venue={paperVenue} onSelect={onJournalClick} className="italic text-[var(--ink2)]" />
                {publication.year && <span className="italic text-[var(--ink2)]">{`, ${publication.year}`}</span>}
              </>
            ) : (
              <span className="italic text-[var(--ink2)]">{venueYear}</span>
            )}
          </>
        )}
      </p>

      {/* Status change transition */}
      {isStatusChange && fromChip && toChip && oldLabel && newLabel && (
        <p className="mt-[9px] m-0 text-[13px] leading-relaxed text-[var(--muted)] flex items-center gap-[9px] flex-wrap">
          <span
            className="text-[10px] font-bold tracking-[0.1em] uppercase rounded-sm px-2 py-[3px]"
            style={{ color: fromChip.text, background: fromChip.bg, border: `1px solid ${fromChip.border}` }}
          >
            {oldLabel}
          </span>
          <span className="text-[var(--ink2)]">&rarr;</span>
          <span
            className="text-[10px] font-bold tracking-[0.1em] uppercase rounded-sm px-2 py-[3px]"
            style={{ color: toChip.text, background: toChip.bg, border: `1px solid ${toChip.border}` }}
          >
            {newLabel}
          </span>
          {eventVenue && (
            <>
              <span>at</span>
              <JournalName venue={eventVenue} onSelect={onJournalClick} className="italic text-[var(--ink2)] font-medium" />
            </>
          )}
          {publication.year && <span>({publication.year})</span>}
        </p>
      )}

      {/* Bottom row: status tag, abstract toggle, JEL codes */}
      <div className="mt-[13px] flex items-center gap-4 flex-wrap">
        {statusTag && (
          <span
            className="text-[10px] font-bold tracking-[0.1em] uppercase rounded-sm px-2 py-[3px]"
            style={{ color: statusTag.text, background: statusTag.bg, border: `1px solid ${statusTag.border}` }}
          >
            {statusTag.label}
          </span>
        )}
        {publication.abstract && (
          <button
            onClick={() => setAbstractOpen((prev) => !prev)}
            className="text-[11px] font-semibold tracking-[0.08em] uppercase text-[var(--ink2)] bg-transparent border-none cursor-pointer p-0 inline-flex items-center gap-[5px] hover:text-[var(--accent)] transition-colors"
          >
            <span>Abstract</span>
            <span
              className="inline-block text-[9px] transition-transform duration-200"
              style={{ transform: abstractOpen ? "rotate(180deg)" : "none" }}
            >
              &#9662;
            </span>
          </button>
        )}
        {publication.links && publication.links.length > 0 &&
          publication.links.map((link) => (
            <a
              key={link.url}
              href={link.url}
              target="_blank"
              rel="noopener noreferrer"
              className="text-[11px] font-semibold tracking-[0.08em] uppercase text-[var(--ink2)] hover:text-[var(--accent)] transition-colors"
              onClick={(e) => e.stopPropagation()}
            >
              {link.link_type?.toUpperCase() || "LINK"}
            </a>
          ))
        }
        <span className="flex-1" />
        <TrackButton paperId={publication.id} status={publication.status} />
      </div>

      {/* OpenAlex co-authors */}
      {publication.coauthors && publication.coauthors.length > 0 && (
        <p className="mt-1.5 text-xs text-[var(--muted)]">
          <span className="font-medium">All authors:</span>{" "}
          <Highlight text={publication.coauthors.map((ca) => ca.display_name).join(", ")} terms={highlight} />
        </p>
      )}

      {/* Abstract expanded */}
      {abstractOpen && publication.abstract && (
        <p className="mt-[14px] mb-[2px] pl-4 border-l-2 border-[var(--line2)] font-serif text-[15px] leading-relaxed text-[var(--ink2)] max-w-[68ch]">
          <Highlight text={publication.abstract} terms={highlight} />
        </p>
      )}
    </article>
  );
}
