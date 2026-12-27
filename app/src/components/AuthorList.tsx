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
type Listed = ListedAuthor | OpenAlexCoAuthor;

const isLinked = (a: Listed): a is ListedAuthor => "id" in a;
const nameOf = (a: Listed) => (isLinked(a) ? formatAuthor(a).display : a.display_name);

/**
 * A paper's authors: the byline, linked to their pages, then authors only
 * OpenAlex names, as plain text. Long lists are cut (see CondensedNames).
 */
export default function AuthorList({
  paperId,
  authors,
  total = authors.length,
  others = [],
  othersTotal = others.length,
  primaryAuthorId,
  highlight,
  showAffiliation = false,
  separator = <span className="text-[var(--ink2)]/70">{" · "}</span>,
  linkClassName = "hover:underline",
}: {
  paperId: number;
  authors: ListedAuthor[];
  /** Full author count, when ``authors`` is only part of the list. */
  total?: number;
  /** Authors missing from the byline (the API leaves out those already in it). */
  others?: OpenAlexCoAuthor[];
  othersTotal?: number;
  /** The researcher whose page this is: in bold and never hidden. */
  primaryAuthorId?: number;
  /** Words of the current search: marked, and matching authors stay visible. */
  highlight?: string[];
  showAffiliation?: boolean;
  separator?: ReactNode;
  linkClassName?: string;
}) {
  const items: Listed[] = [...authors, ...others];
  const count = total + othersTotal;
  const long = isLongList(items.length, count);
  const { userId } = useAuth();
  // Asked for only when a list is cut, so ordinary pages send no request.
  const { data: following } = useFollowing(long ? userId : null);

  const keep: number[] = [];
  if (long) {
    const followed = new Set(following?.researcher_ids);
    keep.push(
      ...authors.flatMap((a, i) => (a.id === primaryAuthorId ? [i] : [])),
      ...authors.flatMap((a, i) => (followed.has(a.id) ? [i] : [])).slice(0, MAX_KEPT),
      ...bestMatches(items.map(nameOf), highlight),
    );
  }

  return (
    <CondensedNames
      paperId={paperId}
      items={items}
      total={count}
      keep={keep}
      fromPaper={(paper): Listed[] => [...paper.authors, ...paper.coauthors]}
      separator={separator}
      renderItem={(author, ref) => {
        const name = <Highlight text={nameOf(author)} terms={highlight} />;
        if (!isLinked(author)) {
          return <span ref={ref} tabIndex={ref ? -1 : undefined}>{name}</span>;
        }
        return (
          <span>
            <Link
              ref={ref as Ref<HTMLAnchorElement>}
              href={`/researchers/${author.id}`}
              prefetch={false}
              className={author.id === primaryAuthorId
                ? "text-[var(--ink)] font-semibold hover:underline"
                : linkClassName}
            >
              {name}
            </Link>
            {showAffiliation && author.affiliation && (
              <span className="text-[var(--ink2)]/80">{` (${author.affiliation})`}</span>
            )}
          </span>
        );
      }}
    />
  );
}
