import type { Publication } from "./types";

/** The same address written differently: http/https, dx.doi.org, a final slash. */
function urlKey(url: string): string {
  return url
    .trim()
    .replace(/^https?:\/\//i, "")
    .replace(/^(dx\.|www\.)/i, "")
    .replace(/\/+$/, "")
    .toLowerCase();
}

/** A paper's outside links, each address once: the draft, the DOI, then the others. */
export function paperLinks(
  p: Pick<Publication, "draft_available" | "draft_url" | "doi" | "links">,
): { label: string; url: string }[] {
  const named = [
    ...(p.doi ? [{ label: "DOI", url: `https://doi.org/${p.doi}` }] : []),
    ...(p.links ?? []).map((l) => ({ label: l.link_type?.toUpperCase() || "LINK", url: l.url })),
  ];
  const seen = new Set<string>();
  const unique = named.filter(({ url }) => {
    const key = urlKey(url);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  // The draft is often one of the links above, which say better what it is.
  return p.draft_available && p.draft_url && !seen.has(urlKey(p.draft_url))
    ? [{ label: "DRAFT", url: p.draft_url }, ...unique]
    : unique;
}
