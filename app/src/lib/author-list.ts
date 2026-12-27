// Which names of a long author list are shown before "and 915 more".
import { highlightParts } from "./highlight";

/** Lists up to this long are shown in full, so ordinary papers never change. */
export const FULL_LIST_MAX = 10;
/** Names a longer list starts with. */
export const LEADING_NAMES = 5;
/** Search matches (and followed authors) kept visible in one long list. */
export const MAX_KEPT = 3;

/** ``total`` is the full count when the API sent only part of the list. */
export function isLongList(length: number, total = length): boolean {
  return Math.max(length, total) > FULL_LIST_MAX;
}

/**
 * Positions of the names to show: the first few, plus ``keep`` (the page's
 * researcher, followed authors, search matches) wherever they are. A single
 * name left over is shown too: "and 1 more" takes as much room.
 */
export function shownIndexes(length: number, total: number, keep: Iterable<number>): number[] {
  if (!isLongList(length, total)) return Array.from({ length }, (_, i) => i);
  const shown = new Set(keep);
  for (let i = 0; i < Math.min(LEADING_NAMES, length); i++) shown.add(i);
  if (length === total && shown.size >= length - 1) return Array.from({ length }, (_, i) => i);
  return [...shown].sort((a, b) => a - b);
}

/** Positions of the names that match the search best: most words first, then list order. */
export function bestMatches(names: string[], terms: string[] | undefined): number[] {
  if (!terms || terms.length === 0) return [];
  return names
    .map((name, i) => ({
      i,
      words: terms.filter((t) => highlightParts(name, [t]).some((p) => p.match)).length,
    }))
    .filter((m) => m.words > 0)
    .sort((a, b) => b.words - a.words || a.i - b.i)
    .slice(0, MAX_KEPT)
    .map((m) => m.i);
}

/** Names as plain text, e.g. "Doe, Roe, Poe, Lee, Kim and 915 more". */
export function namesText(names: string[]): string {
  if (!isLongList(names.length)) return names.join(", ");
  return `${names.slice(0, LEADING_NAMES).join(", ")} and ${names.length - LEADING_NAMES} more`;
}
