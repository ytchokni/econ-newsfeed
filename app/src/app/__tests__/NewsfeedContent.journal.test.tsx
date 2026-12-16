import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SWRConfig } from "swr";
import NewsfeedContent from "../NewsfeedContent";
import type { PaginatedResponse, Publication } from "@/lib/types";

import { setUrl, spyOnUrlWrites } from "../../../__mocks__/feed-url";

const mockReplace = jest.fn();

jest.mock("next/navigation", () => ({
  useSearchParams: () => jest.requireActual("../../../__mocks__/feed-url").useSearchParams(),
  usePathname: () => "/",
}));

const page: PaginatedResponse<Publication> = {
  items: [
    {
      id: 1,
      title: "Immigration and Wages",
      authors: [{ id: 1, first_name: "Max", last_name: "Steinhardt", affiliation: null }],
      year: "2024",
      venue: "Journal of Labor Economics",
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
  ],
  total: 1,
  page: 1,
  per_page: 20,
  pages: 1,
};

function mockFetch() {
  (global.fetch as jest.Mock).mockImplementation((url: string) => {
    if (url.includes("/api/filter-options")) {
      return Promise.resolve({ ok: true, json: async () => ({ institutions: [], positions: [], fields: [] }) });
    }
    if (url.includes("/api/jel-codes")) {
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) });
    }
    return Promise.resolve({ ok: true, json: async () => page });
  });
}

function renderFeed() {
  return render(
    <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
      <NewsfeedContent />
    </SWRConfig>
  );
}

function lastPublicationsParams(): URLSearchParams {
  const urls = (global.fetch as jest.Mock).mock.calls
    .map(([url]: [string]) => url)
    .filter((url: string) => url.includes("/api/publications"));
  return new URL(urls.at(-1) ?? "", "http://localhost").searchParams;
}

const JOURNAL_BUTTON = { name: "Show only updates in Journal of Labor Economics" };
const JOURNAL_CHIP = { name: "Remove Journal: Journal of Labor Economics" };

beforeEach(() => {
  jest.resetAllMocks();
  global.fetch = jest.fn();
  setUrl("/");
  spyOnUrlWrites(mockReplace);
  mockFetch();
});

afterEach(() => {
  jest.restoreAllMocks();
});

describe("filtering the feed by a card's journal", () => {
  it("replaces the default journal list with the clicked journal and shows its chip", async () => {
    const user = userEvent.setup();
    renderFeed();

    await user.click(await screen.findByRole("button", JOURNAL_BUTTON));

    await waitFor(() => {
      expect(lastPublicationsParams().get("journal")).toBe("Journal of Labor Economics");
    });
    const params = lastPublicationsParams();
    expect(params.get("preset")).toBeNull();
    // The tab's own status filter stays.
    expect(params.get("event_type")).toBe("status_change");
    expect(screen.getByRole("button", JOURNAL_CHIP)).toBeInTheDocument();
    expect(mockReplace).toHaveBeenLastCalledWith(
      "/?tab=publications&journal=Journal+of+Labor+Economics",
    );
  });

  it("keeps an active search when a journal is clicked", async () => {
    setUrl("?tab=publications&q=wages");
    const user = userEvent.setup();
    renderFeed();

    await user.click(await screen.findByRole("button", JOURNAL_BUTTON));

    await waitFor(() => {
      expect(lastPublicationsParams().get("journal")).toBe("Journal of Labor Economics");
    });
    expect(lastPublicationsParams().get("search")).toBe("wages");
    expect(screen.getByRole("button", { name: "Remove Search: wages" })).toBeInTheDocument();
    expect(mockReplace).toHaveBeenLastCalledWith(
      "/?tab=publications&q=wages&journal=Journal+of+Labor+Economics",
    );
  });

  it("restores the journal filter from a shared link", async () => {
    setUrl("?tab=publications&journal=Journal+of+Labor+Economics");
    renderFeed();

    await waitFor(() => {
      expect(lastPublicationsParams().get("journal")).toBe("Journal of Labor Economics");
    });
    expect(await screen.findByRole("button", JOURNAL_CHIP)).toBeInTheDocument();
  });

  it("drops the journal when its chip is removed", async () => {
    setUrl("?tab=publications&journal=Journal+of+Labor+Economics&q=wages");
    const user = userEvent.setup();
    renderFeed();

    await user.click(await screen.findByRole("button", JOURNAL_CHIP));

    await waitFor(() => {
      expect(lastPublicationsParams().get("journal")).toBeNull();
    });
    expect(lastPublicationsParams().get("search")).toBe("wages");
    expect(mockReplace).toHaveBeenLastCalledWith("/?tab=publications&q=wages");
  });

  it("drops the journal when a journal-list quick filter is chosen", async () => {
    setUrl("?tab=publications&journal=Journal+of+Labor+Economics");
    const user = userEvent.setup();
    renderFeed();
    await screen.findByRole("button", JOURNAL_CHIP);

    await user.click(screen.getByRole("button", { name: /^Filters/ }));
    const drawer = await screen.findByRole("dialog");
    await user.click(within(drawer).getByRole("button", { name: "Top-5 Journals" }));

    await waitFor(() => {
      expect(lastPublicationsParams().get("preset")).toBe("top5_journals");
    });
    expect(lastPublicationsParams().get("journal")).toBeNull();
    expect(screen.queryByRole("button", JOURNAL_CHIP)).not.toBeInTheDocument();
  });
});

it("names an abbreviated journal link by its full name", async () => {
  (global.fetch as jest.Mock).mockImplementation((url: string) => {
    if (url.includes("/api/filter-options")) {
      return Promise.resolve({ ok: true, json: async () => ({ institutions: [], positions: [], fields: [] }) });
    }
    if (url.includes("/api/jel-codes")) {
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) });
    }
    return Promise.resolve({
      ok: true,
      json: async () => ({ ...page, journal: "JOLE", journal_name: "Journal of Labor Economics" }),
    });
  });
  setUrl("/?tab=publications&journal=JOLE");
  renderFeed();

  expect(await screen.findByRole("button", JOURNAL_CHIP)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Remove Journal: JOLE" })).not.toBeInTheDocument();
  // The URL keeps the key it was given.
  expect(lastPublicationsParams().get("journal")).toBe("JOLE");
});
