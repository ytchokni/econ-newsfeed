import useSWR from "swr";
import type {
  FeedFilters,
  FilterOptions,
  JelCode,
  NotificationPrefs,
  PaginatedResponse,
  Publication,
  PublicationDetail,
  ResearchField,
  Researcher,
  ResearcherDetail,
  ResearcherFilters,
  UserFollowing,
  SuggestedResearchers,
  TrackedPaperIds,
  TrackedPapers,
  BibImportPreview,
  BulkTrackResult,
} from "./types";
import { buildPublicationsUrl } from "./feed-params";

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

async function fetchJson<T>(url: string): Promise<T> {
  const res = await fetch(url);
  if (!res.ok) {
    throw new Error(`API error: ${res.status} ${res.statusText}`);
  }
  return res.json();
}


export async function getPublications(
  page = 1,
  perPage = 20,
  filters?: FeedFilters
): Promise<PaginatedResponse<Publication>> {
  return fetchJson(buildPublicationsUrl(page, perPage, filters));
}

export async function getResearchers(): Promise<Researcher[]> {
  const data = await fetchJson<{ items: Researcher[] }>(
    `/api/researchers`
  );
  return data.items;
}

export async function getResearcher(id: number): Promise<ResearcherDetail> {
  return fetchJson(`/api/researchers/${id}`);
}

/**
 * The feed. The Following and Tracked presets need the visitor, so they go
 * through the signed-in proxy (/api/me/feed) once there is a user; the cache
 * key carries the user id so another account never sees this one's feed.
 */
export function usePublications(
  page = 1,
  perPage = 20,
  filters?: FeedFilters,
  userId?: string | null,
  enabled = true,
) {
  const url = buildPublicationsUrl(page, perPage, filters);
  // The Following and Tracked feeds belong to the signed-in user.
  const personal = filters?.preset === "following" || filters?.preset === "tracked";
  const key = !enabled ? null : personal && userId ? ([personalFeedUrl(url), userId] as const) : url;
  return useSWR<PaginatedResponse<Publication>>(
    key,
    (arg: string | readonly [string, string]) =>
      typeof arg === "string" ? fetchJson(arg) : fetchJsonAuth(arg[0]),
    { keepPreviousData: true },
  );
}

/** /api/publications?... → /api/me/feed?... (same query). */
export function personalFeedUrl(publicationsUrl: string): string {
  return publicationsUrl.replace(/^\/api\/publications(?=\?|$)/, "/api/me/feed");
}

export function useResearchers() {
  return useSWR<Researcher[]>("/api/researchers", async (url: string) => {
    const data = await fetchJson<{ items: Researcher[] }>(url);
    return data.items;
  });
}

/**
 * SWR options for a detail page whose data the server already rendered: show
 * it as is. Refetching on mount or focus would send every page view through
 * the /api proxy (a Vercel function call) for data the cached page already has.
 */
export function serverDataOptions<T>(fallbackData?: T) {
  return fallbackData === undefined
    ? {}
    : { fallbackData, revalidateOnMount: false, revalidateOnFocus: false, revalidateOnReconnect: false };
}

export function useResearcher(id: number, fallbackData?: ResearcherDetail) {
  return useSWR<ResearcherDetail>(`/api/researchers/${id}`, fetchJson, serverDataOptions(fallbackData));
}

export async function getFields(): Promise<ResearchField[]> {
  const data = await fetchJson<{ items: ResearchField[] }>(
    `/api/fields`
  );
  return data.items;
}

export function useFilterOptions() {
  return useSWR<FilterOptions>("/api/filter-options", fetchJson);
}

export function useResearcherOptions(search = "", ids?: string) {
  const query = search.trim();
  const params = ids ? new URLSearchParams({ ids }) : new URLSearchParams({ search: query });
  return useSWR<{ items: { id: number; name: string; affiliation: string | null }[] }>(
    ids || query.length >= 2 ? `/api/researcher-options?${params}` : null,
    fetchJson,
  );
}

export function useCapabilities(enabled = true) {
  return useSWR<{ weekly_digest_available: boolean; email_login_available?: boolean }>(
    enabled ? "/api/capabilities" : null,
    fetchJson,
  );
}

export function useJelCodes() {
  return useSWR<JelCode[]>("/api/jel-codes", async (url: string) => {
    const data = await fetchJson<{ items: JelCode[] }>(url);
    return data.items;
  });
}

export function usePublication(id: number, fallbackData?: PublicationDetail) {
  return useSWR<PublicationDetail>(
    `/api/publications/${id}`,
    fetchJson,
    serverDataOptions(fallbackData),
  );
}

/**
 * The paper with its full author lists, for a list that was sent in part.
 * Null (nothing to load yet) sends no request.
 */
export function useAllAuthors(paperId: number | null) {
  return useSWR<PublicationDetail>(
    paperId === null ? null : `/api/publications/${paperId}`,
    fetchJson,
    { revalidateOnFocus: false, revalidateOnReconnect: false, shouldRetryOnError: false },
  );
}

function buildResearchersUrl(filters?: ResearcherFilters, page?: number) {
  // The API caps anonymous pages at 50 (API_MAX_PER_PAGE); ask for no more.
  const params = new URLSearchParams({ per_page: "50" });
  if (page !== undefined) params.set("page", String(page));
  if (filters?.institution) params.set("institution", filters.institution);
  if (filters?.field) params.set("field", filters.field);
  if (filters?.position) params.set("position", filters.position);
  if (filters?.search) params.set("search", filters.search);
  if (filters?.preset) params.set("preset", filters.preset);
  return `/api/researchers?${params.toString()}`;
}

export function useResearchersPage(filters?: ResearcherFilters, page = 1, skip = false) {
  // Keep showing the previous results while the next query loads, so typing
  // does not flash a skeleton between every debounced keystroke.
  return useSWR<PaginatedResponse<Researcher>>(
    skip ? null : buildResearchersUrl(filters, page),
    fetchJson,
    { keepPreviousData: true },
  );
}

// Preserve the array response for consumers that only need the first page.
export function useResearchersFiltered(filters?: ResearcherFilters, skip = false) {
  const url = buildResearchersUrl(filters);
  return useSWR<Researcher[]>(skip ? null : url, async (u: string) => {
    const data = await fetchJson<{ items: Researcher[]; total: number }>(u);
    return data.items;
  });
}

export interface AdminDashboardData {
  health: {
    last_scrape: {
      started_at: string;
      status: string;
      urls_checked: number;
      urls_changed: number;
      pubs_extracted: number;
      duration_seconds: number | null;
    } | null;
    next_scrape_at: string | null;
    scrape_in_progress: boolean;
    total_researcher_urls: number;
    urls_by_page_type: Record<string, number>;
    deactivated_urls: number;
    at_risk_urls: number;
  };
  content: {
    total_papers: number;
    total_researchers: number;
    papers_by_status: Record<string, number>;
    papers_by_year: { year: string; count: number }[];
    researchers_by_position: Record<string, number>;
  };
  quality: {
    papers_with_abstract: number;
    papers_with_doi: number;
    papers_with_openalex: number;
    papers_with_draft_url: number;
    draft_url_valid: number;
    researchers_with_description: number;
    researchers_with_jel: number;
    researchers_with_openalex_id: number;
  };
  costs: {
    total_cost_usd: number;
    total_tokens: number;
    by_call_type: {
      call_type: string;
      cost: number;
      tokens: number;
      count: number;
    }[];
    by_model: { model: string; cost: number; tokens: number }[];
    last_30_days: { date: string; cost: number; tokens: number }[];
  };
  scrapes: {
    recent: {
      started_at: string;
      status: string;
      urls_checked: number;
      urls_changed: number;
      pubs_extracted: number;
      tokens_used: number;
      duration_seconds: number | null;
    }[];
    totals: { total_scrapes: number; total_pubs_extracted: number };
  };
  activity: {
    events_last_7d: Record<string, number>;
    events_last_30d: Record<string, number>;
    recent_events: {
      event_type: string;
      paper_title: string;
      created_at: string;
      details: string | null;
    }[];
  };
  extraction: {
    worker_enabled: boolean;
    queue: {
      never_extracted: number;
      changed_pending: number;
      total: number;
      oldest_changed_hours?: number | null;
    };
    throughput: {
      completions: { last_hour: number; last_24h: number; last_7d: number };
      attempts: { last_hour: number; last_24h: number; last_7d: number };
    };
    eta_days: number | null;
    last_call_at: string | null;
    last_extracted_at: string | null;
    tokens_last_24h: number;
    daily: { date: string; count: number }[];
    recent_calls: {
      called_at: string;
      context_url: string | null;
      model: string;
      total_tokens: number;
    }[];
  };
  discovery: {
    total_searched: number;
    pending_review: number;
    approved: number;
    rejected: number;
    no_result: number;
    pool_remaining: number;
  };
}

async function fetchJsonWithAuth<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (res.status === 401) {
    throw new Error("UNAUTHORIZED");
  }
  if (!res.ok) {
    throw new Error(`API error: ${res.status} ${res.statusText}`);
  }
  return res.json();
}

export function useAdminDashboard() {
  return useSWR<AdminDashboardData>(
    "/api/admin/dashboard",
    fetchJsonWithAuth,
    { refreshInterval: 60000 }
  );
}

export interface DeactivatedUrl {
  id: number;
  url: string;
  page_type: string;
  deactivation_reason: string;
  deactivated_at: string;
  consecutive_failures: number;
  researcher_name: string;
  researcher_id: number;
}

export interface AtRiskUrl {
  id: number;
  url: string;
  page_type: string;
  consecutive_failures: number;
  researcher_name: string;
  researcher_id: number;
}

export interface UrlDiscovery {
  id: number;
  researcher_id: number;
  url: string | null;
  subpages: { page_type: string; url: string }[] | null;
  confidence: number | null;
  search_query: string;
  searched_at: string;
  reviewed_at: string | null;
  first_name: string;
  last_name: string;
  affiliation: string | null;
  status?: string;
}

export interface DiscoveriesResponse {
  pending: UrlDiscovery[];
  recent: UrlDiscovery[];
}

export function useDeactivatedUrls() {
  return useSWR<DeactivatedUrl[]>(
    "/api/admin/deactivated-urls",
    fetchJsonWithAuth,
  );
}

export function useAtRiskUrls() {
  return useSWR<AtRiskUrl[]>(
    "/api/admin/at-risk-urls",
    fetchJsonWithAuth,
  );
}

/** Active pages that never name their owner (#262): owner not credited, review. */
export interface OwnershipReviewUrl {
  id: number;
  url: string;
  page_type: string;
  ownership_flag: string;
  ownership_flagged_at: string | null;
  researcher_name: string;
  researcher_id: number;
}

export function useOwnershipReviewUrls() {
  return useSWR<OwnershipReviewUrl[]>(
    "/api/admin/ownership-review-urls",
    fetchJsonWithAuth,
  );
}

export async function reactivateUrl(urlId: number): Promise<void> {
  await fetchJsonWithAuth(`/api/admin/reactivate-url/${urlId}`, {
    method: "POST",
  });
}

export function useDiscoveries() {
  return useSWR<DiscoveriesResponse>(
    "/api/admin/discoveries",
    fetchJsonWithAuth,
  );
}

export async function approveDiscovery(discoveryId: number): Promise<void> {
  await fetchJsonWithAuth(`/api/admin/discoveries/${discoveryId}/approve`, {
    method: "POST",
  });
}

export async function rejectDiscovery(discoveryId: number): Promise<void> {
  await fetchJsonWithAuth(`/api/admin/discoveries/${discoveryId}/reject`, {
    method: "POST",
  });
}

export interface ReviewItem {
  id: number;
  feed_event_id: number;
  model: string;
  issues: { type: string; severity: string; description: string; correction: string | null }[];
  corrections_applied: { type: string; paper_id?: number; event_id?: number; old_value: string | null; new_value: string | null }[] | null;
  reviewed_at: string;
  event_type: string;
  paper_id: number;
  paper_title: string;
}

export interface ReviewsResponse {
  items: ReviewItem[];
  total: number;
  stats: {
    total_reviewed: number;
    total_with_issues: number;
    total_corrections: number;
    corrections_by_type: Record<string, number>;
  };
}

export function useReviews(params: { has_corrections?: boolean; limit?: number; offset?: number } = {}) {
  const query = new URLSearchParams();
  if (params.has_corrections) query.set("has_corrections", "true");
  if (params.limit) query.set("limit", String(params.limit));
  if (params.offset) query.set("offset", String(params.offset));
  const qs = query.toString();
  return useSWR<ReviewsResponse>(
    `/api/admin/reviews${qs ? `?${qs}` : ""}`,
    fetchJsonWithAuth,
  );
}

// --- Authenticated API helpers ---
//
// Signed-in calls go to /api/me/*, a route handler on this app's server that
// reads the httpOnly session cookie and calls the backend with a token the
// page never sees (lib/me-proxy.ts). SWR keys carry the user id, so data
// cached for one account is not shown to the next one on this browser.

let sessionEndedHandler: (() => void) | null = null;

/**
 * Called when the backend refuses this browser's session: it expired,
 * the account signed out of all devices, or the account is gone. AuthProvider
 * signs the page out, so it stops showing a session that no longer works.
 */
export function onSessionEnded(handler: (() => void) | null): void {
  sessionEndedHandler = handler;
}

async function fetchJsonAuth<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, { ...init, credentials: "same-origin", cache: "no-store" });
  if (res.status === 401) {
    sessionEndedHandler?.();
    throw new Error("UNAUTHORIZED");
  }
  if (!res.ok) throw new Error(`API error: ${res.status} ${res.statusText}`);
  if (res.status === 204) return undefined as T;
  return res.json();
}

export const followingSwrKey = (userId: string | null | undefined) =>
  userId ? ["/api/me/following", userId] as const : null;

export function useFollowing(userId: string | null | undefined) {
  return useSWR<UserFollowing>(
    followingSwrKey(userId),
    ([url]: readonly [string, string]) => fetchJsonAuth(url),
  );
}

export async function followResearcher(researcherId: number): Promise<void> {
  await fetchJsonAuth(`/api/me/follow/${researcherId}`, { method: "POST" });
}

export async function unfollowResearcher(researcherId: number): Promise<void> {
  await fetchJsonAuth(`/api/me/follow/${researcherId}`, { method: "DELETE" });
}

export const suggestedResearchersSwrKey = (userId: string | null | undefined) =>
  userId ? ["/api/me/suggested-researchers", userId] as const : null;

/**
 * Researchers who often co-author with the ones this user follows. Not
 * revalidated on focus: a suggestion just followed stays in the list (its
 * button turns to "Following") instead of jumping away.
 */
export function useSuggestedResearchers(userId: string | null | undefined) {
  return useSWR<SuggestedResearchers>(
    suggestedResearchersSwrKey(userId),
    ([url]: readonly [string, string]) => fetchJsonAuth(url),
    { revalidateOnFocus: false },
  );
}

export const trackedPapersSwrKey = (userId: string | null | undefined) =>
  userId ? ["/api/me/tracked-papers", userId] as const : null;

export const trackedPaperDetailsSwrKey = (userId: string | null | undefined) =>
  userId ? ["/api/me/tracked-papers/details", userId] as const : null;

/** Ids of the papers the signed-in user tracks (for Track buttons). */
export function useTrackedPapers(userId: string | null | undefined) {
  return useSWR<TrackedPaperIds>(
    trackedPapersSwrKey(userId),
    ([url]: readonly [string, string]) => fetchJsonAuth(url),
  );
}

/** The tracked papers with their current status (the /tracked page). */
export function useTrackedPaperDetails(userId: string | null | undefined) {
  return useSWR<TrackedPapers>(
    trackedPaperDetailsSwrKey(userId),
    ([url]: readonly [string, string]) => fetchJsonAuth(url),
  );
}

export async function trackPaper(paperId: number): Promise<void> {
  await fetchJsonAuth(`/api/me/tracked-papers/${paperId}`, { method: "POST" });
}

export async function untrackPaper(paperId: number): Promise<void> {
  await fetchJsonAuth(`/api/me/tracked-papers/${paperId}`, { method: "DELETE" });
}

/** Which entries of a .bib file are on the site; tracks nothing. */
export async function previewBibImport(bibtex: string): Promise<BibImportPreview> {
  return fetchJsonAuth<BibImportPreview>("/api/me/tracked-papers/import/preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bibtex }),
  });
}

export async function trackPapers(paperIds: number[]): Promise<BulkTrackResult> {
  return fetchJsonAuth<BulkTrackResult>("/api/me/tracked-papers/bulk", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paper_ids: paperIds }),
  });
}

export const notificationPrefsSwrKey = (userId: string | null | undefined) =>
  userId ? ["/api/me/notifications", userId] as const : null;

export function useNotificationPrefs(userId: string | null | undefined) {
  return useSWR<NotificationPrefs>(
    notificationPrefsSwrKey(userId),
    ([url]: readonly [string, string]) => fetchJsonAuth(url),
  );
}

export async function updateNotificationPrefs(prefs: { digest_enabled: boolean }): Promise<void> {
  await fetchJsonAuth("/api/me/notifications", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(prefs),
  });
}

/** End every session of this account, on every device (this one included). */
export async function signOutEverywhere(): Promise<void> {
  await fetchJsonAuth("/api/me/sessions/revoke-all", { method: "POST" });
}

// --- Email-code login ---

export class EmailLoginRequestError extends Error {
  constructor(
    message: string,
    public code: string,
    public retryAfter: number | null,
  ) {
    super(message);
  }
}

/** Ask the backend to email a one-time sign-in code to this address. */
export async function requestEmailLoginCode(
  email: string,
): Promise<{ expires_in: number; resend_after: number }> {
  let res: Response;
  try {
    res = await fetch("/api/email-login/request-code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    });
  } catch {
    throw new EmailLoginRequestError("Couldn't reach the server. Check your connection.", "network", null);
  }
  if (res.ok) return res.json();
  let code = "request_failed";
  let message = "Something went wrong. Try again in a moment.";
  try {
    const body = await res.json();
    if (typeof body?.error?.code === "string") code = body.error.code;
    if (typeof body?.error?.message === "string" && code !== "rate_limit_exceeded") {
      message = body.error.message;
    }
  } catch {
    // Non-JSON error body: keep the generic message.
  }
  if (code === "rate_limit_exceeded") message = "Too many requests. Wait a minute and try again.";
  const retryAfter = Number(res.headers.get("Retry-After")) || null;
  throw new EmailLoginRequestError(message, code, retryAfter);
}
