import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SWRConfig } from "swr";
import NewsfeedContent from "../NewsfeedContent";
import type { PaginatedResponse, Publication } from "@/lib/types";
import { defaultFeedUrl } from "@/lib/feed-params";

import { navigate, setUrl, spyOnUrlWrites } from "../../../__mocks__/feed-url";

// The feed's own URL writes (history.replaceState).
const mockReplace = jest.fn();

jest.mock("next/navigation", () => ({
  useSearchParams: () => jest.requireActual("../../../__mocks__/feed-url").useSearchParams(),
  usePathname: () => "/",
}));

const page1: PaginatedResponse<Publication> = {
  items: [
    {
      id: 1,
      title: "Immigration and Wages",
      authors: [{ id: 1, first_name: "Max", last_name: "Steinhardt", affiliation: null }],
      year: "2024",
      venue: "JLE",
      source_url: null,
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
      authors: [{ id: 2, first_name: "Jane", last_name: "Doe", affiliation: null }],
      year: "2025",
      venue: "WP",
      source_url: null,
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
  total: 3,
  page: 1,
  per_page: 20,
  pages: 2,
};

const page2: PaginatedResponse<Publication> = {
  items: [
    {
      id: 3,
      title: "Fiscal Policy in Europe",
      authors: [{ id: 1, first_name: "Max", last_name: "Steinhardt", affiliation: null }],
      year: "2023",
      venue: "QJE",
      source_url: null,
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
  total: 3,
  page: 2,
  per_page: 20,
  pages: 2,
};

function renderWithSWR(ui: React.ReactElement) {
  return render(
    <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
      {ui}
    </SWRConfig>
  );
}

const emptyFilterOptions = {
  institutions: [],
  positions: [],
  fields: [],
};

const emptyJelCodes = { items: [] };

function mockFetch(publicationsResponse: unknown) {
  (global.fetch as jest.Mock).mockImplementation((url: string) => {
    if (url.includes("/api/filter-options")) {
      return Promise.resolve({ ok: true, json: async () => emptyFilterOptions });
    }
    if (url.includes("/api/jel-codes")) {
      return Promise.resolve({ ok: true, json: async () => emptyJelCodes });
    }
    if (typeof publicationsResponse === "function") {
      return publicationsResponse(url);
    }
    return Promise.resolve({ ok: true, json: async () => publicationsResponse });
  });
}

beforeEach(() => {
  jest.resetAllMocks();
  global.fetch = jest.fn();
  setUrl("/");
  spyOnUrlWrites(mockReplace);
});

afterEach(() => {
  jest.useRealTimers();
  jest.restoreAllMocks();
});

describe("NewsfeedContent", () => {
  it("puts items under the day of their event, in feed order", async () => {
    const [first, second] = page1.items;
    mockFetch({
      ...page1,
      items: [
        { ...first, id: 11, event_id: 11, title: "Paper A", event_date: "2026-11-24" },
        { ...second, id: 12, event_id: 12, title: "Paper B", event_date: "2026-11-24" },
        { ...first, id: 13, event_id: 13, title: "Paper C", event_date: "2026-11-09" },
      ],
    });
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Paper A");
    const days = screen.getAllByRole("heading", { level: 2 });
    expect(days.map((d) => d.textContent)).toEqual(["24 Nov 2026", "9 Nov 2026"]);
    expect(within(days[0].closest("section")!).getAllByRole("heading", { level: 3 })).toHaveLength(2);
    expect(days[1].querySelector("time")).toHaveAttribute("datetime", "2026-11-09");
  });

  it("offers no date filter", async () => {
    mockFetch(page1);
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Immigration and Wages");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Filters (1)" }));
    expect(screen.getByRole("dialog", { name: "Filters" })).toBeInTheDocument();
    for (const label of ["All time", "Last 7 days", "This month", "This quarter"]) {
      expect(screen.queryByRole("button", { name: label })).not.toBeInTheDocument();
    }
    expect(screen.queryByLabelText("From date")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("To date")).not.toBeInTheDocument();
  });

  it("renders publications newest first", async () => {
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    });

    expect(screen.getByText("Trade Shocks")).toBeInTheDocument();
  });

  it("shows loading skeletons initially", () => {
    (global.fetch as jest.Mock).mockReturnValue(new Promise(() => {}));

    const { container } = renderWithSWR(<NewsfeedContent />);
    expect(container.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("shows error state on fetch failure", async () => {
    (global.fetch as jest.Mock).mockImplementation((url: string) => {
      if (url.includes("/api/filter-options")) {
        return Promise.resolve({ ok: true, json: async () => emptyFilterOptions });
      }
      if (url.includes("/api/jel-codes")) {
        return Promise.resolve({ ok: true, json: async () => emptyJelCodes });
      }
      return Promise.reject(new Error("Network error"));
    });

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByText(/failed to load/i)).toBeInTheDocument();
    });
  });

  it("shows Next button when more pages exist", async () => {
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    });

    expect(screen.getByRole("button", { name: /next/i })).toBeInTheDocument();
  });

  it("renders search input on newsfeed page", async () => {
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByPlaceholderText(/search/i)).toBeInTheDocument();
    });
  });

  it("shows the kind of update as a switch: Journal news, New papers, All updates", async () => {
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    const group = await screen.findByRole("group", { name: "Show" });
    const buttons = Array.from(group.querySelectorAll("button"));
    expect(buttons.map((b) => b.textContent)).toEqual(["Journal news", "New papers", "All updates"]);
    expect(buttons.map((b) => b.getAttribute("aria-pressed"))).toEqual(["true", "false", "false"]);
    // The old tab names are gone.
    expect(screen.queryByRole("button", { name: /^(All|Work in Progress|Working Papers|Publications)$/i }))
      .not.toBeInTheDocument();
  });

  it("defaults to Journal news filtered to the RePEc Top-50 journals", async () => {
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    });

    const pubCalls = (global.fetch as jest.Mock).mock.calls
      .map(([url]: [string]) => url)
      .filter((url: string) => url.includes("/api/publications"));
    expect(pubCalls.length).toBeGreaterThan(0);
    const params = new URL(pubCalls[0], "http://localhost").searchParams;
    expect(params.get("event_type")).toBe("status_change");
    expect(params.get("status")).toBe("revise_and_resubmit,accepted,published");
    expect(params.get("preset")).toBe("repec_top50");
    expect(screen.getByRole("button", { name: "Remove RePEc Top-50 Journals (default)" })).toBeInTheDocument();
  });

  it("switches from All updates to Journal news", async () => {
    setUrl("?tab=all");
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    });

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Journal news" }));

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        expect.stringContaining("event_type=status_change")
      );
    });
  });

  it("keeps an explicit All view unfiltered when opening a shared link", async () => {
    setUrl("?tab=all");
    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith("/api/publications?page=1&per_page=20");
    });
  });

  it("removes only the selected filter when its bubble cross is clicked", async () => {
    // An older link's ?search= still opens that search; it is written back as ?q=.
    setUrl("?preset=top5_journals&search=trade");
    mockFetch(page1);
    const user = userEvent.setup();

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(expect.stringContaining("preset=top5_journals"));
    });
    expect(screen.getByRole("button", { name: "Remove Top-5 Journals" })).toBeInTheDocument();
    expect(screen.getByText("2 filters applied")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Remove Top-5 Journals" }));

    expect(screen.queryByRole("button", { name: "Remove Top-5 Journals" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove Search: trade" })).toBeInTheDocument();
    expect(screen.getByText("1 filter applied")).toBeInTheDocument();
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=publications&q=trade");
  });

  it("keeps a filter removed via its bubble cross cleared after reopening the URL", async () => {
    mockFetch(page1);
    const user = userEvent.setup();
    const view = renderWithSWR(<NewsfeedContent />);

    await user.click(screen.getByRole("button", { name: "Remove RePEc Top-50 Journals (default)" }));

    expect(screen.queryByRole("region", { name: "Applied filters" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Filters" })).toBeInTheDocument();
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=publications");
    view.unmount();
    setUrl(mockReplace.mock.calls.at(-1)[0]);
    (global.fetch as jest.Mock).mockClear();
    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(expect.stringContaining("event_type=status_change"));
    });
    const pubCalls = (global.fetch as jest.Mock).mock.calls
      .map(([url]: [string]) => url)
      .filter((url: string) => url.includes("/api/publications"));
    expect(pubCalls.every((url: string) => !url.includes("preset="))).toBe(true);
  });

  describe("follows URL changes it did not make", () => {
    async function expectFiltered() {
      expect(await screen.findByRole("button", { name: "Remove Search: trade" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Remove RePEc Top-50 Journals (default)" })).not.toBeInTheDocument();
    }

    async function expectDefault() {
      expect(await screen.findByRole("button", { name: "Remove RePEc Top-50 Journals (default)" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Remove Search: trade" })).not.toBeInTheDocument();
    }

    it("resets to the default view when the header logo goes to the bare homepage", async () => {
      setUrl("?tab=all&search=trade");
      mockFetch(page1);
      renderWithSWR(<NewsfeedContent />);
      await expectFiltered();

      mockReplace.mockClear();
      navigate("/");

      await expectDefault();
      await waitFor(() => {
        expect(global.fetch).toHaveBeenCalledWith(defaultFeedUrl());
      });
      // The URL stays a clean "/".
      expect(mockReplace).not.toHaveBeenCalled();
    });

    it("restores the filtered view on Back after the logo, and the default on Forward", async () => {
      setUrl("?tab=all&search=trade");
      mockFetch(page1);
      renderWithSWR(<NewsfeedContent />);
      await expectFiltered();

      navigate("/");
      await expectDefault();

      mockReplace.mockClear();
      navigate("/?tab=all&search=trade"); // Back
      await expectFiltered();

      navigate("/"); // Forward
      await expectDefault();
      // Each URL already described its view: nothing was written back.
      expect(mockReplace).not.toHaveBeenCalled();
    });

    it("follows a link to another feed view while mounted", async () => {
      mockFetch(page1);
      renderWithSWR(<NewsfeedContent />);
      await expectDefault();

      navigate("/?tab=all&search=trade");
      await expectFiltered();
    });

    it("ignores the echo of its own URL writes, keeping text typed meanwhile", async () => {
      mockFetch(page1);
      const user = userEvent.setup();
      renderWithSWR(<NewsfeedContent />);
      await user.click(screen.getByRole("button", { name: "Remove RePEc Top-50 Journals (default)" }));
      expect(mockReplace).toHaveBeenLastCalledWith("/?tab=publications");
      expect(window.location.search).toBe("?tab=publications");
      expect(screen.queryByRole("region", { name: "Applied filters" })).not.toBeInTheDocument();

      const search = screen.getByPlaceholderText("Search titles, abstracts and authors…");
      await user.type(search, "trade");
      await waitFor(() => expect(window.location.search).toBe("?tab=publications&q=trade"));
      await user.type(search, " war");
      await waitFor(() => expect(window.location.search).toBe("?tab=publications&q=trade+war"));
      expect(search).toHaveValue("trade war");
      expect(mockReplace).toHaveBeenCalledTimes(3);
    });
  });

  it("writes All updates explicitly so it survives reopening the URL", async () => {
    mockFetch(page1);
    const user = userEvent.setup();
    renderWithSWR(<NewsfeedContent />);

    await user.click(screen.getByRole("button", { name: "All updates" }));

    expect(mockReplace).toHaveBeenLastCalledWith(
      "/?tab=all&preset=repec_top50");
  });

  it("shows working papers and work in progress under New papers, without the landing journal list", async () => {
    mockFetch(page1);
    const user = userEvent.setup();
    renderWithSWR(<NewsfeedContent />);

    await user.click(screen.getByRole("button", { name: "New papers" }));

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/publications?page=1&per_page=20&status=working_paper%2Cwork_in_progress&event_type=new_paper"
      );
    });
    expect(screen.getByRole("button", { name: "New papers" })).toHaveAttribute("aria-pressed", "true");
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=new_papers");
  });

  it.each([
    ["working_papers", "working_paper", "Working papers only"],
    ["work_in_progress", "work_in_progress", "Work in progress only"],
  ])("opens old ?tab=%s links on New papers, narrowed by a removable chip", async (tab, status, chip) => {
    setUrl(`?tab=${tab}`);
    mockFetch(page1);
    const user = userEvent.setup();
    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        `/api/publications?page=1&per_page=20&status=${status}&event_type=new_paper`
      );
    });
    expect(screen.getByRole("button", { name: "New papers" })).toHaveAttribute("aria-pressed", "true");

    await user.click(screen.getByRole("button", { name: `Remove ${chip}` }));
    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/publications?page=1&per_page=20&status=working_paper%2Cwork_in_progress&event_type=new_paper"
      );
    });
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=new_papers");
  });

  it("narrows New papers to one stage from the filter drawer", async () => {
    setUrl("?tab=new_papers");
    mockFetch(page1);
    const user = userEvent.setup();
    renderWithSWR(<NewsfeedContent />);

    await user.click(await screen.findByRole("button", { name: "Filters" }));
    const drawer = screen.getByRole("dialog");
    await user.click(within(drawer).getByRole("button", { name: "Working papers" }));

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/publications?page=1&per_page=20&status=working_paper&event_type=new_paper"
      );
    });
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=working_papers");
    expect(within(drawer).getByRole("button", { name: "Working papers" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Remove Working papers only" })).toBeInTheDocument();
  });

  it("reads ?tab=publications from URL and activates that tab", async () => {
    window.history.pushState({}, "", "?tab=publications");

    mockFetch(page1);

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        expect.stringContaining("event_type=status_change")
      );
    });

    // Restore URL
    window.history.pushState({}, "", "/");
  });

  it("navigates to next page when Next button is clicked", async () => {
    let callCount = 0;
    mockFetch((url: string) => {
      if (url.includes("/api/publications")) {
        callCount++;
        const data = callCount === 1 ? page1 : page2;
        return Promise.resolve({ ok: true, json: async () => data });
      }
      return Promise.resolve({ ok: true, json: async () => ({}) });
    });

    renderWithSWR(<NewsfeedContent />);

    await waitFor(() => {
      expect(screen.getByText("Immigration and Wages")).toBeInTheDocument();
    });

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /next/i }));

    await waitFor(() => {
      expect(screen.getByText("Fiscal Policy in Europe")).toBeInTheDocument();
    });

    // Page 1 items replaced by page 2
    expect(screen.queryByText("Immigration and Wages")).not.toBeInTheDocument();
  });
});

describe("feed control regressions", () => {
  it("ignores the date parameters of old links", async () => {
    setUrl("?tab=all&since=2026-10-01&until=2026-10-10");
    mockFetch(page1);
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Immigration and Wages");
    expect(global.fetch).toHaveBeenCalledWith("/api/publications?page=1&per_page=20");
    expect(global.fetch).not.toHaveBeenCalledWith(expect.stringContaining("since="));
    expect(screen.queryByText(/^Since /)).not.toBeInTheDocument();
  });

  it.each(["1.5", "-3", "Infinity", "NaN", "9007199254740992"])("uses page 1 for invalid page %s", async (page) => {
    setUrl(`?tab=all&page=${page}`);
    mockFetch(page1);
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Immigration and Wages");
    expect(global.fetch).toHaveBeenCalledWith("/api/publications?page=1&per_page=20");
  });

  it("recovers an out-of-range bookmark to the returned final page", async () => {
    setUrl("?tab=all&page=9999");
    mockFetch((url: string) => Promise.resolve({ ok: true, json: async () => (
      url.includes("page=9999") ? { ...page2, page: 9999, items: [] } : page2
    ) }));
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Fiscal Policy in Europe");
    expect(screen.queryByText(/No updates match/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Previous/ })).toBeInTheDocument();
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=all&page=2");
  });

  it("keeps closed filters out of keyboard navigation and traps/restores focus when open", async () => {
    mockFetch(page1);
    const user = userEvent.setup();
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Immigration and Wages");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("From date")).not.toBeInTheDocument();
    const trigger = screen.getByRole("button", { name: "Filters (1)" });
    await user.click(trigger);
    expect(screen.getByRole("dialog", { name: "Filters" })).toHaveAttribute("aria-modal", "true");
    const close = screen.getByRole("button", { name: "Close filters" });
    expect(close).toHaveFocus();
    await user.tab({ shift: true });
    expect(screen.getByRole("button", { name: "Show 3 results" })).toHaveFocus();
    await user.tab();
    expect(close).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("does not request researchers until the chooser has a name query", async () => {
    mockFetch(page1);
    const user = userEvent.setup();
    renderWithSWR(<NewsfeedContent />);
    await screen.findByText("Immigration and Wages");
    await user.click(screen.getByRole("button", { name: "Filters (1)" }));
    await user.click(screen.getByRole("button", { name: "Choose researchers" }));
    await user.type(screen.getByRole("searchbox", { name: "Search researchers" }), "Y");
    expect((global.fetch as jest.Mock).mock.calls.some(([url]) => url.includes("researcher-options"))).toBe(false);
  });
});
