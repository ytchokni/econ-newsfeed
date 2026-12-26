"use client";

import { Fragment, useEffect, useRef, useState, type ReactNode, type Ref } from "react";
import Link from "next/link";
import { useAuth } from "@/lib/auth";
import { useAllAuthors, useFollowing } from "@/lib/api";
import { MAX_KEPT, bestMatches, isLongList, shownIndexes } from "@/lib/author-list";
import { formatAuthor } from "@/lib/publication-utils";
import type { OpenAlexCoAuthor, PublicationDetail } from "@/lib/types";
import Highlight from "./Highlight";

interface CondensedProps<T> {
  paperId: number;
  /** The names we have; the API may have sent only part of a very long list. */
  items: T[];
  /** Length of the full list. */
  total: number;
  /** Positions in ``items`` to show even when the list is cut. */
  keep: number[];
  /** The full list, taken from the paper's own endpoint when ``items`` is a part. */
  fromPaper: (paper: PublicationDetail) => T[];
  separator: ReactNode;
  /** ``ref`` goes on the element that takes focus when the list opens. */
  renderItem: (item: T, ref?: Ref<HTMLElement>) => ReactNode;
}

/**
 * A list of names cut to the first few with "and 915 more", which opens the
 * rest in place, as arXiv and PubMed do. Short lists render in full, no button.
 */
function CondensedNames<T>({ paperId, items, total, keep, fromPaper, separator, renderItem }: CondensedProps<T>) {
  const [expanded, setExpanded] = useState(false);
  const partial = items.length < total;
  const { data: paper, error, mutate } = useAllAuthors(expanded && partial ? paperId : null);
  const all = partial ? paper && fromPaper(paper) : items;
  const open = expanded && all !== undefined;
  const loading = expanded && !open && !error;

  const shown = shownIndexes(items.length, total, keep);
  // Where the hidden names begin: reading continues there once they show.
  const firstHidden = shown.findIndex((index, i) => index !== i);
  const firstRevealed = firstHidden === -1 ? shown.length : firstHidden;

  const buttonRef = useRef<HTMLButtonElement>(null);
  const revealedRef = useRef<HTMLElement>(null);
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open === wasOpen.current) return;
    wasOpen.current = open;
    // The button moves to the end of the list when it opens, so keyboard and
    // screen-reader users go to the first new name, and back to it on closing.
    if (open) revealedRef.current?.focus({ preventScroll: true });
    else {
      buttonRef.current?.focus({ preventScroll: true });
      buttonRef.current?.scrollIntoView?.({ block: "nearest" });
    }
  }, [open]);

  const indexes = open ? all.map((_, i) => i) : shown;
  const source = open ? all : items;
  const hidden = total - shown.length;

  return (
    <>
      {indexes.map((index, i) => (
        <Fragment key={index}>
          {i > 0 && separator}
          {index > (i > 0 ? indexes[i - 1] + 1 : 0) && <>…{separator}</>}
          {renderItem(source[index], open && index === firstRevealed ? revealedRef : undefined)}
        </Fragment>
      ))}
      {hidden > 0 && (
        <>
          {" "}
          <button
            ref={buttonRef}
            type="button"
            aria-expanded={open}
            aria-busy={loading || undefined}
            onClick={() => {
              if (expanded && error) void mutate();
              else setExpanded(!expanded);
            }}
            className="inline bg-transparent border-none p-0 m-0 text-left font-medium text-[var(--link)] cursor-pointer hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
          >
            {open ? "show fewer" : loading ? "loading" : `and ${hidden} more`}
            <span className="sr-only">{hidden === 1 && !open ? " author" : " authors"}</span>
          </button>
          {error && !open && (
            <span role="alert" className="text-[var(--muted)]"> (could not load them, please try again)</span>
          )}
        </>
      )}
    </>
  );
}

type ListedAuthor = { id: number; first_name: string; last_name: string; affiliation?: string | null };

/** A paper's authors, linked to their pages; long lists are cut (see CondensedNames). */
export default function AuthorList({
  paperId,
  authors,
  total = authors.length,
  primaryAuthorId,
  highlight,
  showAffiliation = false,
  separator = <span className="text-[var(--muted)]">{" · "}</span>,
  linkClassName = "hover:underline",
}: {
  paperId: number;
  authors: ListedAuthor[];
  /** Full author count, when ``authors`` is only part of the list. */
  total?: number;
  /** The researcher whose page this is: in bold and never hidden. */
  primaryAuthorId?: number;
  /** Words of the current search: marked, and matching authors stay visible. */
  highlight?: string[];
  showAffiliation?: boolean;
  separator?: ReactNode;
  linkClassName?: string;
}) {
  const long = isLongList(authors.length, total);
  const { userId } = useAuth();
  // Asked for only when a list is cut, so ordinary pages send no request.
  const { data: following } = useFollowing(long ? userId : null);

  const keep: number[] = [];
  if (long) {
    const followed = new Set(following?.researcher_ids);
    keep.push(
      ...authors.flatMap((a, i) => (a.id === primaryAuthorId ? [i] : [])),
      ...authors.flatMap((a, i) => (followed.has(a.id) ? [i] : [])).slice(0, MAX_KEPT),
      ...bestMatches(authors.map((a) => formatAuthor(a).display), highlight),
    );
  }

  return (
    <CondensedNames
      paperId={paperId}
      items={authors}
      total={total}
      keep={keep}
      fromPaper={(paper): ListedAuthor[] => paper.authors}
      separator={separator}
      renderItem={(author, ref) => {
        const { display, affiliation, id } = formatAuthor(author);
        return (
          <span>
            <Link
              ref={ref as Ref<HTMLAnchorElement>}
              href={`/researchers/${id}`}
              prefetch={false}
              className={id === primaryAuthorId
                ? "text-[var(--ink)] font-semibold hover:underline"
                : linkClassName}
            >
              <Highlight text={display} terms={highlight} />
            </Link>
            {showAffiliation && affiliation && (
              <span className="text-[var(--muted)]">{` (${affiliation})`}</span>
            )}
          </span>
        );
      }}
    />
  );
}

/** The OpenAlex author names of a paper, as plain text; long lists are cut the same way. */
export function CoauthorNames({
  paperId,
  coauthors,
  total = coauthors.length,
  highlight,
}: {
  paperId: number;
  coauthors: OpenAlexCoAuthor[];
  total?: number;
  highlight?: string[];
}) {
  const names = coauthors.map((ca) => ca.display_name);
  if (!isLongList(names.length, total)) {
    return <Highlight text={names.join(", ")} terms={highlight} />;
  }
  return (
    <CondensedNames
      paperId={paperId}
      items={names}
      total={total}
      keep={bestMatches(names, highlight)}
      fromPaper={(paper) => paper.coauthors.map((ca) => ca.display_name)}
      separator=", "
      renderItem={(name, ref) => (
        <span ref={ref} tabIndex={ref ? -1 : undefined}>
          <Highlight text={name} terms={highlight} />
        </span>
      )}
    />
  );
}
