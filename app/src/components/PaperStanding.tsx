import { statusPillConfig } from "@/lib/publication-utils";
import type { PublicationStatus } from "@/lib/types";

/** Shared look of a paper's title in every list of papers. */
export const PAPER_TITLE_CLASS =
  "m-0 font-sans text-[17px] font-semibold leading-[1.35] tracking-[-0.005em] text-[var(--ink)] max-w-[68ch]";

export function StatusPill({ status }: { status: PublicationStatus }) {
  const pill = statusPillConfig[status];
  if (!pill) return null;
  return (
    <span
      className="shrink-0 text-[10px] font-bold tracking-[0.08em] uppercase rounded-sm px-[7px] py-[2px] whitespace-nowrap"
      style={{ color: pill.text, background: pill.bg, border: `1px solid ${pill.border}` }}
    >
      {pill.label}
    </span>
  );
}

// At these stages the year is the paper's own, usually the draft's: "2024
// paper", so that it doesn't read as the year of the acceptance or the R&R.
const YEAR_OF_DRAFT: ReadonlySet<PublicationStatus> = new Set([
  "accepted",
  "revise_and_resubmit",
  "reject_and_resubmit",
]);

/**
 * Where a paper stands: its status, journal and year, on one line under the
 * title. In the feed the journal is a button that filters to that journal.
 */
export default function PaperStanding({
  status,
  venue,
  year,
  onJournalClick,
  className = "mt-1.5",
}: {
  status: PublicationStatus | null | undefined;
  venue: string | null | undefined;
  year: string | null | undefined;
  onJournalClick?: (venue: string) => void;
  className?: string;
}) {
  const journal = venue?.trim();
  if (!status && !journal && !year) return null;
  const ofDraft = status != null && YEAR_OF_DRAFT.has(status);
  // Kept with the journal's last word, so that a wrapped line never starts with it.
  const separator = year ? "," : null;
  const journalClass = "font-serif italic text-[17px] text-[var(--ink)]";
  return (
    <div className={`${className} flex flex-wrap items-center gap-x-2.5 gap-y-1`}>
      {status && <StatusPill status={status} />}
      {(journal || year) && (
        <p className="m-0 leading-snug text-[15px] text-[var(--ink2)]">
          {journal && (onJournalClick ? (
            <button
              type="button"
              onClick={() => onJournalClick(journal)}
              title={`Show only updates in ${journal}`}
              aria-label={`Show only updates in ${journal}`}
              className="group inline bg-transparent border-none p-0 m-0 text-left text-inherit cursor-pointer focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
            >
              {/* The font sits here: globals.css sets one on every button. */}
              <span className={`${journalClass} underline decoration-dotted decoration-[var(--line2)] underline-offset-[3px] group-hover:text-[var(--accent)] group-hover:decoration-[var(--accent)] transition-colors`}>
                {journal}
              </span>
              {separator}
            </button>
          ) : (
            <>
              <span className={journalClass}>{journal}</span>
              {separator}
            </>
          ))}
          {journal && year && " "}
          {year && (
            <span className="tabular-nums whitespace-nowrap">{ofDraft ? `${year} paper` : year}</span>
          )}
        </p>
      )}
    </div>
  );
}
