// Feed URL state <-> API request. Pure (no React/SWR), so the server page can
// compute the exact SWR key the client will use and pre-fill it.

import type { FeedFilters } from "./types";

/**
 * The ?tab= values. The feed offers three: Journal news (publications), New
 * papers and All updates. working_papers and work_in_progress are the old
 * separate tabs: their links still open New papers, narrowed to that stage.
 */
export type TabValue = "publications" | "new_papers" | "all" | "working_papers" | "work_in_progress";

export const VALID_TABS: TabValue[] = ["publications", "new_papers", "all", "working_papers", "work_in_progress"];

/** The choices of the feed's "Show" switch, in order. */
export type FeedSection = "publications" | "new_papers" | "all";

export const FEED_SECTIONS: { key: FeedSection; label: string }[] = [
  { key: "publications", label: "Journal news" },
  { key: "new_papers", label: "New papers" },
  { key: "all", label: "All updates" },
];

/**
 * New papers narrowed to one stage: its name in the filter drawer and the
 * label of its removable chip. Words as on the cards' status pills.
 */
export const NEW_PAPER_STAGES: { tab: "working_papers" | "work_in_progress"; label: string; chip: string }[] = [
  { tab: "working_papers", label: "Working papers", chip: "Working papers only" },
  { tab: "work_in_progress", label: "Work in progress", chip: "Work in progress only" },
];

/** The switch choice a tab belongs to. */
export function feedSection(tab: TabValue): FeedSection {
  return tab === "working_papers" || tab === "work_in_progress" ? "new_papers" : tab;
}

export const FILTER_PARAM_KEYS = ["institution", "preset", "search", "jel_code", "researcher_id", "journal"] as const satisfies readonly (keyof Omit<FeedFilters, "event_type" | "status" | "year">)[];

type FilterParamKey = (typeof FILTER_PARAM_KEYS)[number];

/** URL names that differ from the filter key: the search is shared as ?q=. */
const URL_PARAM_NAMES: Partial<Record<FilterParamKey, string>> = { search: "q" };

/** Older links used ?search=; they still open that search. */
const LEGACY_URL_PARAM_NAMES: Partial<Record<FilterParamKey, string>> = { search: "search" };

export function filterUrlParam(key: FilterParamKey): string {
  return URL_PARAM_NAMES[key] ?? key;
}

/**
 * The journal list a visitor's feed starts with: the RePEc Top 50
 * (backend/database/repec_top50.py). scripts/monitor.py watches this view.
 */
export const DEFAULT_FEED_PRESET = "repec_top50";

/** Longest search the API accepts (backend MAX_QUERY_CHARS). */
export const MAX_SEARCH_CHARS = 100;

/** Write the user's filters into a feed URL, under their URL names. */
export function setFilterParams(params: URLSearchParams, filters: FeedFilters): void {
  for (const key of FILTER_PARAM_KEYS) {
    const val = (filters as Record<string, string | undefined>)[key];
    if (val) params.set(filterUrlParam(key), val);
  }
}

export const TAB_FILTERS: Record<TabValue, { event_type?: string; status?: string }> = {
  all: {},
  publications: { event_type: "status_change", status: "revise_and_resubmit,accepted,published" },
  new_papers: { event_type: "new_paper", status: "working_paper,work_in_progress" },
  working_papers: { event_type: "new_paper", status: "working_paper" },
  work_in_progress: { event_type: "new_paper", status: "work_in_progress" },
};

export const FEED_PAGE_SIZE = 20;

/**
 * Signed-in users choose whose papers the feed shows: Everyone (the default
 * feed, with their filters and presets, the one signed-out visitors see),
 * Following (only researchers they follow) or Tracked papers (only papers
 * they track). Everyone is left out of URLs, so the default feed keeps its
 * plain URL.
 */
export type FeedView = "everyone" | "following" | "tracked";

export const FEED_VIEWS: { key: FeedView; label: string }[] = [
  { key: "everyone", label: "Everyone" },
  { key: "following", label: "Following" },
  { key: "tracked", label: "Tracked papers" },
];

export const FEED_VIEW_PARAM = "feed";

/** The backend preset that limits the feed to followed researchers. */
export const FOLLOWING_PRESET = "following";

/** The backend preset that limits the feed to papers the user tracks. */
export const TRACKED_PRESET = "tracked";

/** Feed views that show only the signed-in user's own follows or tracked papers. */
export function isPersonalFeedView(view: FeedView): view is "following" | "tracked" {
  return view === "following" || view === "tracked";
}

export function parseFeedView(params: URLSearchParams): FeedView {
  const view = params.get(FEED_VIEW_PARAM);
  // preset=following is the old "My Feed" link.
  if (view === "following" || params.get("preset") === FOLLOWING_PRESET) return "following";
  if (view === "tracked" || params.get("preset") === TRACKED_PRESET) return "tracked";
  // feed=all was the old "All" view: Everyone without a preset (filtersFromParams drops it).
  return "everyone";
}

export function parseTab(value: string | null): TabValue {
  if (value && VALID_TABS.includes(value as TabValue)) return value as TabValue;
  return "publications";
}

export function filtersFromParams(params: URLSearchParams): FeedFilters {
  const filters: FeedFilters = {};
  for (const key of FILTER_PARAM_KEYS) {
    const legacy = LEGACY_URL_PARAM_NAMES[key];
    const val = params.get(filterUrlParam(key)) || (legacy ? params.get(legacy) : null);
    if (val) (filters as Record<string, string>)[key] = val;
  }
  if (filters.search) filters.search = filters.search.slice(0, MAX_SEARCH_CHARS);
  // The Following tab replaces the old "My Feed" preset (see parseFeedView).
  if (filters.preset === FOLLOWING_PRESET || filters.preset === TRACKED_PRESET) delete filters.preset;
  // Explicit tabs or filters describe a shared view, including cleared filters.
  if (!params.has("tab") && Object.keys(filters).length === 0) {
    filters.preset = DEFAULT_FEED_PRESET;
  }
  // The old "All" view (feed=all) showed Everyone without the preset.
  if (params.get(FEED_VIEW_PARAM) === "all") delete filters.preset;
  return filters;
}

/** The user's filters plus the event type/status implied by the tab. */
export function mergeTabFilters(filters: FeedFilters, tab: TabValue): FeedFilters {
  const tabF = TAB_FILTERS[tab];
  return {
    ...filters,
    ...(tabF.event_type ? { event_type: tabF.event_type as FeedFilters["event_type"] } : {}),
    ...(tabF.status ? { status: tabF.status } : {}),
  };
}

/**
 * What the feed requests: the tab's filters with the user's preset in
 * Everyone, and the following or tracked preset in its place in Following
 * and Tracked papers (the API takes one preset).
 */
export function feedRequestFilters(filters: FeedFilters, tab: TabValue, view: FeedView): FeedFilters {
  const merged = mergeTabFilters(filters, tab);
  if (view === "everyone") return merged;
  const rest = { ...merged };
  delete rest.preset;
  return { ...rest, preset: view === "following" ? FOLLOWING_PRESET : TRACKED_PRESET };
}

export function buildPublicationsUrl(
  page: number,
  perPage: number,
  filters?: FeedFilters
): string {
  const params = new URLSearchParams({
    page: String(page),
    per_page: String(perPage),
  });
  if (filters?.status) params.set("status", filters.status);
  if (filters?.institution) params.set("institution", filters.institution);
  if (filters?.preset) params.set("preset", filters.preset);
  if (filters?.year) params.set("year", filters.year);
  if (filters?.search) params.set("search", filters.search);
  if (filters?.event_type) params.set("event_type", filters.event_type);
  if (filters?.jel_code) params.set("jel_code", filters.jel_code);
  if (filters?.researcher_id) params.set("researcher_id", filters.researcher_id);
  if (filters?.journal) params.set("journal", filters.journal);
  return `/api/publications?${params.toString()}`;
}

/** The API URL (and SWR key) for the default feed a visitor without query parameters sees. */
export function defaultFeedUrl(): string {
  const params = new URLSearchParams();
  return buildPublicationsUrl(1, FEED_PAGE_SIZE, mergeTabFilters(filtersFromParams(params), parseTab(null)));
}
