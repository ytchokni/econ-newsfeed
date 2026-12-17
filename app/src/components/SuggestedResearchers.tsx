"use client";

import { useState } from "react";
import Link from "next/link";
import { useAuth } from "@/lib/auth";
import { useFollowing, useSuggestedResearchers, useTrackedPapers } from "@/lib/api";
import FollowButton from "@/components/FollowButton";

/** Suggestions shown before "Show more". */
const INITIAL_COUNT = 6;

/**
 * "Suggested for you" on /researchers: frequent co-authors of the researchers
 * the signed-in user follows, and authors of the papers they track
 * (GET /api/me/suggested-researchers). Hidden when signed out; a one-line
 * prompt when the user follows no one and tracks no paper yet.
 */
export default function SuggestedResearchers() {
  const { isAuthenticated, userId } = useAuth();
  const { data: following, error: followingError } = useFollowing(userId);
  const { data: tracked, error: trackedError } = useTrackedPapers(userId);
  const followCount = following?.researcher_ids?.length ?? 0;
  const trackedCount = tracked?.paper_ids?.length ?? 0;
  const hasSeeds = followCount > 0 || trackedCount > 0;
  const { data, error, isLoading } = useSuggestedResearchers(hasSeeds ? userId : null);
  const [expanded, setExpanded] = useState(false);

  if (!isAuthenticated || !userId) return null;
  // Until both lists are known, "follows no one" may not be true yet.
  const settled = (following || followingError) && (tracked || trackedError);
  if (!hasSeeds && !settled) return null;

  if (!hasSeeds) {
    return (
      <p className="mt-8 mb-0 text-[13px] text-[var(--muted)]">
        Follow a researcher or track a paper to see suggestions of the people they often write with.
      </p>
    );
  }

  if (error) return null;

  const items = data?.items ?? [];
  const shown = expanded ? items : items.slice(0, INITIAL_COUNT);

  return (
    <section aria-labelledby="suggested-heading" className="mt-8">
      <h2
        id="suggested-heading"
        className="m-0 text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)]"
      >
        Suggested for you
      </h2>
      <p className="mt-1 mb-0 text-[13px] text-[var(--ink2)]">
        {followCount > 0
          ? "Researchers who often write with the people you follow."
          : "Authors of the papers you track."}
      </p>

      {isLoading && !data && (
        <p aria-live="polite" className="mt-3 mb-0 text-[13px] text-[var(--muted)]">
          Loading suggestions…
        </p>
      )}

      {data && items.length === 0 && (
        <p className="mt-3 mb-0 text-[13px] text-[var(--muted)]">
          No suggestions yet: no co-authors of the researchers you follow, or authors of the papers you
          track, are listed here.
        </p>
      )}

      {shown.length > 0 && (
        <ul className="mt-2 mb-0 p-0 list-none">
          {shown.map((r) => (
            <li
              key={r.id}
              className="border-b border-[var(--line)] py-3 flex items-baseline justify-between gap-4 flex-wrap"
            >
              <div className="min-w-0">
                <div className="flex items-baseline gap-2 flex-wrap">
                  <Link
                    href={`/researchers/${r.id}`}
                    prefetch={false}
                    className="font-serif font-semibold text-[var(--ink)] text-[16px] leading-snug hover:text-[var(--accent)] transition-colors"
                  >
                    {[r.last_name, r.first_name].filter(Boolean).join(", ")}
                  </Link>
                  {r.affiliation && (
                    <span className="text-sm text-[var(--ink2)]">{r.affiliation}</span>
                  )}
                </div>
                <p className="mt-0.5 mb-0 text-xs text-[var(--muted)]">{r.reason}</p>
              </div>
              <div className="shrink-0">
                <FollowButton researcherId={r.id} size="sm" />
              </div>
            </li>
          ))}
        </ul>
      )}

      {items.length > INITIAL_COUNT && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-3 p-0 text-[13px] text-[var(--accent)] bg-transparent border-none cursor-pointer"
        >
          {expanded ? "Show fewer" : `Show ${items.length - INITIAL_COUNT} more`}
        </button>
      )}
    </section>
  );
}
