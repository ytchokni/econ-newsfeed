"use client";

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { KeyboardEvent } from "react";
import Link from "next/link";
import { useSearchParams, usePathname } from "next/navigation";
import { usePublications, useJelCodes, useFilterOptions, useResearcherOptions, useFollowing, useTrackedPapers } from "@/lib/api";
import { useAuth, useLoginModal } from "@/lib/auth";
import { formatDate, formatDayUTC } from "@/lib/publication-utils";
import type { FeedFilters, Publication } from "@/lib/types";
import { joinInstitutions, splitInstitutions } from "@/lib/institution-list";
import { searchTerms } from "@/lib/highlight";
import {
  FEED_PAGE_SIZE,
  FEED_VIEW_PARAM,
  MAX_SEARCH_CHARS,
  feedRequestFilters,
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

const noopSubscribe = () => () => {};

/**
 * False while hydrating server HTML, true afterwards. Date headings depend on
 * the visitor's clock and time zone, so the server and the first client
 * render use fixed UTC labels; relative local labels follow right after.
 */
function useHydrated(): boolean {
  return useSyncExternalStore(noopSubscribe, () => true, () => false);
}

function groupByDate(publications: Publication[], localLabels: boolean) {
  const groups: Map<string, Publication[]> = new Map();
  for (const pub of publications) {
    const dateStr = pub.event_date ?? pub.discovered_at;
    const key = localLabels ? formatDate(dateStr) : formatDayUTC(dateStr);
    const group = groups.get(key);
    if (group) {
      group.push(pub);
    } else {
      groups.set(key, [pub]);
    }
  }
  return groups;
}



function filtersToParams(
  filters: FeedFilters,
  tab: TabValue,
  page: number,
  view: FeedView,
): URLSearchParams {
  const params = new URLSearchParams();
  params.set("tab", tab);
  if (view !== "for_you") params.set(FEED_VIEW_PARAM, view);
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

function toLocalDate(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function quarterStart(d: Date): Date {
  const month = d.getMonth();
  const qMonth = month - (month % 3);
  return new Date(d.getFullYear(), qMonth, 1);
}

function formatChipDate(iso: string): string {
  const d = new Date(iso + "T00:00:00");
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

/* ---------- constants ---------- */

const MIN_DATE = "2026-06-15";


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

type DatePresetKey = "7d" | "month" | "quarter";

const DATE_PRESETS: { key: DatePresetKey; label: string }[] = [
  { key: "7d", label: "Last 7 days" },
  { key: "month", label: "This month" },
  { key: "quarter", label: "This quarter" },
];

function datePresetToSince(key: DatePresetKey): string {
  const now = new Date();
  switch (key) {
    case "7d": {
      const d = new Date(now);
      d.setDate(d.getDate() - 7);
      return toLocalDate(d);
    }
    case "month":
      return toLocalDate(new Date(now.getFullYear(), now.getMonth(), 1));
    case "quarter":
      return toLocalDate(quarterStart(now));
  }
}

/* ---------- types ---------- */



const FEED_VIEW_DEFS: { key: FeedView; label: string }[] = [
  { key: "for_you", label: "For You" },
  { key: "following", label: "Following" },
  { key: "tracked", label: "Tracked" },
  { key: "all", label: "All" },
];

const TAB_DEFS: { key: TabValue; label: string }[] = [
  { key: "work_in_progress", label: "Work in Progress" },
  { key: "working_papers", label: "Working Papers" },
  { key: "publications", label: "Publications" },
  { key: "all", label: "All" },
];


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
  const { isAuthenticated, isLoading: authLoading, accessToken } = useAuth();
  const { openLoginModal } = useLoginModal();
  const searchParams = useSearchParams();
  const pathname = usePathname();

  const [activeTab, setActiveTab] = useState<TabValue>(() =>
    parseTab(searchParams.get("tab"))
  );
  const [page, setPage] = useState(() => parsePage(searchParams));
  const [filters, setFilters] = useState<FeedFilters>(() => filtersFromParams(searchParams));
  const [feedView, setFeedView] = useState<FeedView>(() => parseFeedView(searchParams));
  // Signed-out visitors have only For You. While the session loads we can't
  // tell yet. An All link falls back to For You, also in the URL. A Following
  // link (e.g. from the digest email) shows For You with a prompt to sign in
  // and keeps feed=following in the URL, so signing in (an in-place email
  // code, or Google's redirect back to this URL) lands on Following.
  const signedOut = !isAuthenticated && !authLoading;
  if (feedView === "all" && signedOut) {
    setFeedView("for_you");
  }
  const askToSignIn = isPersonalFeedView(feedView) && signedOut;
  const view: FeedView = isAuthenticated ? feedView : "for_you";
  const following = view === "following";
  const tracked = view === "tracked";
  // Presets belong to For You; Following, Tracked and All set them aside (kept in the URL).
  const presetsApply = view === "for_you";
  const feedTabRefs = useRef<Partial<Record<FeedView, HTMLButtonElement | null>>>({});
  const [datePreset, setDatePreset] = useState<DatePresetKey | null>(null);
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
      if (next.since !== filters.since || next.until !== filters.until) setDatePreset(null);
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

  const hydrated = useHydrated();
  const mergedFilters = useMemo<FeedFilters>(
    () => feedRequestFilters(filters, activeTab, view),
    [filters, activeTab, view],
  );

  const { data, error, isLoading, isValidating } = usePublications(
    page,
    FEED_PAGE_SIZE,
    mergedFilters,
    accessToken,
    // A Following or All link waits for the session instead of loading For You first.
    !(feedView !== "for_you" && authLoading),
  );
  // A link may name the journal by abbreviation (?journal=JOLE); the chip shows
  // the full name the API resolved for that exact filter.
  const journalName =
    filters.journal && data?.journal === filters.journal && data.journal_name
      ? data.journal_name
      : filters.journal;
  const { data: followingData } = useFollowing(following ? accessToken : null);
  const followsNobody = following && followingData?.researcher_ids.length === 0;
  const { data: trackedData } = useTrackedPapers(tracked ? accessToken : null);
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
      const keys = FEED_VIEW_DEFS.map((v) => v.key);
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
    if (tab === "working_papers" || tab === "work_in_progress") {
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

  const handleDatePreset = useCallback(
    (key: DatePresetKey) => {
      if (datePreset === key) {
        setDatePreset(null);
        handleFilterChange({ ...filters, since: undefined, until: undefined });
      } else {
        setDatePreset(key);
        handleFilterChange({ ...filters, since: datePresetToSince(key), until: undefined });
      }
    },
    [datePreset, filters, handleFilterChange]
  );

  const handleSinceChange = useCallback(
    (value: string) => {
      setDatePreset(null);
      handleFilterChange({ ...filters, since: value || undefined });
    },
    [filters, handleFilterChange]
  );

  const handleUntilChange = useCallback(
    (value: string) => {
      setDatePreset(null);
      handleFilterChange({ ...filters, until: value || undefined });
    },
    [filters, handleFilterChange]
  );

  const handleAllTime = useCallback(() => {
    setDatePreset(null);
    handleFilterChange({ ...filters, since: undefined, until: undefined });
  }, [filters, handleFilterChange]);

  // Following, Tracked and All ignore presets, so their "clear" keeps the For You preset for later.
  const clearAll = useCallback(() => {
    setDatePreset(null);
    handleFilterChange(!presetsApply && filters.preset ? { preset: filters.preset } : {});
  }, [presetsApply, filters.preset, handleFilterChange]);

  // A search with no results: keep the words, drop the tab and other filters.
  const searchEverything = useCallback(() => {
    setDatePreset(null);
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

    if (datePreset) {
      const presetDef = DATE_PRESETS.find((d) => d.key === datePreset);
      result.push({
        key: "date_preset",
        label: presetDef?.label ?? datePreset,
        onRemove: () => {
          setDatePreset(null);
          handleFilterChange({ ...filters, since: undefined, until: undefined });
        },
      });
    } else {
      if (filters.since) {
        result.push({
          key: "since",
          label: `Since ${formatChipDate(filters.since)}`,
          onRemove: () => handleFilterChange({ ...filters, since: undefined }),
        });
      }
      if (filters.until) {
        result.push({
          key: "until",
          label: `Until ${formatChipDate(filters.until)}`,
          onRemove: () => handleFilterChange({ ...filters, until: undefined }),
        });
      }
    }

    if (filters.search) {
      result.push({
        key: "search",
        label: `Search: ${filters.search}`,
        onRemove: () => handleFilterChange({ ...filters, search: undefined }),
      });
    }

    return result;
  }, [filters, presetsApply, selectedInstitutions, selectedJelCodes, jelLabelMap, selectedResearchers, researcherLabelMap, datePreset, handleFilterChange, journalName]);

  return (
    <div className="max-w-[800px] mx-auto px-6">
      {/* For You / Following / Tracked / All, for signed-in users */}
      {isAuthenticated && (
        <div
          role="tablist"
          aria-label="Feed"
          onKeyDown={handleFeedTabKeyDown}
          className="pt-[22px] flex border-b border-[var(--line)]"
        >
          {FEED_VIEW_DEFS.map((v) => {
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
                className={`flex-1 text-[15px] py-3 -mb-px border-b-2 cursor-pointer transition-colors ${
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
          aria-label={feedView === "tracked" ? "Sign in to see your Tracked feed" : "Sign in to see your Following feed"}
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
            onClick={() => handleFeedViewChange("for_you")}
            className="text-xs font-medium text-[var(--muted)] bg-transparent border-none cursor-pointer hover:text-[var(--ink)]"
          >
            Not now
          </button>
        </div>
      )}

      {/* The feed, the panel of the For You / Following / Tracked / All tabs when signed in */}
      <div
        id="feed-panel"
        {...(isAuthenticated ? { role: "tabpanel", "aria-labelledby": `feed-tab-${feedView}` } : {})}
      >
      {/* Tabs */}
      <div className="pt-[22px]">
        <div className="flex gap-[30px] border-b border-[var(--line)]">
          {TAB_DEFS.map((t) => {
            const active = t.key === activeTab;
            return (
              <button
                key={t.key}
                onClick={() => handleTabChange(t.key)}
                className={`text-sm pb-[11px] -mb-px border-b-2 cursor-pointer transition-colors ${
                  active
                    ? "text-[var(--ink)] font-semibold border-[var(--accent)]"
                    : "text-[var(--muted)] font-medium border-transparent hover:text-[var(--ink)]"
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
            {Array.from(groupByDate(data.items, hydrated).entries()).map(([date, pubs]) => (
              <section key={date} className="mt-[34px]">
                <div className="flex items-center gap-[14px] mb-1.5">
                  {date === "Today" && (
                    <span className="w-1.5 h-1.5 rounded-full bg-[var(--accent)] inline-block" />
                  )}
                  <span className="text-xs font-bold tracking-[0.14em] uppercase text-[var(--ink)] whitespace-nowrap">
                    {date}
                  </span>
                  <span className="flex-1 h-px bg-[var(--line2)]" />
                  <span className="text-[11px] text-[var(--muted)] whitespace-nowrap">
                    {pubs.length} {pubs.length === 1 ? "item" : "items"}
                  </span>
                </div>

                {pubs.map((pub) => (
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
        datePreset={datePreset}
        onDatePreset={handleDatePreset}
        since={filters.since}
        until={filters.until}
        onSinceChange={handleSinceChange}
        onUntilChange={handleUntilChange}
        onAllTime={handleAllTime}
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
        minDate={MIN_DATE}
      />
    </div>
  );
}
