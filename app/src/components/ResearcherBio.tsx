import type { DescriptionSource } from "@/lib/types";

/**
 * A researcher's bio, labelled by where it comes from: a passage quoted word
 * for word from their own homepage, or a summary an AI model wrote from it.
 * A bio without a known source is treated as AI-written, never as a quote.
 */
export default function ResearcherBio({
  description,
  source,
  sourceUrl,
  websiteUrl,
}: {
  description: string | null;
  source?: DescriptionSource | null;
  sourceUrl?: string | null;
  websiteUrl?: string | null;
}) {
  const text = description?.trim();
  if (!text) return null;

  if (source === "homepage_quote") {
    const href = sourceUrl || websiteUrl;
    // Quotes over 150 words are cut mid-sentence and end in "…".
    const shortened = text.endsWith("…") ? " (shortened)" : "";
    return (
      <figure className="mt-3" data-bio-source="homepage_quote">
        <blockquote className="border-l-2 border-[var(--border)] pl-3 font-serif text-sm italic text-[var(--text-secondary)] leading-relaxed">
          “{text}”
        </blockquote>
        <figcaption className="mt-1.5 pl-3 font-sans text-xs text-[var(--text-muted)]">
          {href ? (
            <>
              Quoted from{" "}
              <a href={href} target="_blank" rel="noopener noreferrer" className="text-[var(--link)] hover:underline">
                their homepage
              </a>
              {shortened}
            </>
          ) : (
            `Quoted from their homepage${shortened}`
          )}
        </figcaption>
      </figure>
    );
  }

  return (
    <div className="mt-3" data-bio-source="ai_summary">
      <p className="font-serif text-sm text-[var(--text-secondary)] leading-relaxed">{text}</p>
      <p className="mt-1.5 font-sans text-xs text-[var(--text-muted)]">
        <span className="font-semibold uppercase tracking-wider text-[10px] border border-[var(--border)] rounded px-1.5 py-0.5 mr-1.5">
          AI-generated
        </span>
        Summary written by an AI model from{" "}
        {websiteUrl ? (
          <a href={websiteUrl} target="_blank" rel="noopener noreferrer" className="text-[var(--link)] hover:underline">
            their homepage
          </a>
        ) : (
          "their homepage"
        )}
        ; it may contain errors.
      </p>
    </div>
  );
}
