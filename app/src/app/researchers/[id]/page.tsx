import { cache } from "react";
import { notFound } from "next/navigation";
import type { Metadata } from "next";
import ResearcherDetailContent from "./ResearcherDetailContent";
import JsonLd from "@/components/JsonLd";
import type { ResearcherDetail } from "@/lib/types";
import { fetchBackend } from "@/lib/server-api";
import { getCanonicalOrigin, researcherJsonLd, researcherMetadata } from "@/lib/seo";
import { getContactEmail } from "@/lib/site-info";

/**
 * Rendered on first request and then served from Vercel's cache (ISR) for
 * everyone, refreshed in the background at most every REVALIDATE_SECONDS.
 * Nothing here may depend on the visitor: signed-in state and follow buttons
 * live in client components. Keep REVALIDATE_SECONDS a literal: Next reads
 * `revalidate` statically.
 */
export const revalidate = 86400; // 24 hours
export const dynamicParams = true;
export function generateStaticParams(): { id: string }[] {
  return []; // none at build time: each page is cached on its first visit
}
const REVALIDATE_SECONDS = 86400;

// 404 from the backend -> null (a real 404 page, cached like any other);
// other failures throw, are not cached, and tell crawlers to retry.
const fetchResearcher = cache((id: number) =>
  fetchBackend<ResearcherDetail>(`/api/researchers/${id}`, REVALIDATE_SECONDS),
);

function parseId(id: string): number | null {
  return /^[1-9]\d{0,9}$/.test(id) ? Number(id) : null;
}

export async function generateMetadata({
  params,
}: {
  params: Promise<{ id: string }>;
}): Promise<Metadata> {
  const numId = parseId((await params).id);
  if (numId === null) return {};
  const researcher = await fetchResearcher(numId);
  if (!researcher) return {};
  return researcherMetadata(researcher);
}

export default async function ResearcherDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const numId = parseId((await params).id);
  if (numId === null) {
    notFound();
  }

  const researcher = await fetchResearcher(numId);
  if (!researcher) {
    notFound();
  }

  return (
    <>
      <JsonLd data={researcherJsonLd(researcher)} />
      <ResearcherDetailContent
        id={numId}
        initialData={researcher}
        contactEmail={getContactEmail()}
        siteUrl={getCanonicalOrigin()}
      />
    </>
  );
}
