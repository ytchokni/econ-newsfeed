"use client";

import Link from "next/link";
import { useResearcher } from "@/lib/api";
import PublicationCardSkeleton from "@/components/PublicationCardSkeleton";
import ErrorMessage from "@/components/ErrorMessage";
import AffiliationLine from "@/components/AffiliationLine";
import ResearcherBio from "@/components/ResearcherBio";
import type { ResearcherDetail } from "@/lib/types";
import FollowButton from "@/components/FollowButton";
import { researcherRemovalMailto } from "@/lib/removal";
import PublicationTabs, { groupPublications } from "./PublicationTabs";

export default function ResearcherDetailContent({
  id,
  initialData,
  contactEmail = null,
  siteUrl = "",
}: {
  id: number;
  initialData?: ResearcherDetail;
  contactEmail?: string | null;
  siteUrl?: string;
}) {
  const { data: researcher, error, isLoading } = useResearcher(id, initialData);

  // Server-rendered pages pass initialData; SWR still reports isLoading while
  // it revalidates, so only show the skeleton when there is nothing to show.
  if (isLoading && !researcher) {
    return (
      <div className="space-y-4">
        <p className="font-sans text-sm text-[var(--text-muted)]">Loading researcher...</p>
        {Array.from({ length: 3 }).map((_, i) => (
          <PublicationCardSkeleton key={i} />
        ))}
      </div>
    );
  }

  if (!researcher) {
    return <ErrorMessage message={error?.message || "Researcher not found."} />;
  }

  const groups = groupPublications(researcher.publications);
  const removalHref =
    researcherRemovalMailto(contactEmail, siteUrl, {
      id,
      firstName: researcher.first_name,
      lastName: researcher.last_name,
      websiteUrl: researcher.website_url,
    }) ?? "/contact#researchers";

  return (
    <div className="max-w-[800px] mx-auto px-6 py-8">
      {/* Breadcrumb */}
      <nav className="font-sans text-sm text-[var(--text-muted)] mb-6 flex items-center gap-1.5">
        <Link href="/researchers" className="hover:text-[var(--link)] transition-colors">
          Researchers
        </Link>
        <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
        </svg>
        <span className="text-[var(--text-primary)] font-medium">
          {researcher.first_name} {researcher.last_name}
        </span>
      </nav>

      {/* Hero card */}
      <div className="rounded-lg bg-[var(--bg-card)] shadow-card p-6 mb-8">
        <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
          <h1 className="font-serif text-2xl font-bold text-[var(--text-primary)]">
            {researcher.first_name} {researcher.last_name}
          </h1>
          <div className="flex items-center gap-3 shrink-0">
            <FollowButton researcherId={id} size="md" />
            {researcher.website_url && (
              <a href={researcher.website_url} target="_blank" rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 font-sans text-sm text-[var(--link)] hover:text-[var(--accent)] transition-colors">
                Personal website
                <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth={2}>
                  <path strokeLinecap="round" strokeLinejoin="round" d="M18 13v6a2 2 0 01-2 2H5a2 2 0 01-2-2V8a2 2 0 012-2h6M15 3h6v6M10 14L21 3" />
                </svg>
              </a>
            )}
          </div>
        </div>
        <AffiliationLine
          position={researcher.position}
          affiliation={researcher.affiliation}
          className="mt-1.5 font-sans text-[var(--text-secondary)]"
        />
        <ResearcherBio
          description={researcher.description}
          source={researcher.description_source}
          sourceUrl={researcher.description_source_url}
          websiteUrl={researcher.website_url}
        />
        {researcher.fields && researcher.fields.length > 0 && (
          <div className="mt-4 flex flex-wrap gap-2">
            {researcher.fields.map((field) => (
              <span key={field.id} className="font-sans text-[10px] font-bold uppercase tracking-wider text-[var(--text-muted)] bg-[var(--border-light)] px-2.5 py-1 rounded-full">
                {field.name}
              </span>
            ))}
          </div>
        )}
        {researcher.jel_codes && researcher.jel_codes.length > 0 && (
          <div className="mt-3 flex flex-wrap gap-2">
            {researcher.jel_codes.map((jel) => (
              <span
                key={jel.code}
                className="font-sans text-[10px] font-bold uppercase tracking-wider text-blue-600 bg-blue-50 px-2.5 py-1 rounded-full"
              >
                {jel.code} — {jel.name}
              </span>
            ))}
          </div>
        )}
        <p className="mt-5 pt-4 border-t border-[var(--border-light)] font-sans text-xs text-[var(--text-muted)]">
          Are you this researcher?{" "}
          <a href={removalHref} className="text-[var(--link)] hover:underline">
            Request removal
          </a>
        </p>
      </div>

      <PublicationTabs researcherId={id} groups={groups} />
    </div>
  );
}
