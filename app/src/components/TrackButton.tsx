"use client";

import { useCallback, useEffect, useState } from "react";
import { useSWRConfig } from "swr";
import { useAuth, useLoginModal } from "@/lib/auth";
import {
  trackPaper,
  trackedPaperDetailsSwrKey,
  trackedPapersSwrKey,
  untrackPaper,
  useTrackedPapers,
} from "@/lib/api";
import type { PublicationStatus } from "@/lib/types";

/**
 * A signed-out visitor who presses Track is asked to sign in; the paper is
 * remembered for this tab so signing in (an in-place email code, or Google's
 * redirect back to this page) finishes the click. It expires so a dismissed
 * sign-in does not track the paper at some later sign-in.
 */
export const PENDING_TRACK_KEY = "econ-newsfeed:pending-track";
const PENDING_TRACK_TTL_MS = 15 * 60 * 1000;

function rememberPendingTrack(paperId: number) {
  try {
    sessionStorage.setItem(PENDING_TRACK_KEY, JSON.stringify({ paperId, at: Date.now() }));
  } catch {
    // Private mode or storage off: the visitor presses Track again after signing in.
  }
}

/** Removes and returns the pending paper if it is this one and still fresh. */
function takePendingTrack(paperId: number): boolean {
  try {
    const raw = sessionStorage.getItem(PENDING_TRACK_KEY);
    if (!raw) return false;
    const pending = JSON.parse(raw) as { paperId?: number; at?: number };
    if (pending.paperId !== paperId) return false;
    sessionStorage.removeItem(PENDING_TRACK_KEY);
    return typeof pending.at === "number" && Date.now() - pending.at < PENDING_TRACK_TTL_MS;
  } catch {
    return false;
  }
}

function BookmarkIcon({ filled }: { filled: boolean }) {
  return (
    <svg
      aria-hidden="true"
      className="w-3.5 h-3.5"
      viewBox="0 0 24 24"
      fill={filled ? "currentColor" : "none"}
      stroke="currentColor"
      strokeWidth={2}
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M6 3h12a1 1 0 011 1v17l-7-4.5L5 21V4a1 1 0 011-1z" />
    </svg>
  );
}

/**
 * Track one paper: its updates (status, title, new links) go into the weekly
 * digest and the Tracked feed. Track / Tracking, like Follow / Following
 * for researchers. Published papers have nothing left to track, so the button
 * shows there only to untrack.
 */
export default function TrackButton({
  paperId,
  status,
  size = "sm",
}: {
  paperId: number;
  status?: PublicationStatus | null;
  size?: "sm" | "md";
}) {
  const { isAuthenticated, accessToken } = useAuth();
  const { openLoginModal } = useLoginModal();
  const { mutate } = useSWRConfig();
  const { data } = useTrackedPapers(accessToken);
  const [error, setError] = useState<string | null>(null);

  const isTracking = data?.paper_ids?.includes(paperId) ?? false;

  const setTracking = useCallback(
    async (track: boolean) => {
      if (!accessToken) return;
      const key = trackedPapersSwrKey(accessToken);
      const currentIds = data?.paper_ids ?? [];
      const nextIds = track
        ? [paperId, ...currentIds.filter((id) => id !== paperId)]
        : currentIds.filter((id) => id !== paperId);
      setError(null);
      mutate(key, { paper_ids: nextIds, max: data?.max ?? 0 }, false);
      try {
        if (track) await trackPaper(paperId, accessToken);
        else await untrackPaper(paperId, accessToken);
      } catch (e) {
        const message = e instanceof Error ? e.message : "";
        setError(
          message.includes("409")
            ? `You can track up to ${data?.max || 500} papers. Untrack one first.`
            : "Could not save. Please try again.",
        );
      } finally {
        mutate(key);
        mutate(trackedPaperDetailsSwrKey(accessToken));
      }
    },
    [accessToken, data, mutate, paperId],
  );

  // Finish a Track click that had to wait for sign-in.
  useEffect(() => {
    if (!isAuthenticated || !accessToken || !data) return;
    if (!takePendingTrack(paperId) || data.paper_ids.includes(paperId)) return;
    const key = trackedPapersSwrKey(accessToken);
    mutate(key, { ...data, paper_ids: [paperId, ...data.paper_ids] }, false);
    trackPaper(paperId, accessToken)
      .catch(() => undefined)
      .finally(() => {
        mutate(key);
        mutate(trackedPaperDetailsSwrKey(accessToken));
      });
  }, [isAuthenticated, accessToken, data, mutate, paperId]);

  const handleClick = useCallback(
    (e: React.MouseEvent) => {
      e.preventDefault();
      e.stopPropagation();
      if (!isAuthenticated) {
        rememberPendingTrack(paperId);
        openLoginModal();
        return;
      }
      void setTracking(!isTracking);
    },
    [isAuthenticated, isTracking, openLoginModal, paperId, setTracking],
  );

  if (status === "published" && !isTracking) return null;

  const sizeClasses = size === "md" ? "px-3.5 py-1.5 text-sm" : "px-2.5 py-0.5 text-xs";
  const hint = isTracking
    ? "Stop tracking this paper"
    : "Track this paper: get its updates in your weekly digest and Tracked feed";

  return (
    <span className="inline-flex items-center gap-2">
      <button
        type="button"
        onClick={handleClick}
        title={hint}
        className={`relative z-[1] inline-flex items-center gap-1.5 font-sans font-semibold rounded-full transition-all ${sizeClasses} ${
          isTracking
            ? "bg-[var(--accent)] text-white hover:opacity-90"
            : "border border-[var(--border)] text-[var(--text-muted)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
        }`}
      >
        <BookmarkIcon filled={isTracking} />
        {isTracking ? "Tracking" : "Track"}
      </button>
      {error && (
        <span role="alert" className="font-sans text-xs text-red-600">
          {error}
        </span>
      )}
    </span>
  );
}
