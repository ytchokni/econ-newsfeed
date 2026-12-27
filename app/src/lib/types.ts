export interface Author {
  id: number;
  first_name: string;
  last_name: string;
  affiliation: string | null;
}

export type PublicationStatus =
  | "published"
  | "accepted"
  | "revise_and_resubmit"
  | "reject_and_resubmit"
  | "working_paper"
  | "work_in_progress";

export type DraftUrlStatus = "unchecked" | "valid" | "invalid" | "timeout";

export type LinkType =
  | "pdf" | "ssrn" | "nber" | "arxiv" | "doi"
  | "journal" | "drive" | "dropbox" | "repository" | "other";

export interface PaperLink {
  url: string;
  link_type: LinkType | null;
}

export type EventType = 'new_paper' | 'status_change';

export interface OpenAlexCoAuthor {
  display_name: string;
  openalex_author_id: string | null;
}

export interface Publication {
  id: number;
  title: string;
  authors: Author[];
  /** Set on a researcher's page, where ``authors`` of a very long list holds
   *  only the first few and that researcher. */
  author_count?: number;
  year: string | null;
  venue: string | null;
  source_url: string | null;
  status: PublicationStatus | null;
  abstract: string | null;
  draft_url: string | null;
  draft_url_status: DraftUrlStatus;
  draft_available: boolean;
  doi: string | null;
  /** Authors OpenAlex names who are not in ``authors``. */
  coauthors: OpenAlexCoAuthor[];
  /** As ``author_count``, for ``coauthors``. */
  coauthor_count?: number;
  /** RePEc rank of the journal (1 is best), on a researcher's page; null
   *  outside the ranking. The list lives in backend/database/repec_top50.py. */
  journal_rank?: number | null;
  links: PaperLink[];
  event_id?: number;
  event_type?: EventType;
  /** The day (UTC, "2026-11-24") we noticed this event; feed items only. Paper
   *  and researcher pages never get one: a paper's history is not published. */
  event_date?: string | null;
  /** The paper's status as of this event. The API never sends an earlier one. */
  new_status?: PublicationStatus | null;
  event_venue?: string | null;
  event_source_url?: string | null;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
  researcher_count?: number;
  /** /api/publications: the journal filter as sent, and its full name for display. */
  journal?: string | null;
  journal_name?: string | null;
  /** "Did you mean …?" query from /api/researchers when only similar names matched. */
  suggestion?: string | null;
}

export interface ResearcherUrl {
  id: number;
  page_type: string;
  url: string;
}

export interface ResearchField {
  id: number;
  name: string;
  slug: string;
}

export interface JelCode {
  code: string;
  name: string;
}

/** Where a bio comes from: quoted word for word from the homepage, or AI-written. */
export type DescriptionSource = "homepage_quote" | "ai_summary";

export interface Researcher {
  id: number;
  first_name: string;
  last_name: string;
  position: string | null;
  affiliation: string | null;
  description: string | null;
  /** Null without a bio; absent from older API responses (then treated as AI-written). */
  description_source?: DescriptionSource | null;
  /** The page a quoted bio is from. */
  description_source_url?: string | null;
  urls: ResearcherUrl[];
  website_url: string | null;
  publication_count: number;
  fields: ResearchField[];
  jel_codes: JelCode[];
  /** Set by /api/researchers when searching; "similar" = spelling fallback. */
  match?: "name" | "affiliation" | "similar" | null;
}

/** A paper as it is now; its history (when it was found, earlier statuses) is not published. */
export interface PublicationDetail extends Publication {
  openalex_id?: string | null;
}

export interface FeedFilters {
  status?: string;
  institution?: string;
  preset?: string;
  year?: string;
  search?: string;
  event_type?: "new_paper" | "status_change";
  jel_code?: string;
  researcher_id?: string;
  /** One journal, as named on a feed card. */
  journal?: string;
}

export interface ResearcherDetail extends Researcher {
  publications: Publication[];
  openalex_author_id?: string | null;
}

export interface FilterOptions {
  institutions: string[];
  positions: string[];
  fields: ResearchField[];
  researchers: { id: number; name: string }[];
}

export interface ResearcherFilters {
  institution?: string;
  field?: string;
  position?: string;
  search?: string;
  preset?: string;
}

export interface UserFollowing {
  researcher_ids: number[];
}

/**
 * "Suggested for you" on /researchers: a frequent co-author of researchers the
 * user follows (or an author of papers they track). Names and counts only.
 */
export interface SuggestedResearcher {
  id: number;
  first_name: string;
  last_name: string;
  affiliation: string | null;
  /** E.g. "Co-author of Ana Lee and Bo Kim · 5 joint papers". */
  reason: string;
  coauthors: { id: number; name: string }[];
  coauthor_count: number;
  joint_papers: number;
  tracked_papers: number;
}

export interface SuggestedResearchers {
  items: SuggestedResearcher[];
}

export interface TrackedPaperIds {
  paper_ids: number[];
  /** Most papers one account can track. */
  max: number;
}

/** A tracked paper as it is now: no discovery date, no history. */
export interface TrackedPaper {
  id: number;
  title: string;
  status: PublicationStatus | null;
  venue: string | null;
  year: string | null;
  doi: string | null;
  authors: { id: number; first_name: string; last_name: string }[];
}

/** A .bib entry found on the site (POST /api/me/tracked-papers/import/preview). */
export interface BibImportMatch {
  key: string;
  /** How it was found: same DOI, same title, or a similar title with the same authors. */
  match: "doi" | "title" | "similar_title";
  /** Found by a short or generic title with no authors to confirm it: not ticked. */
  review: boolean;
  tracked: boolean;
  paper: Omit<TrackedPaper, "doi">;
}

export interface BibImportPreview {
  entries: number;
  matched: BibImportMatch[];
  /** checked=false: the time limit for one file ran out before this entry was looked up. */
  unmatched: { key: string; title: string; year: string | null; checked: boolean }[];
  tracked_count: number;
  max: number;
}

export interface BulkTrackResult {
  tracked: number[];
  already_tracked: number;
  over_limit: number;
  not_found: number;
  max: number;
}

export interface TrackedPapers {
  items: TrackedPaper[];
  max: number;
}

export interface NotificationPrefs {
  digest_enabled: boolean;
  /** A new account has not yet answered the weekly-digest question. */
  digest_choice_pending?: boolean;
  last_digest_sent: string | null;
}
