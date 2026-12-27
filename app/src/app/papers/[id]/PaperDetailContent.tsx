"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { usePublication } from "@/lib/api";
import { paperLinks } from "@/lib/paper-links";
import { safeHttpUrl } from "@/lib/publication-utils";
import AuthorList from "@/components/AuthorList";
import PaperStanding from "@/components/PaperStanding";
import ErrorMessage from "@/components/ErrorMessage";
import TrackButton from "@/components/TrackButton";
import type { PublicationDetail } from "@/lib/types";

const LINK_COLORS: Record<string, string> = {
  DOI: "bg-indigo-100 text-indigo-700 hover:bg-indigo-200",
  DRAFT: "bg-[#c2594b]/10 text-[#c2594b] hover:bg-[#c2594b]/20",
};

/**
 * The paper as it is now. Its history (when we found it, earlier statuses,
 * when it changed) is not shown: the API no longer sends it.
 */
export default function PaperDetailContent({ id, initialData }: { id: number; initialData?: PublicationDetail }) {
  const router = useRouter();
  const { data: publication, error, isLoading } = usePublication(id, initialData);

  // Server-rendered pages pass initialData; SWR still reports isLoading while
  // it revalidates, so only show the skeleton when there is nothing to show.
  if (isLoading && !publication) {
    return (
      <div className="space-y-4 animate-pulse">
        <div className="h-4 w-24 bg-[var(--border-light)] rounded" />
        <div className="h-8 w-3/4 bg-[var(--border-light)] rounded" />
        <div className="h-4 w-1/2 bg-[var(--border-light)] rounded" />
        <div className="h-32 bg-[var(--border-light)] rounded" />
      </div>
    );
  }

  if (!publication) {
    return (
      <div className="space-y-4">
        <ErrorMessage message={error?.message || "Paper not found."} />
        <Link href="/" className="text-sm text-[var(--link)] hover:underline">
          &larr; Back to feed
        </Link>
      </div>
    );
  }

  const sourceUrl = safeHttpUrl(publication.source_url);

  return (
    <div className="max-w-[800px] mx-auto px-6 py-8">
      <button
        onClick={() => router.back()}
        className="font-sans text-sm text-[var(--text-muted)] hover:text-[var(--text-primary)] transition-colors mb-6"
      >
        &larr; Back
      </button>

      <h1 className="font-serif text-[22px] font-semibold text-[var(--text-primary)] leading-snug mb-2">
        {publication.title}
      </h1>

      <div className="flex items-start justify-between gap-4 mb-2">
        <PaperStanding
          status={publication.status}
          venue={publication.venue}
          year={publication.year}
          className=""
        />
        <TrackButton paperId={publication.id} status={publication.status} size="md" className="shrink-0" />
      </div>

      <p className="font-sans text-[15px] font-medium mb-5">
        <AuthorList
          paperId={publication.id}
          authors={publication.authors}
          others={publication.coauthors}
          separator=", "
          linkClassName="text-[var(--link)] hover:underline"
        />
      </p>

      {publication.abstract && (
        <div className="mb-4">
          <h2 className="font-sans text-xs font-bold uppercase tracking-wider text-[var(--text-muted)] mb-1.5">
            Abstract
          </h2>
          <p className="text-sm text-[var(--text-secondary)] leading-relaxed bg-[#faf8f4] border-l-2 border-[var(--border-light)] rounded-r-md p-3">
            {publication.abstract}
          </p>
        </div>
      )}

      <div className="font-sans flex items-center gap-2.5 flex-wrap mb-4">
        {paperLinks(publication).map((link) => (
          <a
            key={link.url}
            href={link.url}
            target="_blank"
            rel="noopener noreferrer"
            className={`inline-flex items-center min-h-6 gap-1 text-[10px] font-bold uppercase tracking-wider rounded px-2.5 py-0.5 transition-colors ${LINK_COLORS[link.label] ?? "bg-violet-50 text-violet-700 hover:bg-violet-100"}`}
          >
            {link.label}
            <svg aria-hidden="true" className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth={2}>
              <path strokeLinecap="round" strokeLinejoin="round" d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
            </svg>
          </a>
        ))}
        {sourceUrl && (
          <a
            href={sourceUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center min-h-6 gap-1 text-[10px] font-bold uppercase tracking-wider rounded px-2.5 py-0.5 bg-[#faf8f4] text-[var(--link)] hover:underline"
          >
            Source page
          </a>
        )}
      </div>

      {process.env.NODE_ENV === "development" && (
        <details className="mb-6">
          <summary className="font-sans text-xs font-bold uppercase tracking-wider text-[var(--text-muted)] cursor-pointer hover:text-[var(--text-secondary)]">
            Technical Details
          </summary>
          <dl className="mt-2 font-sans text-xs text-[var(--text-muted)] space-y-1">
            {publication.openalex_id && (
              <>
                <dt className="font-medium inline">OpenAlex ID: </dt>
                <dd className="inline">
                  <a
                    href={`https://openalex.org/works/${publication.openalex_id}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-[var(--link)] hover:underline"
                  >
                    {publication.openalex_id}
                  </a>
                </dd>
                <br />
              </>
            )}
            <dt className="font-medium inline">Source URL: </dt>
            <dd className="inline">{publication.source_url || "\u2014"}</dd>
            <br />
            <dt className="font-medium inline">Draft URL status: </dt>
            <dd className="inline">{publication.draft_url_status || "\u2014"}</dd>
          </dl>
        </details>
      )}
    </div>
  );
}
