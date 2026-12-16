"use client";

import { useCallback, useState } from "react";
import Link from "next/link";
import { useSWRConfig } from "swr";
import { useAuth, useLoginModal } from "@/lib/auth";
import {
  trackedPapersSwrKey,
  untrackPaper,
  useCapabilities,
  useNotificationPrefs,
  useTrackedPaperDetails,
} from "@/lib/api";
import { formatAuthor, statusPillConfig } from "@/lib/publication-utils";
import BibImport from "@/components/BibImport";
import type { PublicationStatus, TrackedPaper } from "@/lib/types";

// Statuses that belong to a journal, so "at <venue>" reads correctly.
const VENUE_STATUSES: ReadonlySet<PublicationStatus> = new Set([
  "revise_and_resubmit",
  "reject_and_resubmit",
  "accepted",
  "published",
]);

/**
 * Where a tracked paper stands now: its status and, for journal statuses, the
 * journal. Only the current state; no dates and no earlier statuses.
 */
function CurrentState({ paper }: { paper: TrackedPaper }) {
  const pill = paper.status ? statusPillConfig[paper.status] : null;
  const venue = paper.venue?.trim();
  const showVenue = venue && paper.status && VENUE_STATUSES.has(paper.status);
  return (
    <p className="mt-2 m-0 flex items-center gap-2 flex-wrap text-[13px] text-[var(--muted)]">
      {pill && (
        <span
          className="text-[10px] font-bold tracking-[0.1em] uppercase rounded-sm px-2 py-[3px]"
          style={{ color: pill.text, background: pill.bg, border: `1px solid ${pill.border}` }}
        >
          {pill.label}
        </span>
      )}
      {showVenue && (
        <>
          <span>at</span>
          <span className="italic text-[var(--ink2)]">{venue}</span>
        </>
      )}
      {paper.year && <span>({paper.year})</span>}
    </p>
  );
}

function TrackedRow({ paper, onUntrack }: { paper: TrackedPaper; onUntrack: (id: number) => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const authors = paper.authors.map(formatAuthor);
  return (
    <li className="py-4 border-b border-[var(--line)] flex items-start gap-4">
      <div className="flex-1 min-w-0">
        <h2 className="m-0 font-sans text-base font-semibold leading-snug text-[var(--ink)]">
          <Link href={`/papers/${paper.id}`} prefetch={false} className="hover:text-[var(--accent)] transition-colors">
            {paper.title}
          </Link>
        </h2>
        {authors.length > 0 && (
          <p className="mt-1 m-0 text-sm text-[var(--ink2)]">
            {authors.map((a, i) => (
              <span key={a.id}>
                {i > 0 && <span className="text-[var(--muted)]">{" · "}</span>}
                <Link href={`/researchers/${a.id}`} prefetch={false} className="hover:underline">
                  {a.display}
                </Link>
              </span>
            ))}
          </p>
        )}
        <CurrentState paper={paper} />
      </div>
      <button
        type="button"
        disabled={busy}
        aria-label={`Untrack ${paper.title}`}
        onClick={async () => {
          setBusy(true);
          try {
            await onUntrack(paper.id);
          } finally {
            setBusy(false);
          }
        }}
        className="shrink-0 font-sans text-xs font-semibold rounded-full px-3 py-1 border border-[var(--border)] text-[var(--text-muted)] hover:border-red-500 hover:text-red-600 transition-colors disabled:opacity-50"
      >
        Untrack
      </button>
    </li>
  );
}

export default function TrackedPapersPage() {
  const { isAuthenticated, isLoading, accessToken } = useAuth();
  const { openLoginModal } = useLoginModal();
  const { mutate } = useSWRConfig();
  const { data, error, mutate: mutateDetails } = useTrackedPaperDetails(accessToken);
  const { data: prefs } = useNotificationPrefs(accessToken);
  const { data: capabilities } = useCapabilities();
  const [untrackError, setUntrackError] = useState<string | null>(null);

  const handleUntrack = useCallback(
    async (paperId: number) => {
      if (!accessToken || !data) return;
      setUntrackError(null);
      mutateDetails({ ...data, items: data.items.filter((p) => p.id !== paperId) }, false);
      try {
        await untrackPaper(paperId, accessToken);
      } catch {
        setUntrackError("Could not untrack that paper. Please try again.");
      } finally {
        mutateDetails();
        mutate(trackedPapersSwrKey(accessToken));
      }
    },
    [accessToken, data, mutate, mutateDetails],
  );

  if (isLoading) return null;

  if (!isAuthenticated) {
    return (
      <div className="max-w-[800px] mx-auto px-6 py-8">
        <h1 className="text-2xl font-bold text-[var(--text-primary)] mb-3">Tracked papers</h1>
        <p className="text-sm text-[var(--text-muted)] mb-4">
          Sign in to see the papers you track and their current status.
        </p>
        <button
          onClick={openLoginModal}
          className="text-xs font-medium px-[13px] py-[7px] rounded-sm cursor-pointer border bg-[var(--accent)] text-white border-[var(--accent)]"
        >
          Sign in
        </button>
      </div>
    );
  }

  const digestAvailable = capabilities?.weekly_digest_available === true;
  const digestOn = prefs?.digest_enabled === true;

  return (
    <div className="max-w-[800px] mx-auto px-6 py-8">
      <h1 className="text-2xl font-bold text-[var(--text-primary)] mb-2">Tracked papers</h1>
      <p className="text-sm text-[var(--text-muted)] mb-2">
        Each paper as it stands now. When one changes status, gets a new title or a new link, it
        shows up in your <Link href="/?feed=tracked" className="text-[var(--accent)] hover:underline">Tracked feed</Link>
        {digestAvailable && digestOn && " and your weekly digest"}.
      </p>
      {digestAvailable && prefs && !digestOn && (
        <p className="text-sm text-[var(--text-muted)] mb-2">
          Want these updates by email?{" "}
          <Link href="/settings" className="text-[var(--accent)] hover:underline">
            Turn on the weekly digest
          </Link>
          .
        </p>
      )}

      {accessToken && (
        <BibImport
          accessToken={accessToken}
          onTracked={() => {
            mutateDetails();
            mutate(trackedPapersSwrKey(accessToken));
          }}
        />
      )}

      {untrackError && <p role="alert" className="mt-3 text-sm text-red-600">{untrackError}</p>}

      {error && !data && (
        <p role="alert" className="mt-6 text-sm text-red-600">Could not load your tracked papers.</p>
      )}

      {data && data.items.length === 0 && (
        <div className="mt-8 text-center">
          <p className="text-base text-[var(--ink)]">You&apos;re not tracking any papers yet.</p>
          <p className="mt-2 text-[13px] text-[var(--muted)]">
            Press <span className="font-semibold">Track</span> on a working paper or a paper under
            revision, in the <Link href="/" className="text-[var(--accent)] hover:underline">feed</Link> or
            on its page, or import them from a .bib file above.
          </p>
        </div>
      )}

      {data && data.items.length > 0 && (
        <>
          <p className="mt-4 text-[13px] text-[var(--muted)]" aria-live="polite">
            {data.items.length === 1 ? "1 paper" : `${data.items.length} papers`}
            {data.items.length >= data.max && ` (the most you can track is ${data.max})`}
          </p>
          <ul className="mt-2 list-none p-0">
            {data.items.map((paper) => (
              <TrackedRow key={paper.id} paper={paper} onUntrack={handleUntrack} />
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
