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
import AuthorList from "@/components/AuthorList";
import PaperStanding, { PAPER_TITLE_CLASS } from "@/components/PaperStanding";
import BibImport from "@/components/BibImport";
import type { PublicationStatus, TrackedPaper } from "@/lib/types";

// Statuses that belong to a journal: a working paper's series is not one.
const VENUE_STATUSES: ReadonlySet<PublicationStatus> = new Set([
  "revise_and_resubmit",
  "reject_and_resubmit",
  "accepted",
  "published",
]);

function TrackedRow({ paper, onUntrack }: { paper: TrackedPaper; onUntrack: (id: number) => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  return (
    <li className="py-[var(--rowpad)] border-b border-[var(--line)] flex items-start gap-4">
      <div className="flex-1 min-w-0">
        <h2 className={PAPER_TITLE_CLASS}>
          <Link href={`/papers/${paper.id}`} prefetch={false} className="hover:text-[var(--accent)] transition-colors">
            {paper.title}
          </Link>
        </h2>
        {/* Only the current state; no dates and no earlier statuses. */}
        <PaperStanding
          status={paper.status}
          venue={paper.status && VENUE_STATUSES.has(paper.status) ? paper.venue : null}
          year={paper.year}
        />
        {paper.authors.length > 0 && (
          <p className="mt-1.5 m-0 text-sm text-[var(--ink2)]">
            <AuthorList paperId={paper.id} authors={paper.authors} />
          </p>
        )}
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
  const { isAuthenticated, isLoading, userId } = useAuth();
  const { openLoginModal } = useLoginModal();
  const { mutate } = useSWRConfig();
  const { data, error, mutate: mutateDetails } = useTrackedPaperDetails(userId);
  const { data: prefs } = useNotificationPrefs(userId);
  const { data: capabilities } = useCapabilities();
  const [untrackError, setUntrackError] = useState<string | null>(null);

  const handleUntrack = useCallback(
    async (paperId: number) => {
      if (!userId || !data) return;
      setUntrackError(null);
      mutateDetails({ ...data, items: data.items.filter((p) => p.id !== paperId) }, false);
      try {
        await untrackPaper(paperId);
      } catch {
        setUntrackError("Could not untrack that paper. Please try again.");
      } finally {
        mutateDetails();
        mutate(trackedPapersSwrKey(userId));
      }
    },
    [userId, data, mutate, mutateDetails],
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
        shows up in your <Link href="/?feed=tracked" className="text-[var(--accent)] hover:underline">Tracked papers feed</Link>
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

      {userId && (
        <BibImport
          onTracked={() => {
            mutateDetails();
            mutate(trackedPapersSwrKey(userId));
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
