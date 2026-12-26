"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type KeyboardEvent } from "react";
import PublicationCard from "@/components/PublicationCard";
import EmptyState from "@/components/EmptyState";
import type { Publication } from "@/lib/types";

export type PublicationTabKey = "working-papers" | "publications" | "early-stage";

export interface PublicationGroup {
  key: PublicationTabKey;
  label: string;
  publications: Publication[];
}

/** Query parameter that holds the active tab, e.g. /researchers/1?tab=publications. */
export const TAB_PARAM = "tab";
/** Query parameter that holds the order of Publications; absent means by journal rank. */
export const SORT_PARAM = "sort";
const URL_EVENT = "researcher-url-change";

export type PublicationSort = "rank" | "year";
const SORTS: { key: PublicationSort; label: string; title: string }[] = [
  { key: "rank", label: "Journal rank", title: "Best RePEc-ranked journal first, other journals last" },
  { key: "year", label: "Year", title: "Newest first" },
];

const yearOf = (p: Publication) => Number(/^\d{4}$/.exec(p.year?.trim() ?? "")?.[0] ?? 0);

/**
 * "year": newest first, papers without a year last. "rank": the journal's
 * RePEc rank, best first, then journals outside the ranking; by year within
 * each. Ties go by title, so the order never reveals when we found a paper.
 */
export function sortPublications(publications: Publication[], sort: PublicationSort): Publication[] {
  const rankOf = (p: Publication) => (sort === "rank" ? p.journal_rank ?? Number.MAX_SAFE_INTEGER : 0);
  return [...publications].sort(
    (a, b) =>
      rankOf(a) - rankOf(b) ||
      yearOf(b) - yearOf(a) ||
      a.title.localeCompare(b.title, "en") ||
      a.id - b.id,
  );
}

/**
 * Splits a researcher's papers into the page's tabs, in tab order. Working
 * Papers holds everything not yet published (R&R, accepted, unknown status),
 * Publications the published ones, Early Stage work in progress. Publications
 * go by journal rank; the others, mostly without a journal, newest first.
 */
export function groupPublications(publications: Publication[]): PublicationGroup[] {
  return [
    {
      key: "working-papers",
      label: "Working Papers",
      publications: sortPublications(
        publications.filter((p) => p.status !== "published" && p.status !== "work_in_progress"),
        "year",
      ),
    },
    {
      key: "publications",
      label: "Publications",
      publications: sortPublications(publications.filter((p) => p.status === "published"), "rank"),
    },
    {
      key: "early-stage",
      label: "Early Stage",
      publications: sortPublications(publications.filter((p) => p.status === "work_in_progress"), "year"),
    },
  ];
}

// The page is ISR-cached and rendered without the request, so the tab and
// the order are read from the address bar on the client only. The server (and
// hydration) render the defaults; all panels are in the HTML either way.
function subscribe(onChange: () => void) {
  window.addEventListener("popstate", onChange);
  window.addEventListener(URL_EVENT, onChange);
  return () => {
    window.removeEventListener("popstate", onChange);
    window.removeEventListener(URL_EVENT, onChange);
  };
}
const getUrlTab = () => new URLSearchParams(window.location.search).get(TAB_PARAM);
const getUrlSort = () => new URLSearchParams(window.location.search).get(SORT_PARAM);
const getServerValue = () => null;

// Replace, like the feed tabs: Back leaves the page, and coming back (or
// sharing the link) restores the view. Next keeps its router state.
function setUrlParam(name: string, value: string | null) {
  const url = new URL(window.location.href);
  if (value === null) url.searchParams.delete(name);
  else url.searchParams.set(name, value);
  window.history.replaceState(null, "", url);
  window.dispatchEvent(new Event(URL_EVENT));
}

function SortControl({ sort }: { sort: PublicationSort }) {
  return (
    <div className="mb-2 flex items-center justify-end gap-2.5 font-sans text-xs">
      <span id="papers-sort-label" className="text-[var(--muted)]">Sort by</span>
      <div
        role="group"
        aria-labelledby="papers-sort-label"
        className="inline-flex rounded-sm border border-[var(--line2)] overflow-hidden"
      >
        {SORTS.map((s, i) => (
          <button
            key={s.key}
            type="button"
            title={s.title}
            aria-pressed={s.key === sort}
            onClick={() => setUrlParam(SORT_PARAM, s.key === "rank" ? null : s.key)}
            className={`px-2.5 py-1.5 whitespace-nowrap cursor-pointer transition-colors focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[var(--accent)] ${
              i > 0 ? "border-l border-[var(--line2)]" : ""
            } ${
              s.key === sort
                ? "bg-[var(--ink)] text-white font-semibold"
                : "bg-transparent text-[var(--ink2)] font-medium hover:bg-[var(--line)]/50"
            }`}
          >
            {s.label}
          </button>
        ))}
      </div>
    </div>
  );
}

export default function PublicationTabs({
  researcherId,
  groups,
}: {
  researcherId: number;
  groups: PublicationGroup[];
}) {
  const urlTab = useSyncExternalStore(subscribe, getUrlTab, getServerValue);
  const sort: PublicationSort =
    useSyncExternalStore(subscribe, getUrlSort, getServerValue) === "year" ? "year" : "rank";
  const tabRefs = useRef<Partial<Record<PublicationTabKey, HTMLButtonElement | null>>>({});
  const stripRef = useRef<HTMLDivElement | null>(null);
  // On narrow screens the strip scrolls sideways; fade the edge that hides tabs.
  const [overflow, setOverflow] = useState({ left: false, right: false });
  const measure = useCallback(() => {
    const el = stripRef.current;
    if (!el) return;
    const left = el.scrollLeft > 1;
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 1;
    setOverflow((o) => (o.left === left && o.right === right ? o : { left, right }));
  }, []);
  useEffect(() => {
    const el = stripRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [measure]);

  const visible = groups.filter((g) => g.publications.length > 0);
  // An unknown or empty tab in the URL falls back to the first non-empty one.
  const active = visible.find((g) => g.key === urlTab) ?? visible[0];
  const activeKey = active?.key;

  // With one paper, or no ranked journal, both orders are the same.
  const published = groups.find((g) => g.key === "publications")?.publications ?? [];
  const canSort = published.length > 1 && published.some((p) => p.journal_rank != null);

  // Keep the selected tab in view, e.g. Early Stage opened from a link on a
  // phone. Only the strip scrolls sideways: scrollIntoView would also scroll
  // the page down to a strip below the fold on every load.
  useEffect(() => {
    const strip = stripRef.current;
    const tab = activeKey ? tabRefs.current[activeKey] : null;
    if (!strip || !tab) return;
    const s = strip.getBoundingClientRect();
    const t = tab.getBoundingClientRect();
    if (t.left < s.left) strip.scrollLeft += t.left - s.left;
    else if (t.right > s.right) strip.scrollLeft += t.right - s.right;
  }, [activeKey]);

  const select = useCallback((key: PublicationTabKey) => setUrlParam(TAB_PARAM, key), []);

  const onKeyDown = useCallback(
    (e: KeyboardEvent<HTMLDivElement>) => {
      if (e.altKey || e.ctrlKey || e.metaKey || !active) return;
      const keys = visible.map((g) => g.key);
      const i = keys.indexOf(active.key);
      const target =
        e.key === "ArrowRight" ? keys[(i + 1) % keys.length]
        : e.key === "ArrowLeft" ? keys[(i - 1 + keys.length) % keys.length]
        : e.key === "Home" ? keys[0]
        : e.key === "End" ? keys[keys.length - 1]
        : null;
      if (!target) return;
      e.preventDefault();
      if (target !== active.key) select(target);
      tabRefs.current[target]?.focus();
    },
    [active, visible, select],
  );

  if (!active) {
    return <EmptyState message="No publications found for this researcher." />;
  }

  return (
    <div>
      <div className="relative mb-5">
        <div
          ref={stripRef}
          role="tablist"
          aria-label="Papers"
          onKeyDown={onKeyDown}
          onScroll={measure}
          className="flex overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden shadow-[inset_0_-1px_0_var(--line)]"
        >
          {visible.map((g) => {
            const selected = g.key === active.key;
            return (
              <button
                key={g.key}
                ref={(el) => {
                  tabRefs.current[g.key] = el;
                }}
                type="button"
                id={`papers-tab-${g.key}`}
                role="tab"
                aria-selected={selected}
                aria-controls={`papers-panel-${g.key}`}
                tabIndex={selected ? 0 : -1}
                onClick={() => select(g.key)}
                className={`shrink-0 whitespace-nowrap font-sans text-sm sm:text-[15px] px-3 sm:px-4 py-3 border-b-2 cursor-pointer transition-colors focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[var(--accent)] ${
                  selected
                    ? "text-[var(--ink)] font-semibold border-[var(--accent)]"
                    : "text-[var(--muted)] font-medium border-transparent hover:text-[var(--ink)] hover:bg-[var(--line)]/30"
                }`}
              >
                {g.label}{" "}
                <span className="tabular-nums font-normal">({g.publications.length})</span>
              </button>
            );
          })}
        </div>
        {overflow.left && (
          <div aria-hidden="true" className="pointer-events-none absolute inset-y-0 left-0 w-8 bg-linear-to-r from-[var(--bg)] to-transparent" />
        )}
        {overflow.right && (
          <div aria-hidden="true" className="pointer-events-none absolute inset-y-0 right-0 w-8 bg-linear-to-l from-[var(--bg)] to-transparent" />
        )}
      </div>

      {/* Every panel is rendered (inactive ones hidden), so crawlers see all papers. */}
      {visible.map((g) => (
        <div
          key={g.key}
          id={`papers-panel-${g.key}`}
          role="tabpanel"
          aria-labelledby={`papers-tab-${g.key}`}
          hidden={g.key !== active.key}
          tabIndex={0}
          className="focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-[var(--accent)] rounded-sm"
        >
          {/* Keeps the document outline (h1, then one h2 per category) for screen readers. */}
          <h2 className="sr-only">{g.label}</h2>
          {g.key === "publications" && canSort && <SortControl sort={sort} />}
          <div className="space-y-3 animate-stagger">
            {(g.key === "publications" ? sortPublications(g.publications, sort) : g.publications).map((pub) => (
              <PublicationCard key={pub.id} publication={pub} primaryAuthorId={researcherId} />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
