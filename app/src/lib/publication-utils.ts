import type { PublicationStatus } from "./types";

export interface StatusStyle {
  label: string;
  className: string;
  text: string;
  bg: string;
  border: string;
}

export const statusPillConfig: Record<PublicationStatus, StatusStyle> = {
  work_in_progress: {
    label: "Work in Progress",
    className: "bg-[#F0EAF6] text-[#6A4E86] border border-[#DECFE9]",
    text: "#6A4E86", bg: "#F0EAF6", border: "#DECFE9",
  },
  working_paper: {
    label: "Working Paper",
    className: "bg-[#E5EEF3] text-[#2F5E78] border border-[#C6DCE6]",
    text: "#2F5E78", bg: "#E5EEF3", border: "#C6DCE6",
  },
  revise_and_resubmit: {
    label: "Revise & Resubmit",
    className: "bg-[#F6EFD6] text-[#8A6A12] border border-[#E8DCAE]",
    text: "#8A6A12", bg: "#F6EFD6", border: "#E8DCAE",
  },
  reject_and_resubmit: {
    label: "Reject & Resubmit",
    className: "bg-rose-100 text-rose-700 border border-rose-200",
    text: "#be123c", bg: "#ffe4e6", border: "#fecdd3",
  },
  accepted: {
    label: "Accepted",
    className: "bg-[#E4EFE8] text-[#2F6B45] border border-[#C7E0CF]",
    text: "#2F6B45", bg: "#E4EFE8", border: "#C7E0CF",
  },
  published: {
    label: "Published",
    className: "bg-[#2F6B45] text-white border border-[#2F6B45]",
    text: "#FFFFFF", bg: "#2F6B45", border: "#2F6B45",
  },
};

export function chipForStatus(label: string): { text: string; bg: string; border: string } {
  const map: Record<string, { text: string; bg: string; border: string }> = {
    "Work in Progress": statusPillConfig.work_in_progress,
    "Working Paper": statusPillConfig.working_paper,
    "Revise & Resubmit": statusPillConfig.revise_and_resubmit,
    "Reject & Resubmit": statusPillConfig.reject_and_resubmit,
    "Accepted": statusPillConfig.accepted,
    "Published": { text: "#2F6B45", bg: "#E4EFE8", border: "#C7E0CF" },
  };
  return map[label] || { text: "var(--ink2)", bg: "transparent", border: "var(--line2)" };
}

/**
 * Some scraped records store the surname inside first_name as well
 * ("Markus Goldstein" + "Goldstein"). Drop the repeated surname for display.
 */
export function displayFirstName(firstName: string | null | undefined, lastName: string | null | undefined): string {
  const first = (firstName ?? "").trim();
  const last = (lastName ?? "").trim();
  if (!first || !last) return first;
  const suffix = ` ${last}`;
  if (first.length > suffix.length && first.toLowerCase().endsWith(suffix.toLowerCase())) {
    return first.slice(0, -suffix.length).trim();
  }
  return first;
}

export function formatName(firstName: string | null | undefined, lastName: string | null | undefined): string {
  return [displayFirstName(firstName, lastName), (lastName ?? "").trim()].filter(Boolean).join(" ");
}

function normalizeName(value: string): string {
  return value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().replace(/[^a-z\s-]/g, "").trim();
}

function surnameKey(fullName: string): string {
  const parts = normalizeName(fullName).split(/\s+/).filter(Boolean);
  return parts[parts.length - 1] ?? "";
}

/** OpenAlex co-authors who are not already in the scraped author list. */
export function extraCoauthors(
  authors: { last_name: string }[],
  coauthors: { display_name: string }[],
): string[] {
  const known = new Set(authors.map((a) => surnameKey(a.last_name)).filter(Boolean));
  const seen = new Set<string>();
  const extras: string[] = [];
  for (const ca of coauthors) {
    const key = surnameKey(ca.display_name);
    if (!key || known.has(key) || seen.has(key)) continue;
    seen.add(key);
    extras.push(ca.display_name);
  }
  return extras;
}

export interface CardLink {
  url: string;
  label: string;
}

const LINK_LABELS: Record<string, string> = {
  pdf: "PDF",
  ssrn: "SSRN",
  nber: "NBER",
  arxiv: "arXiv",
  doi: "DOI",
  journal: "Journal",
  drive: "PDF",
  dropbox: "PDF",
  repository: "Repository",
  other: "Link",
};

function urlKey(url: string): string {
  try {
    const u = new URL(url);
    return `${u.hostname.replace(/^www\./, "")}${u.pathname.replace(/\/+$/, "")}${u.search}`.toLowerCase();
  } catch {
    return url.trim().toLowerCase();
  }
}

/**
 * One deduplicated list of outbound links for a paper: draft, DOI, then
 * extracted links. Labels describe the source, numbered when repeated.
 */
export function buildPaperLinks(publication: {
  draft_url: string | null;
  draft_available: boolean;
  doi: string | null;
  links?: { url: string; link_type: string | null }[] | null;
}): CardLink[] {
  const raw: { url: string; label: string }[] = [];
  if (publication.draft_available && publication.draft_url) {
    raw.push({ url: publication.draft_url, label: "Draft" });
  }
  if (publication.doi) {
    raw.push({ url: `https://doi.org/${publication.doi}`, label: "DOI" });
  }
  for (const link of publication.links ?? []) {
    raw.push({ url: link.url, label: LINK_LABELS[link.link_type ?? "other"] ?? "Link" });
  }

  const seenUrls = new Set<string>();
  const labelCounts = new Map<string, number>();
  const result: CardLink[] = [];
  for (const item of raw) {
    const safe = safeHttpUrl(item.url);
    if (!safe) continue;
    const key = urlKey(safe);
    if (seenUrls.has(key)) continue;
    seenUrls.add(key);
    const n = (labelCounts.get(item.label) ?? 0) + 1;
    labelCounts.set(item.label, n);
    result.push({ url: safe, label: n > 1 ? `${item.label} ${n}` : item.label });
  }
  return result;
}

export function formatAuthor(author: { id: number; first_name: string; last_name: string; affiliation?: string | null }) {
  const name = formatName(author.first_name, author.last_name) || author.last_name;
  return { display: name, affiliation: author.affiliation ?? null, id: author.id };
}

export function safeHttpUrl(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

export function formatDate(iso: string): string {
  const d = new Date(iso);
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const target = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const diffDays = Math.round((today.getTime() - target.getTime()) / (1000 * 60 * 60 * 24));

  if (diffDays === 0) return "Today";
  if (diffDays === 1) return "Yesterday";

  return d.toLocaleDateString("en-GB", {
    weekday: "long",
    day: "numeric",
    month: "long",
  });
}
