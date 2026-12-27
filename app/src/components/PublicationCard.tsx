"use client";

import { useState } from "react";
import Link from "next/link";
import type { Publication } from "@/lib/types";
import { paperLinks } from "@/lib/paper-links";
import AuthorList from "./AuthorList";
import Highlight from "./Highlight";
import PaperStanding, { PAPER_TITLE_CLASS } from "./PaperStanding";
import TrackButton from "./TrackButton";

// At least 24 x 24 px, so they can be hit on a phone (WCAG 2.5.8).
const ACTION_CLASS =
  "inline-flex items-center min-h-6 min-w-6 text-[11px] font-semibold tracking-[0.08em] uppercase text-[var(--ink2)] hover:text-[var(--accent)] transition-colors";

/** One paper in a list: title, where it stands, authors, then links and actions. */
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

  // A status change shows only where the paper is now ("Accepted", "JPE"),
  // never its earlier status: a paper's history is not published.
  const isStatusChange = publication.event_type === "status_change";
  const status = isStatusChange ? publication.new_status ?? publication.status : publication.status;
  const venue = isStatusChange && publication.event_venue !== undefined
    ? publication.event_venue
    : publication.venue;

  return (
    <article className="py-[var(--rowpad)] border-b border-[var(--line)]">
      {/* Links to papers and researchers don't prefetch: a feed page holds
          dozens, and each prefetch is a request to the server. */}
      <h3 className={PAPER_TITLE_CLASS}>
        <Link
          href={`/papers/${publication.id}`}
          prefetch={false}
          className="hover:text-[var(--accent)] transition-colors"
        >
          <Highlight text={publication.title} terms={highlight} />
        </Link>
      </h3>

      <PaperStanding
        status={status}
        venue={venue}
        year={publication.year}
        onJournalClick={onJournalClick}
      />

      <p className="mt-1.5 m-0 text-sm leading-normal text-[var(--ink2)]">
        <AuthorList
          paperId={publication.id}
          authors={publication.authors}
          total={publication.author_count}
          others={publication.coauthors}
          othersTotal={publication.coauthor_count}
          primaryAuthorId={primaryAuthorId}
          highlight={highlight}
          showAffiliation
        />
      </p>

      <div className="mt-1.5 flex items-center gap-x-4 gap-y-1 flex-wrap empty:hidden">
        {publication.abstract && (
          <button
            type="button"
            aria-expanded={abstractOpen}
            onClick={() => setAbstractOpen((prev) => !prev)}
            className={`${ACTION_CLASS} bg-transparent border-none cursor-pointer p-0 gap-1`}
          >
            <span>Abstract</span>
            <svg
              aria-hidden="true"
              viewBox="0 0 10 6"
              fill="none"
              stroke="currentColor"
              strokeWidth={1.5}
              className={`w-2 h-[5px] transition-transform duration-200 ${abstractOpen ? "rotate-180" : ""}`}
            >
              <path strokeLinecap="round" strokeLinejoin="round" d="M1 1l4 4 4-4" />
            </svg>
          </button>
        )}
        {paperLinks(publication).map((link) => (
          <a
            key={link.url}
            href={link.url}
            target="_blank"
            rel="noopener noreferrer"
            className={ACTION_CLASS}
          >
            {link.label}
          </a>
        ))}
        <TrackButton paperId={publication.id} status={publication.status} className="ml-auto" />
      </div>

      {abstractOpen && publication.abstract && (
        <p className="mt-3 mb-0.5 pl-4 border-l-2 border-[var(--line2)] font-serif text-[15px] leading-relaxed text-[var(--ink2)] max-w-[68ch]">
          <Highlight text={publication.abstract} terms={highlight} />
        </p>
      )}
    </article>
  );
}
