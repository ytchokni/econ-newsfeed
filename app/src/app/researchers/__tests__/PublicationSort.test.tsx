import { fireEvent, render, screen, within } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import PublicationTabs, { groupPublications, sortPublications } from "../[id]/PublicationTabs";
import type { Publication } from "@/lib/types";

const pub = (id: number, title: string, year: string | null, journal_rank: number | null, over: Partial<Publication> = {}): Publication => ({
  id, title, year, journal_rank, authors: [{ id: 1, first_name: "Ann", last_name: "Roe", affiliation: null }],
  venue: null, source_url: null, status: "published", abstract: null, draft_url: null,
  draft_url_status: "unchecked", draft_available: false, doi: null, coauthors: [], links: [], ...over,
});

const papers = [
  pub(1, "Nature 2026", "2026", null),
  pub(2, "QJE undated", null, 3),
  pub(3, "QJE 2019", "2019", 3),
  pub(4, "QJE 2024", "2024", 3),
  pub(5, "Econometrica 2001", "2001", 1),
  pub(6, "Chapter undated", null, null),
];
const titles = (list: Publication[]) => list.map((p) => p.title);
const shown = () =>
  within(screen.getByRole("tabpanel", { name: /Publications/ })).getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
const BY_RANK = ["Econometrica 2001", "QJE 2024", "QJE 2019", "QJE undated", "Nature 2026", "Chapter undated"];
const BY_YEAR = ["Nature 2026", "QJE 2024", "QJE 2019", "Econometrica 2001", "Chapter undated", "QJE undated"];

beforeEach(() => window.history.replaceState(null, "", "/researchers/1"));

it("orders by rank (then newest) or by year, undated papers last", () => {
  expect(titles(sortPublications(papers, "rank"))).toEqual(BY_RANK);
  expect(titles(sortPublications(papers, "year"))).toEqual(BY_YEAR);
  expect(titles(papers)[0]).toBe("Nature 2026"); // the input is left alone
});

it("orders working papers and early-stage work by year, whatever their journal", () => {
  const groups = groupPublications([
    pub(1, "R&R", "2020", 1, { status: "revise_and_resubmit" }),
    pub(2, "WP", "2025", null, { status: "working_paper" }),
    pub(3, "Old idea", null, null, { status: "work_in_progress" }),
    pub(4, "New idea", "2026", null, { status: "work_in_progress" }),
  ]);
  expect(titles(groups[0].publications)).toEqual(["WP", "R&R"]);
  expect(titles(groups[2].publications)).toEqual(["New idea", "Old idea"]);
});

it("starts by journal rank and keeps the choice in the URL", () => {
  window.history.replaceState(null, "", "/researchers/1?tab=publications");
  render(<PublicationTabs researcherId={1} groups={groupPublications(papers)} />);
  const group = screen.getByRole("group", { name: "Sort by" });
  const rank = within(group).getByRole("button", { name: "Journal rank" });
  const year = within(group).getByRole("button", { name: "Year" });
  expect(rank).toHaveAttribute("aria-pressed", "true");
  expect(shown()).toEqual(BY_RANK);

  fireEvent.click(year);
  expect(shown()).toEqual(BY_YEAR);
  expect(year).toHaveAttribute("aria-pressed", "true");
  expect(window.location.search).toBe("?tab=publications&sort=year");

  fireEvent.click(rank);
  expect(shown()).toEqual(BY_RANK);
  expect(window.location.search).toBe("?tab=publications");
});

it("opens a shared link in its order; the cached HTML has the default", () => {
  window.history.replaceState(null, "", "/researchers/1?sort=year");
  const ui = <PublicationTabs researcherId={1} groups={groupPublications(papers)} />;
  const html = renderToString(ui);
  expect(html.indexOf("Econometrica 2001")).toBeLessThan(html.indexOf("Nature 2026"));
  render(ui);
  expect(shown()).toEqual(BY_YEAR);
});

it("ignores an unknown order", () => {
  window.history.replaceState(null, "", "/researchers/1?sort=discovered");
  render(<PublicationTabs researcherId={1} groups={groupPublications(papers)} />);
  expect(shown()).toEqual(BY_RANK);
});

it("has no control where both orders are the same", () => {
  render(<PublicationTabs researcherId={1} groups={groupPublications([papers[0], papers[5]])} />);
  expect(screen.queryByRole("group", { name: "Sort by" })).toBeNull();
});
