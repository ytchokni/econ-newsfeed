"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import Link from "next/link";
import { useSearchParams, usePathname } from "next/navigation";
import { usePublications, useJelCodes, useFilterOptions, useResearcherOptions, useFollowing, useTrackedPapers } from "@/lib/api";
import { useAuth, useLoginModal } from "@/lib/auth";
import { formatDay, groupByDay } from "@/lib/feed-days";
import type { FeedFilters } from "@/lib/types";
import { joinInstitutions, splitInstitutions } from "@/lib/institution-list";
import { searchTerms } from "@/lib/highlight";
import {
  FEED_PAGE_SIZE,
  FEED_SECTIONS,
  FEED_VIEWS,
  FEED_VIEW_PARAM,
  MAX_SEARCH_CHARS,
  NEW_PAPER_STAGES,
  feedRequestFilters,
  feedSection,
  filtersFromParams,
  parseFeedView,
  isPersonalFeedView,
  parseTab,
  setFilterParams,
  type FeedView,
  type TabValue,
} from "@/lib/feed-params";
import PublicationCard from "@/components/PublicationCard";
import PublicationCardSkeleton from "@/components/PublicationCardSkeleton";
import ErrorMessage from "@/components/ErrorMessage";
import EmptyState from "@/components/EmptyState";
import SearchInput from "@/components/SearchInput";
import FilterDrawer from "@/components/FilterDrawer";
import ActiveFilterChips from "@/components/ActiveFilterChips";
import type { FilterChip } from "@/components/ActiveFilterChips";

/* ---------- helpers ---------- */

function filtersToParams(
  filters: FeedFilters,
  tab: TabValue,
  page: number,
  view: FeedView,
): URLSearchParams {
  const params = new URLSearchParams();
  params.set("tab", tab);
  if (view !== "everyone") params.set(FEED_VIEW_PARAM, view);
  if (page > 1) params.set("page", String(page));
  setFilterParams(params, filters);
  return params;
}

function parsePage(params: URLSearchParams): number {
  const requested = Number(params.get("page"));
  return Number.isSafeInteger(requested) && requested > 0 ? requested : 1;
}

/** The view a URL opens, written the way filtersToParams writes it. */
function viewQueryFromUrl(params: URLSearchParams): string {
  return filtersToParams(
    filtersFromParams(params), parseTab(params.get("tab")), parsePage(params), parseFeedView(params),
  ).toString();
}

/**
 * The day we noticed the items below it. It stands apart from the cards, whose
 * year is the paper's own, and says nothing about when a journal decided.
 */
function DayHeading({ day }: { day: string }) {
  return (
    <div className="flex items-center gap-[14px] mb-1.5">
      <h2 className="m-0 text-xs font-bold tracking-[0.08em] uppercase text-[var(--ink)] whitespace-nowrap">
        <time dateTime={day}>{formatDay(day)}</time>
      </h2>
      <span aria-hidden="true" className="flex-1 h-px bg-[var(--line2)]" />
    </div>
  );
}

/* ---------- constants ---------- */

const PRESET_LABELS: Record<string, string> = {
  top20: "Top-20 Departments",
  has_top5: "Researchers with a Top-5",
  top5_journals: "Top-5 Journals",
  repec_top50: "RePEc Top-50 Journals (default)",
  top5_and_field: "Top-5 & Top Field Journals",
  top100_repec: "Top-100 RePEc Journals",
};

/**
 * Presets that pick a set of journals. A single journal filter replaces them
 * (it is narrower), and choosing one of them drops the journal filter, so the
 * two never combine into an empty feed.
 */
const JOURNAL_SET_PRESETS = new Set([
  "repec_top50", "top5_and_field", "top5_journals", "top100_repec", "top5_rr_accepted",
]);

/** Tabs whose drawer offers no journal lists (see drawerPresetsForTab). */
function isNewPaperTab(tab: TabValue): boolean {
  return feedSection(tab) === "new_papers";
}


/* ---------- drawer presets per tab ---------- */

function drawerPresetsForTab(tab: TabValue): { value: string; label: string }[] {
  if (tab === "publications") {
    return [
      { value: "repec_top50", label: "RePEc Top-50 (default)" },
      { value: "top5_and_field", label: "Top-5 & Top Field Journals" },
      { value: "top5_journals", label: "Top-5 Journals" },
      { value: "top100_repec", label: "Top-100 RePEc" },
      { value: "top20", label: "Top-20 Departments" },
    ];
  }
  return [
    { value: "top20", label: "Top-20 Departments" },
    { value: "has_top5", label: "Has Top-5" },
  ];
}

/* ---------- main component ---------- */

export default function NewsfeedContent() {
  const { isAuthenticated, isLoading: authLoading, userId } = useAuth();
  const { openLoginModal } = useLoginModal();
  const searchParams = useSearchParams();
  const pathname = usePathname();

  const [activeTab, setActiveTab] = useState<TabValue>(() =>
    parseTab(searchParams.get("tab"))
  );
  const [page, setPage] = useState(() => parsePage(searchParams));
  const [filters, setFilters] = useState<FeedFilters>(() => filtersFromParams(searchParams));
  const [feedView, setFeedView] = useState<FeedView>(() => parseFeedView(searchParams));
  // Signed-out visitors have only Everyone. While the session loads we can't
  // tell yet. A Following or Tracked papers link (e.g. from the digest email)
  // shows Everyone with a prompt to sign in and keeps feed=following in the
  // URL, so signing in (an in-place email code, or Google's redirect back to
  // this URL) lands on Following.
  const signedOut = !isAuthenticated && !authLoading;
  const askToSignIn = isPersonalFeedView(feedView) && signedOut;
  const view: FeedView = isAuthenticated ? feedView : "everyone";
  const following = view === "following";
  const tracked = view === "tracked";
  // Presets belong to Everyone; Following and Tracked papers set them aside (kept in the URL).
  const presetsApply = view === "everyone";
  const section = feedSection(activeTab);
  const narrowedStage = NEW_PAPER_STAGES.find((s) => s.tab === activeTab);
  const feedTabRefs = useRef<Partial<Record<FeedView, HTMLButtonElement | null>>>({});
  const [drawerOpen, setDrawerOpen] = useState(false);

  // State is read from the URL on mount and written back to it below. When
  // the URL changes for another reason (the header logo or Feed tab going to
  // a bare "/", Back and Forward, a link to another feed view), the feed
  // follows it. Our own writes (history.replaceState below, which Next syncs
  // into useSearchParams at once) describe the view the state already shows,
  // so they change nothing.
  const urlQuery = searchParams.toString();
  const [previousUrlQuery, setPreviousUrlQuery] = useState(urlQuery);
  if (urlQuery !== previousUrlQuery) {
    setPreviousUrlQuery(urlQuery);
    const url = new URLSearchParams(urlQuery);
    if (viewQueryFromUrl(url) !== filtersToParams(filters, activeTab, page, feedView).toString()) {
      const next = filtersFromParams(url);
      setActiveTab(parseTab(url.get("tab")));
      setPage(parsePage(url));
      setFilters(next);
      setFeedView(parseFeedView(url));
    }
  }

  // The view the address bar describes, so a view it already shows (the
  // default view at a bare "/" after a homepage link) keeps its clean URL.
  const urlView = useRef<string | null>(null);
  useEffect(() => {
    urlView.current = viewQueryFromUrl(new URLSearchParams(urlQuery));
  }, [urlQuery]);

  const isInitialMount = useRef(true);
  useEffect(() => {
    if (isInitialMount.current) {
      isInitialMount.current = false;
      return;
    }
    const params = filtersToParams(filters, activeTab, page, feedView);
    const qs = params.toString();
    if (qs === urlView.current) return;
    urlView.current = qs;
    const next = qs ? `${pathname}?${qs}` : pathname;
    // Not router.replace: the feed fetches on the client, so a server round
    // trip per filter change buys nothing, and a late reply could land after
    // a newer change and revert it (e.g. text typed into search meanwhile).
    window.history.replaceState(null, "", next);
  }, [filters, activeTab, page, feedView, pathname]);

  const mergedFilters = useMemo<FeedFilters>(
    () => feedRequestFilters(filters, activeTab, view),
    [filters, activeTab, view],
  );

  const { data, error, isLoading, isValidating } = usePublications(
    page,
    FEED_PAGE_SIZE,
    mergedFilters,
    userId,
    // A Following or Tracked papers link waits for the session instead of loading Everyone first.
    !(isPersonalFeedView(feedView) && authLoading),
  );
  // A link may name the journal by abbreviation (?journal=JOLE); the chip shows
  // the full name the API resolved for that exact filter.
  const journalName =
    filters.journal && data?.journal === filters.journal && data.journal_name
      ? data.journal_name
      : filters.journal;
  const { data: followingData } = useFollowing(following ? userId : null);
  const followsNobody = following && followingData?.researcher_ids.length === 0;
  const { data: trackedData } = useTrackedPapers(tracked ? userId : null);
  const tracksNothing = tracked && trackedData?.paper_ids.length === 0;

  // keepPreviousData can belong to an earlier page/filter; wait for this response.
  if (data && !isLoading && !isValidating && data.page === page && page > Math.max(1, data.pages)) {
    setPage(Math.max(1, data.pages));
  }

  const handleFilterChange = useCallback((next: FeedFilters) => {
    setFilters(next);
    setPage(1);
  }, []);

  const handleFeedViewChange = useCallback((next: FeedView) => {
    setFeedView(next);
    setPage(1);
  }, []);

  // WAI-ARIA tabs: arrow keys, Home and End move between the tabs (and
  // select them); only the selected tab is in the Tab order.
  const handleFeedTabKeyDown = useCallback(
    (e: KeyboardEvent<HTMLDivElement>) => {
      // Leave shortcuts alone, e.g. Alt+Left/Right for the browser's back/forward.
      if (e.altKey || e.ctrlKey || e.metaKey) return;
      const keys = FEED_VIEWS.map((v) => v.key);
      const i = keys.indexOf(feedView);
      const target =
        e.key === "ArrowRight" ? keys[(i + 1) % keys.length]
        : e.key === "ArrowLeft" ? keys[(i - 1 + keys.length) % keys.length]
        : e.key === "Home" ? keys[0]
        : e.key === "End" ? keys[keys.length - 1]
        : null;
      if (!target) return;
      e.preventDefault();
      if (target !== feedView) handleFeedViewChange(target);
      feedTabRefs.current[target]?.focus();
    },
    [feedView, handleFeedViewChange],
  );

  const handleTabChange = useCallback((tab: TabValue) => {
    setActiveTab(tab);
    if (isNewPaperTab(tab)) {
      setFilters((current) =>
        // Their drawer offers no journal lists, so none can stay on unseen.
        current.preset && JOURNAL_SET_PRESETS.has(current.preset)
          ? { ...current, preset: undefined }
          : current
      );
    }
    setPage(1);
  }, []);

  /* ---------- filter data ---------- */

  const selectedInstitutions = splitInstitutions(filters.institution);
  const selectedJelCodes = filters.jel_code ? filters.jel_code.split(",") : [];
  const selectedResearchers = filters.researcher_id ? filters.researcher_id.split(",") : [];

  const { data: jelCodes } = useJelCodes();
  const jelOptions = (jelCodes ?? []).map((jel) => ({
    label: `${jel.code} — ${jel.name}`,
    value: jel.code,
  }));
  const jelLabelMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const jel of jelCodes ?? []) {
      map[jel.code] = `${jel.code} — ${jel.name}`;
    }
    return map;
  }, [jelCodes]);

  const { data: filterOptions } = useFilterOptions();
  const institutionOptions = (filterOptions?.institutions ?? []).map((inst) => ({
    label: inst,
    value: inst,
  }));
  const { data: selectedResearcherOptions } = useResearcherOptions("", filters.researcher_id);
  const researcherLabelMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const r of selectedResearcherOptions?.items ?? []) map[String(r.id)] = r.name;
    return map;
  }, [selectedResearcherOptions]);

  const handleJelChange = useCallback(
    (selected: string[]) => {
      handleFilterChange({ ...filters, jel_code: selected.join(",") || undefined });
    },
    [filters, handleFilterChange]
  );

  const handleInstitutionChange = useCallback(
    (selected: string[]) => {
      handleFilterChange({
        ...filters,
        institution: selected.length > 0 ? joinInstitutions(selected) : undefined,
      });
    },
    [filters, handleFilterChange]
  );

  const handleResearcherChange = useCallback(
    (selected: string[]) => {
      handleFilterChange({
        ...filters,
        researcher_id: selected.length > 0 ? selected.join(",") : undefined,
      });
    },
    [filters, handleFilterChange]
  );

  const handlePresetClick = useCallback(
    (value: string) => {
      if (filters.preset === value) {
        handleFilterChange({ ...filters, preset: undefined });
      } else {
        handleFilterChange({
          ...filters,
          preset: value,
          journal: JOURNAL_SET_PRESETS.has(value) ? undefined : filters.journal,
        });
      }
    },
    [filters, handleFilterChange]
  );

  const feedTopRef = useRef<HTMLDivElement | null>(null);
  const handleJournalClick = useCallback(
    (venue: string) => {
      handleFilterChange({
        ...filters,
        journal: venue,
        preset: filters.preset && JOURNAL_SET_PRESETS.has(filters.preset) ? undefined : filters.preset,
      });
      // The card clicked may be far down the page; show the new feed and its filter chip.
      feedTopRef.current?.scrollIntoView?.({ block: "start" });
    },
    [filters, handleFilterChange]
  );

  // Following and Tracked papers ignore presets, so their "clear" keeps the Everyone preset for later.
  // A narrowed stage ("Working papers only") is a chip too, so it goes back to all New papers.
  const clearAll = useCallback(() => {
    if (narrowedStage) setActiveTab("new_papers");
    handleFilterChange(!presetsApply && filters.preset ? { preset: filters.preset } : {});
  }, [narrowedStage, presetsApply, filters.preset, handleFilterChange]);

  const handleStageClick = useCallback(
    (value: string) => handleTabChange(activeTab === value ? "new_papers" : (value as TabValue)),
    [activeTab, handleTabChange],
  );

  // A search with no results: keep the words, drop the tab and other filters.
  const searchEverything = useCallback(() => {
    setActiveTab("all");
    handleFilterChange({ search: filters.search });
  }, [filters.search, handleFilterChange]);

  const highlightTerms = useMemo(() => searchTerms(filters.search), [filters.search]);

  const drawerPresets = useMemo(
    () => (presetsApply ? drawerPresetsForTab(activeTab) : []),
    [presetsApply, activeTab]
  );

  /* ---------- build chips ---------- */

  const chips = useMemo<FilterChip[]>(() => {
    const result: FilterChip[] = [];

    if (narrowedStage) {
      result.push({
        key: `stage:${narrowedStage.tab}`,
        label: narrowedStage.chip,
        onRemove: () => handleTabChange("new_papers"),
      });
    }

    if (filters.preset && presetsApply) {
      result.push({
        key: `preset:${filters.preset}`,
        label: PRESET_LABELS[filters.preset] ?? filters.preset,
        onRemove: () => handleFilterChange({ ...filters, preset: undefined }),
      });
    }

    if (filters.journal) {
      result.push({
        key: "journal",
        label: `Journal: ${journalName}`,
        onRemove: () => handleFilterChange({ ...filters, journal: undefined }),
      });
    }

    for (const inst of selectedInstitutions) {
      result.push({
        key: `inst:${inst}`,
        label: inst,
        onRemove: () => {
          const remaining = selectedInstitutions.filter((i) => i !== inst);
          handleFilterChange({
            ...filters,
            institution: remaining.length > 0 ? joinInstitutions(remaining) : undefined,
          });
        },
      });
    }

    for (const code of selectedJelCodes) {
      result.push({
        key: `jel:${code}`,
        label: jelLabelMap[code] ?? code,
        onRemove: () => {
          const remaining = selectedJelCodes.filter((c) => c !== code);
          handleFilterChange({
            ...filters,
            jel_code: remaining.length > 0 ? remaining.join(",") : undefined,
          });
        },
      });
    }

    for (const rid of selectedResearchers) {
      result.push({
        key: `researcher:${rid}`,
        label: researcherLabelMap[rid] ?? `Researcher ${rid}`,
        onRemove: () => {
          const remaining = selectedResearchers.filter((r) => r !== rid);
          handleFilterChange({
            ...filters,
            researcher_id: remaining.length > 0 ? remaining.join(",") : undefined,
          });
        },
      });
    }

    if (filters.search) {
      result.push({
        key: "search",
        label: `Search: ${filters.search}`,
        onRemove: () => handleFilterChange({ ...filters, search: undefined }),
      });
    }

    return result;
  }, [filters, presetsApply, narrowedStage, handleTabChange, selectedInstitutions, selectedJelCodes, jelLabelMap, selectedResearchers, researcherLabelMap, handleFilterChange, journalName]);

  return (
    <div className="max-w-[800px] mx-auto px-6">
      {/* Whose papers: Everyone / Following / Tracked papers, for signed-in users */}
      {isAuthenticated && (
        <div
          role="tablist"
          aria-label="Feed"
          onKeyDown={handleFeedTabKeyDown}
          className="pt-[22px] flex border-b border-[var(--line)]"
        >
          {FEED_VIEWS.map((v) => {
            const active = v.key === feedView;
            return (
              <button
                key={v.key}
                ref={(el) => {
                  feedTabRefs.current[v.key] = el;
                }}
                id={`feed-tab-${v.key}`}
                role="tab"
                aria-selected={active}
                aria-controls="feed-panel"
                tabIndex={active ? 0 : -1}
                onClick={() => handleFeedViewChange(v.key)}
                className={`flex-auto px-2 whitespace-nowrap text-[15px] py-3 -mb-px border-b-2 cursor-pointer transition-colors ${
                  active
                    ? "text-[var(--ink)] font-semibold border-[var(--accent)]"
                    : "text-[var(--muted)] font-medium border-transparent hover:text-[var(--ink)] hover:bg-[var(--line)]/30"
                }`}
              >
                {v.label}
              </button>
            );
          })}
        </div>
      )}

      {askToSignIn && (
        <div
          role="region"
          aria-label={feedView === "tracked" ? "Sign in to see your Tracked papers feed" : "Sign in to see your Following feed"}
          className="mt-[22px] flex items-center gap-3 flex-wrap px-4 py-3 rounded-sm border border-[var(--line2)] bg-[var(--bg-card,#fff)]"
        >
          <p className="m-0 flex-1 min-w-[220px] text-sm text-[var(--ink)]">
            {feedView === "tracked"
              ? "Sign in to see updates on papers you track."
              : "Sign in to see updates from researchers you follow."}
          </p>
          <button
            onClick={openLoginModal}
            className="text-xs font-medium px-[13px] py-[7px] rounded-sm cursor-pointer border bg-[var(--accent)] text-white border-[var(--accent)]"
          >
            Sign in
          </button>
          <button
            onClick={() => handleFeedViewChange("everyone")}
            className="text-xs font-medium text-[var(--muted)] bg-transparent border-none cursor-pointer hover:text-[var(--ink)]"
          >
            Not now
          </button>
        </div>
      )}

      {/* The feed, the panel of the Everyone / Following / Tracked papers tabs when signed in */}
      <div
        id="feed-panel"
        {...(isAuthenticated ? { role: "tabpanel", "aria-labelledby": `feed-tab-${feedView}` } : {})}
      >
      {/* What kind of update: a switch, not tabs, so it doesn't read as a second
          row of the same choice. One "All", here. */}
      <div className="pt-[22px]">
        <div
          role="group"
          aria-label="Show"
          className="inline-flex max-w-full rounded-sm border border-[var(--line2)] overflow-hidden"
        >
          {FEED_SECTIONS.map((t, i) => {
            const active = t.key === section;
            return (
              <button
                key={t.key}
                aria-pressed={active}
                onClick={() => handleTabChange(t.key)}
                className={`text-[13px] px-3 sm:px-4 py-[7px] whitespace-nowrap cursor-pointer transition-colors ${
                  i > 0 ? "border-l border-[var(--line2)]" : ""
                } ${
                  active
                    ? "bg-[var(--ink)] text-white font-semibold"
                    : "bg-transparent text-[var(--ink2)] font-medium hover:bg-[var(--line)]/50"
                }`}
              >
                {t.label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Search + Filters button */}
      <div ref={feedTopRef} className="mt-5 scroll-mt-4 flex items-center gap-3 flex-wrap">
        <div className="flex-1 min-w-[240px]">
          <SearchInput
            value={filters.search ?? ""}
            onChange={(v) => handleFilterChange({ ...filters, search: v.trim() ? v : undefined })}
            placeholder="Search titles, abstracts and authors…"
            maxLength={MAX_SEARCH_CHARS}
            slashShortcut
          />
        </div>

        <button
          onClick={() => setDrawerOpen(true)}
          className={`inline-flex items-center gap-1.5 text-xs font-medium px-[13px] py-[7px] rounded-sm cursor-pointer border transition-colors ${
            chips.length > 0
              ? "bg-[var(--ink)] text-white border-[var(--ink)]"
              : "bg-transparent text-[var(--ink2)] border-[var(--line2)] hover:border-[var(--muted)]"
          }`}
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <line x1="4" y1="6" x2="20" y2="6" />
            <line x1="4" y1="12" x2="20" y2="12" />
            <line x1="4" y1="18" x2="20" y2="18" />
            <circle cx="8" cy="6" r="2" fill="currentColor" />
            <circle cx="16" cy="12" r="2" fill="currentColor" />
            <circle cx="10" cy="18" r="2" fill="currentColor" />
          </svg>
          {chips.length > 0 ? `Filters (${chips.length})` : "Filters"}
        </button>
      </div>

      {/* Active filter chips */}
      <ActiveFilterChips chips={chips} onClearAll={clearAll} />

      {/* Results line */}
      <div className="mt-[18px] flex items-center gap-[14px]">
        {data && (
          <p className="m-0 text-[13px] text-[var(--muted)]" aria-live="polite">
            {data.total === 0
              ? "No updates"
              : `Showing ${data.items.length.toLocaleString("en-US")} of ${data.total.toLocaleString("en-US")} updates`}
          </p>
        )}
      </div>

      {/* Content */}
      <div className="pb-[90px]">
        {isLoading && !data && (
          <div className="mt-8 space-y-4">
            {Array.from({ length: 3 }).map((_, i) => (
              <PublicationCardSkeleton key={i} />
            ))}
          </div>
        )}

        {error && !data && (
          <div className="mt-8">
            <ErrorMessage message="Failed to load publications." />
          </div>
        )}

        {!isLoading && data && data.total === 0 && (
          followsNobody ? (
            <EmptyState
              message="You're not following anyone yet."
              hint={
                <>
                  <Link href="/researchers" className="text-[var(--accent)] hover:underline">
                    Browse researchers
                  </Link>{" "}
                  and follow the ones whose work you want to see here.
                </>
              }
            />
          ) : tracksNothing ? (
            <EmptyState
              message="You're not tracking any papers yet."
              hint="Press Track on a working paper or a paper under revision to see its updates here and in your weekly digest."
            />
          ) : tracked ? (
            trackedData && <EmptyState
              message="No updates on papers you track."
              hint={
                <>
                  {activeTab !== "all" && (
                    <>
                      <button
                        onClick={() => handleTabChange("all")}
                        className="text-[var(--accent)] bg-transparent border-none cursor-pointer"
                      >
                        Show all kinds of updates
                      </button>{" · "}
                    </>
                  )}
                  <Link href="/tracked" className="text-[var(--accent)] hover:underline">
                    See your tracked papers
                  </Link>
                </>
              }
              onClear={chips.length > 0 ? clearAll : undefined}
            />
          ) : following ? (
            // Until the follow list loads we can't tell which message applies.
            followingData && <EmptyState
              message="No updates from researchers you follow."
              hint={
                activeTab !== "all" ? (
                  <button
                    onClick={() => handleTabChange("all")}
                    className="text-[var(--accent)] bg-transparent border-none cursor-pointer"
                  >
                    Show all kinds of updates
                  </button>
                ) : undefined
              }
              onClear={chips.length > 0 ? clearAll : undefined}
            />
          ) : filters.search ? (
            <EmptyState
              message={`No updates match “${filters.search}”.`}
              hint={
                <span className="inline-flex flex-wrap justify-center gap-x-5 gap-y-2">
                  {(activeTab !== "all" || chips.length > 1) && (
                    <button
                      onClick={searchEverything}
                      className="text-[var(--accent)] bg-transparent border-none cursor-pointer"
                    >
                      Search all updates, without filters
                    </button>
                  )}
                  <button
                    onClick={() => handleFilterChange({ ...filters, search: undefined })}
                    className="text-[var(--accent)] bg-transparent border-none cursor-pointer"
                  >
                    Clear the search
                  </button>
                </span>
              }
            />
          ) : (
            <EmptyState onClear={clearAll} />
          )
        )}
        {data && data.total > 0 && data.items.length === 0 && (
          <p role="status" className="mt-8 text-sm text-[var(--muted)]">Loading the last available page…</p>
        )}

        {data && data.items.length > 0 && (
          <div className={isValidating && !isLoading ? "opacity-60 transition-opacity duration-200" : "transition-opacity duration-200"}>
            {groupByDay(data.items).map(({ day, items }) => (
              <section key={items[0].event_id ?? items[0].id} className="mt-[34px]">
                {day && <DayHeading day={day} />}
                {items.map((pub) => (
                  <PublicationCard
                    key={pub.event_id ?? pub.id}
                    publication={pub}
                    highlight={highlightTerms}
                    onJournalClick={handleJournalClick}
                  />
                ))}
              </section>
            ))}
          </div>
        )}
        {data && (data.pages > 1 || page > 1) && (
            /* Pagination */
            <div className="flex items-center justify-center gap-3 pt-8">
              {page > 1 ? (
                <button
                  onClick={() => setPage((p) => p - 1)}
                  className="px-5 py-2 text-sm font-medium border border-[var(--line2)] rounded-sm bg-white hover:border-[var(--muted)] transition-colors text-[var(--ink)]"
                >
                  &larr; Previous
                </button>
              ) : (
                <span />
              )}
              {data.pages > 0 && (
                <span className="text-sm text-[var(--muted)]">
                  Page {data.page} of {data.pages}
                </span>
              )}
              {data.page < data.pages && (
                <button
                  onClick={() => setPage((p) => p + 1)}
                  className="px-5 py-2 text-sm font-medium border border-[var(--line2)] rounded-sm bg-white hover:border-[var(--muted)] transition-colors text-[var(--ink)]"
                >
                  Next &rarr;
                </button>
              )}
            </div>
        )}
      </div>
      </div>

      {/* Filter Drawer */}
      <FilterDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        presets={drawerPresets}
        activePreset={filters.preset}
        onPresetClick={handlePresetClick}
        stages={section === "new_papers" ? NEW_PAPER_STAGES.map((st) => ({ value: st.tab, label: st.label })) : []}
        activeStage={narrowedStage?.tab}
        onStageClick={handleStageClick}
        institutionOptions={institutionOptions}
        selectedInstitutions={selectedInstitutions}
        onInstitutionChange={handleInstitutionChange}
        jelOptions={jelOptions}
        selectedJelCodes={selectedJelCodes}
        onJelChange={handleJelChange}
        selectedResearchers={selectedResearchers}
        onResearcherChange={handleResearcherChange}
        onResetAll={clearAll}
        totalResults={data?.total ?? null}
      />
    </div>
  );
}
