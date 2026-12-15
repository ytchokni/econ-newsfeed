import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { SWRConfig } from "swr";
import { renderToString } from "react-dom/server";
import ResearcherDetailContent from "../../researchers/[id]/ResearcherDetailContent";
import PublicationTabs, { groupPublications } from "../../researchers/[id]/PublicationTabs";
import type { Publication, ResearcherDetail } from "@/lib/types";

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn(), back: jest.fn() }),
}));

const researcher: ResearcherDetail = {
  id: 1,
  first_name: "Max Friedrich",
  last_name: "Steinhardt",
  position: "Professor",
  affiliation: "Freie Universität Berlin",
  description: null,
  urls: [],
  website_url: null,
  publication_count: 2,
  fields: [],
  jel_codes: [],
  publications: [
    {
      id: 1,
      title: "Immigration and Wages",
      authors: [{ id: 1, first_name: "Max Friedrich", last_name: "Steinhardt", affiliation: "Freie Universität Berlin" }],
      year: "2024",
      venue: "JLE",
      source_url: null,
      discovered_at: "2026-03-15T14:30:00Z",
      status: null,
      abstract: null,
      draft_url: null,
      draft_url_status: "unchecked" as const,
      draft_available: false,
      doi: null,
      coauthors: [],
      links: [],
    },
    {
      id: 2,
      title: "Trade Shocks",
      authors: [
        { id: 1, first_name: "Max Friedrich", last_name: "Steinhardt", affiliation: "Freie Universität Berlin" },
        { id: 2, first_name: "Jane", last_name: "Doe", affiliation: null },
      ],
      year: "2025",
      venue: "WP",
      source_url: null,
      discovered_at: "2026-03-14T10:00:00Z",
      status: null,
      abstract: null,
      draft_url: null,
      draft_url_status: "unchecked" as const,
      draft_available: false,
      doi: null,
      coauthors: [],
      links: [],
    },
  ],
};

function renderWithSWR(ui: React.ReactElement) {
  return render(
    <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
      {ui}
    </SWRConfig>
  );
}

beforeEach(() => {
  jest.resetAllMocks();
  global.fetch = jest.fn();
  window.history.replaceState(null, "", "/researchers/1");
});

describe("ResearcherDetailContent", () => {
  it("renders researcher profile and publications", async () => {
    (global.fetch as jest.Mock).mockResolvedValueOnce({
      ok: true,
      json: async () => researcher,
    });

    renderWithSWR(<ResearcherDetailContent id={1} />);

    await waitFor(() => {
      expect(
        screen.getByRole("heading", { level: 1, name: "Max Friedrich Steinhardt" })
      ).toBeInTheDocument();
    });

    expect(screen.getByText(/Professor/)).toBeInTheDocument();
    expect(screen.getAllByText(/Freie Universität Berlin/).length).toBeGreaterThan(0);
    expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    expect(screen.getByText("Trade Shocks")).toBeInTheDocument();
  });

  it("offers a prefilled removal request to the researcher", async () => {
    (global.fetch as jest.Mock).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ ...researcher, website_url: "https://steinhardt.example/" }),
    });

    renderWithSWR(
      <ResearcherDetailContent id={1} contactEmail="owner@example.test" siteUrl="https://site.example" />,
    );

    const link = await screen.findByRole("link", { name: "Request removal" });
    const href = link.getAttribute("href")!;
    expect(href.startsWith("mailto:owner@example.test?subject=")).toBe(true);
    const params = new URLSearchParams(href.split("?")[1]);
    expect(params.get("subject")).toBe("Removal request: Max Friedrich Steinhardt (researcher #1)");
    expect(params.get("body")).toContain("Researcher ID: 1");
    expect(params.get("body")).toContain("Profile: https://site.example/researchers/1");
    expect(params.get("body")).toContain("Website: https://steinhardt.example/");
  });

  it("links removal to the contact page when no address is configured", async () => {
    (global.fetch as jest.Mock).mockResolvedValueOnce({ ok: true, json: async () => researcher });
    renderWithSWR(<ResearcherDetailContent id={1} />);
    expect(await screen.findByRole("link", { name: "Request removal" })).toHaveAttribute(
      "href",
      "/contact#researchers",
    );
  });

  it("shows loading state", () => {
    (global.fetch as jest.Mock).mockReturnValueOnce(new Promise(() => {}));

    renderWithSWR(<ResearcherDetailContent id={1} />);
    expect(screen.getByText(/Loading/i)).toBeInTheDocument();
  });

  it("renders server-provided data immediately while SWR revalidates", () => {
    // The page passes initialData from the server; crawlers must get the
    // profile in the HTML, not the loading skeleton.
    (global.fetch as jest.Mock).mockReturnValueOnce(new Promise(() => {}));

    renderWithSWR(<ResearcherDetailContent id={1} initialData={researcher} />);
    expect(
      screen.getByRole("heading", { level: 1, name: "Max Friedrich Steinhardt" })
    ).toBeInTheDocument();
    expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    expect(screen.queryByText(/Loading researcher/i)).not.toBeInTheDocument();
  });

  it("shows server-provided data without fetching it again", async () => {
    (global.fetch as jest.Mock).mockRejectedValue(new Error("rate limited"));

    renderWithSWR(<ResearcherDetailContent id={1} initialData={researcher} />);
    expect(
      screen.getByRole("heading", { level: 1, name: "Max Friedrich Steinhardt" })
    ).toBeInTheDocument();
    // A refetch would be a Vercel function call per page view (and on every tab focus).
    await new Promise((r) => setTimeout(r, 50));
    window.dispatchEvent(new Event("focus"));
    await new Promise((r) => setTimeout(r, 50));
    const researcherCalls = (global.fetch as jest.Mock).mock.calls.filter(([url]: [string]) =>
      url.includes("/api/researchers/1"),
    );
    expect(researcherCalls).toEqual([]);
    expect(screen.queryByText(/rate limited/i)).not.toBeInTheDocument();
  });

  it("shows placeholder when affiliation is null", async () => {
    const noAffiliation = { ...researcher, position: null, affiliation: null };
    (global.fetch as jest.Mock).mockResolvedValueOnce({
      ok: true,
      json: async () => noAffiliation,
    });

    renderWithSWR(<ResearcherDetailContent id={1} />);

    await waitFor(() => {
      expect(screen.getByText("Affiliation unknown")).toBeInTheDocument();
    });
  });

  it("shows error state", async () => {
    (global.fetch as jest.Mock).mockRejectedValueOnce(
      new Error("Not found")
    );

    renderWithSWR(<ResearcherDetailContent id={999} />);

    await waitFor(() => {
      expect(screen.getByText(/not found/i)).toBeInTheDocument();
    });
  });

  describe("paper tabs", () => {
    const paper = (id: number, title: string, status: Publication["status"]): Publication => ({
      ...researcher.publications[0],
      id,
      title,
      status,
    });
    const tabbed: ResearcherDetail = {
      ...researcher,
      publications: [
        paper(1, "Working One", "working_paper"),
        paper(2, "Revised Two", "revise_and_resubmit"),
        paper(3, "Unknown Three", null),
        paper(4, "Published Four", "published"),
        paper(5, "Published Five", "published"),
      ],
    };

    function renderTabbed(data: ResearcherDetail = tabbed) {
      (global.fetch as jest.Mock).mockReturnValue(new Promise(() => {}));
      return renderWithSWR(<ResearcherDetailContent id={1} initialData={data} />);
    }

    it("shows a tab per non-empty group with counts, Working Papers first", () => {
      renderTabbed();
      const tabs = within(screen.getByRole("tablist")).getAllByRole("tab");
      expect(tabs.map((t) => t.textContent)).toEqual(["Working Papers (3)", "Publications (2)"]);
      // No work in progress, so no Early Stage tab.
      expect(screen.queryByRole("tab", { name: /Early Stage/ })).not.toBeInTheDocument();
      expect(tabs[0]).toHaveAttribute("aria-selected", "true");
      expect(tabs[1]).toHaveAttribute("aria-selected", "false");
      expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", tabs[0].id);
      expect(screen.getByText("Working One")).toBeVisible();
    });

    it("keeps every paper in the HTML, hiding inactive panels", () => {
      const { container } = renderTabbed();
      expect(container.querySelectorAll('[role="tabpanel"]')).toHaveLength(2);
      expect(screen.getByText("Published Four")).toBeInTheDocument();
      expect(screen.getByText("Published Four")).not.toBeVisible();
    });

    it("switches tabs on click and writes the tab to the URL", () => {
      window.history.replaceState(null, "", "/researchers/1?from=search");
      renderTabbed();
      fireEvent.click(screen.getByRole("tab", { name: "Publications (2)" }));
      expect(screen.getByRole("tab", { name: "Publications (2)" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByText("Published Four")).toBeVisible();
      expect(screen.getByText("Working One")).not.toBeVisible();
      const params = new URLSearchParams(window.location.search);
      expect(params.get("tab")).toBe("publications");
      expect(params.get("from")).toBe("search");
      expect(window.location.pathname).toBe("/researchers/1");
    });

    it("opens the tab named in the URL and follows back/forward", () => {
      window.history.replaceState(null, "", "/researchers/1?tab=publications");
      renderTabbed();
      expect(screen.getByRole("tab", { name: "Publications (2)" })).toHaveAttribute("aria-selected", "true");

      act(() => {
        window.history.replaceState(null, "", "/researchers/1?tab=working-papers");
        window.dispatchEvent(new PopStateEvent("popstate"));
      });
      expect(screen.getByRole("tab", { name: "Working Papers (3)" })).toHaveAttribute("aria-selected", "true");
    });

    it("falls back to the first tab for an unknown or empty tab in the URL", () => {
      window.history.replaceState(null, "", "/researchers/1?tab=early-stage");
      renderTabbed();
      expect(screen.getByRole("tab", { name: "Working Papers (3)" })).toHaveAttribute("aria-selected", "true");
    });

    it("defaults to the first non-empty tab", () => {
      renderTabbed({ ...tabbed, publications: [paper(4, "Published Four", "published"), paper(6, "Idea Six", "work_in_progress")] });
      expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Publications (1)", "Early Stage (1)"]);
      expect(screen.getByRole("tab", { name: "Publications (1)" })).toHaveAttribute("aria-selected", "true");
    });

    it("moves between tabs with arrow, Home and End keys", () => {
      renderTabbed({ ...tabbed, publications: [...tabbed.publications, paper(6, "Idea Six", "work_in_progress")] });
      const [wp, pubs, early] = screen.getAllByRole("tab");
      expect(wp).toHaveAttribute("tabIndex", "0");
      expect(pubs).toHaveAttribute("tabIndex", "-1");
      wp.focus();
      fireEvent.keyDown(wp, { key: "ArrowRight" });
      expect(pubs).toHaveAttribute("aria-selected", "true");
      expect(pubs).toHaveFocus();
      fireEvent.keyDown(pubs, { key: "End" });
      expect(early).toHaveAttribute("aria-selected", "true");
      expect(early).toHaveFocus();
      fireEvent.keyDown(early, { key: "ArrowRight" });
      expect(wp).toHaveFocus();
      fireEvent.keyDown(wp, { key: "ArrowLeft" });
      expect(early).toHaveFocus();
      fireEvent.keyDown(early, { key: "Home" });
      expect(wp).toHaveAttribute("aria-selected", "true");
      expect(new URLSearchParams(window.location.search).get("tab")).toBe("working-papers");
    });

    it("server-renders every paper, with the default tab selected", () => {
      // The page is ISR-cached and rendered without the request: crawlers get
      // all papers whatever ?tab= says.
      window.history.replaceState(null, "", "/researchers/1?tab=publications");
      const html = renderToString(
        <PublicationTabs researcherId={1} groups={groupPublications(tabbed.publications)} />,
      );
      for (const title of ["Working One", "Revised Two", "Unknown Three", "Published Four", "Published Five"]) {
        expect(html).toContain(title);
      }
      expect(html).toMatch(/id="papers-tab-working-papers"[^>]*aria-selected="true"/);
      expect(html).toMatch(/id="papers-panel-publications"[^>]*hidden/);
    });

    it("does not scroll the page on load or when switching tabs", () => {
      const scrollIntoView = jest.fn();
      Element.prototype.scrollIntoView = scrollIntoView;
      const scrollTo = jest.spyOn(window, "scrollTo").mockImplementation(() => {});
      try {
        window.history.replaceState(null, "", "/researchers/1?tab=publications");
        renderTabbed();
        fireEvent.click(screen.getByRole("tab", { name: "Working Papers (3)" }));
        expect(scrollIntoView).not.toHaveBeenCalled();
        expect(scrollTo).not.toHaveBeenCalled();
      } finally {
        scrollTo.mockRestore();
        delete (Element.prototype as Partial<Element>).scrollIntoView;
      }
    });

    it("gives each panel a heading under the h1", () => {
      renderTabbed();
      const headings = screen.getAllByRole("heading", { level: 2, hidden: true });
      expect(headings.map((h) => h.textContent)).toEqual(
        expect.arrayContaining(["Working Papers", "Publications"]),
      );
    });

    it("shows the empty state and no tabs when there are no papers", () => {
      renderTabbed({ ...tabbed, publications: [] });
      expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
      expect(screen.getByText("No publications found for this researcher.")).toBeInTheDocument();
    });
  });
});
