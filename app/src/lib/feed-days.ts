// The feed's day headings. An item's event_date is a plain UTC day
// ("2026-11-24"), so server and browser print the same text in any time zone.
import type { Publication } from "./types";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "2026-11-24" -> "24 Nov 2026"; anything else is returned as it is. */
export function formatDay(day: string): string {
  const [, year, month, date] = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day) ?? [];
  const name = MONTHS[Number(month) - 1];
  return name ? `${Number(date)} ${name} ${year}` : day;
}

export interface FeedDay {
  day: string | null;
  items: Publication[];
}

/**
 * Runs of neighbouring items with the same day. The order is never changed: a
 * search for a name lists that author's papers first, so a day can come twice.
 */
export function groupByDay(items: Publication[]): FeedDay[] {
  const groups: FeedDay[] = [];
  for (const item of items) {
    const day = item.event_date ?? null;
    const last = groups[groups.length - 1];
    if (last && last.day === day) last.items.push(item);
    else groups.push({ day, items: [item] });
  }
  return groups;
}
