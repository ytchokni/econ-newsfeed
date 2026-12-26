import { formatDay, groupByDay } from "../feed-days";
import type { Publication } from "../types";

const item = (id: number, event_date?: string | null) => ({ id, event_date }) as Publication;

it("prints a UTC day the same in every time zone", () => {
  expect(formatDay("2026-11-24")).toBe("24 Nov 2026");
  expect(formatDay("2026-09-01")).toBe("1 Sep 2026");
  expect(formatDay("soon")).toBe("soon");
});

it("groups neighbours only, so the feed's order never changes", () => {
  const groups = groupByDay([
    item(1, "2026-11-24"), item(2, "2026-11-24"), item(3, "2026-10-02"), item(4, "2026-11-24"), item(5),
  ]);
  expect(groups.map((g) => [g.day, g.items.map((i) => i.id)])).toEqual([
    ["2026-11-24", [1, 2]], ["2026-10-02", [3]], ["2026-11-24", [4]], [null, [5]],
  ]);
});
