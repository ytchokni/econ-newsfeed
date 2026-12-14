"use client";

import { useCallback, useRef, useSyncExternalStore, type KeyboardEvent } from "react";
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
const TAB_EVENT = "researcher-tab-change";

/**
 * Splits a researcher's papers into the page's tabs, in tab order. Working
 * Papers holds everything not yet published (R&R, accepted, unknown status),
 * Publications the published ones, Early Stage work in progress.
 */
export function groupPublications(publications: Publication[]): PublicationGroup[] {
  return [
    {
      key: "working-papers",
      label: "Working Papers",
      publications: publications.filter(
        (p) => p.status !== "published" && p.status !== "work_in_progress",
      ),
    },
    {
      key: "publications",
      label: "Publications",
      publications: publications.filter((p) => p.status === "published"),
    },
    {
      key: "early-stage",
      label: "Early Stage",
      publications: publications.filter((p) => p.status === "work_in_progress"),
    },
  ];
}

// The page is ISR-cached and rendered without the request, so the tab is read
// from the address bar on the client only. The server (and hydration) render
// the default tab; all panels are in the HTML either way.
function subscribe(onChange: () => void) {
  window.addEventListener("popstate", onChange);
  window.addEventListener(TAB_EVENT, onChange);
  return () => {
    window.removeEventListener("popstate", onChange);
    window.removeEventListener(TAB_EVENT, onChange);
  };
}
const getUrlTab = () => new URLSearchParams(window.location.search).get(TAB_PARAM);
const getServerUrlTab = () => null;

export default function PublicationTabs({
  researcherId,
  groups,
}: {
  researcherId: number;
  groups: PublicationGroup[];
}) {
  const urlTab = useSyncExternalStore(subscribe, getUrlTab, getServerUrlTab);
  const tabRefs = useRef<Partial<Record<PublicationTabKey, HTMLButtonElement | null>>>({});

  const visible = groups.filter((g) => g.publications.length > 0);
  // An unknown or empty tab in the URL falls back to the first non-empty one.
  const active = visible.find((g) => g.key === urlTab) ?? visible[0];

  const select = useCallback((key: PublicationTabKey) => {
    const url = new URL(window.location.href);
    url.searchParams.set(TAB_PARAM, key);
    // Replace, like the feed tabs: Back leaves the page, and coming back
    // (or sharing the link) restores the tab. Next keeps its router state.
    window.history.replaceState(null, "", url);
    window.dispatchEvent(new Event(TAB_EVENT));
  }, []);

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
      <div
        role="tablist"
        aria-label="Papers"
        onKeyDown={onKeyDown}
        className="flex overflow-x-auto [scrollbar-width:none] shadow-[inset_0_-1px_0_var(--line)] mb-5"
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
              className={`shrink-0 whitespace-nowrap font-sans text-[15px] px-4 py-3 border-b-2 cursor-pointer transition-colors focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[var(--accent)] ${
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
          <div className="space-y-3 animate-stagger">
            {g.publications.map((pub) => (
              <PublicationCard key={pub.id} publication={pub} primaryAuthorId={researcherId} />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
