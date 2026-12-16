import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SWRConfig } from "swr";
import NewsfeedContent from "../NewsfeedContent";
import type { PaginatedResponse, Publication } from "@/lib/types";

import { setUrl, spyOnUrlWrites } from "../../../__mocks__/feed-url";

const urlWrites = jest.fn();

jest.mock("next/navigation", () => ({
  useSearchParams: () => jest.requireActual("../../../__mocks__/feed-url").useSearchParams(),
  usePathname: () => "/",
}));

function pub(id: number, title: string, last: string): Publication {
  return {
    id,
    title,
    authors: [{ id, first_name: "Ann", last_name: last, affiliation: null }],
    year: "2025",
    venue: null,
    source_url: null,
    discovered_at: "2026-11-15T10:00:00Z",
    status: null,
    abstract: null,
    draft_url: null,
    draft_url_status: "unchecked" as const,
    draft_available: false,
    doi: null,
    coauthors: [{ display_name: "Pascual Restrepo", openalex_author_id: null }],
    links: [],
  };
}

const results: PaginatedResponse<Publication> = {
  items: [pub(1, "Minimum wages and employment", "Card"), pub(2, "Automation", "Restrepo")],
  total: 2,
  page: 1,
  per_page: 20,
  pages: 1,
};
const none: PaginatedResponse<Publication> = { items: [], total: 0, page: 1, per_page: 20, pages: 0 };

function renderFeed() {
  return render(
    <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
      <NewsfeedContent />
    </SWRConfig>,
  );
}

function mockFeed(respond: (url: URL) => PaginatedResponse<Publication>) {
  (global.fetch as jest.Mock).mockImplementation((url: string) => {
    if (url.includes("/api/filter-options")) {
      return Promise.resolve({ ok: true, json: async () => ({ institutions: [], positions: [], fields: [] }) });
    }
    if (url.includes("/api/jel-codes")) {
      return Promise.resolve({ ok: true, json: async () => ({ items: [] }) });
    }
    return Promise.resolve({ ok: true, json: async () => respond(new URL(url, "http://localhost")) });
  });
}

function publicationRequests(): URL[] {
  return (global.fetch as jest.Mock).mock.calls
    .map(([url]) => new URL(url, "http://localhost"))
    .filter((u) => u.pathname === "/api/publications");
}

beforeEach(() => {
  jest.resetAllMocks();
  global.fetch = jest.fn();
  setUrl("/");
  spyOnUrlWrites(urlWrites);
});

afterEach(() => {
  jest.restoreAllMocks();
});

describe("Feed search", () => {
  it("searches as you type, debounced, and shares the search as ?q=", async () => {
    mockFeed(() => results);
    const user = userEvent.setup();
    renderFeed();
    const box = screen.getByRole("textbox", { name: "Search titles, abstracts and authors" });
    await user.type(box, "minimum wage");

    await waitFor(() => expect(window.location.search).toBe("?tab=publications&preset=top5_and_field&q=minimum+wage"));
    const searched = publicationRequests().filter((u) => u.searchParams.get("search"));
    // One request for the finished words, not one per keystroke.
    expect(searched.map((u) => u.searchParams.get("search"))).toEqual(["minimum wage"]);
    // The search keeps the tab and preset.
    expect(searched[0].searchParams.get("preset")).toBe("top5_and_field");
    expect(searched[0].searchParams.get("event_type")).toBe("status_change");
  });

  it("opens a shared ?q= link with the search filled in and its words marked", async () => {
    setUrl("/?tab=all&q=wage%20restrepo");
    mockFeed(() => results);
    renderFeed();

    expect(screen.getByRole("textbox", { name: "Search titles, abstracts and authors" })).toHaveValue("wage restrepo");
    const title = await screen.findByRole("link", { name: "Minimum wages and employment" });
    expect(within(title).getByText("wages", { selector: "mark" })).toBeInTheDocument();
    expect(screen.getAllByText("Restrepo", { selector: "mark" }).length).toBeGreaterThan(0);
    expect(publicationRequests()[0].searchParams.get("search")).toBe("wage restrepo");
    expect(screen.getByRole("button", { name: "Remove Search: wage restrepo" })).toBeInTheDocument();
  });

  it("clears with the clear button and with Escape, keeping focus in the field", async () => {
    setUrl("/?tab=all&q=trade");
    mockFeed(() => results);
    const user = userEvent.setup();
    renderFeed();
    const box = screen.getByRole("textbox", { name: "Search titles, abstracts and authors" });

    await user.click(screen.getByRole("button", { name: "Clear search" }));
    expect(box).toHaveValue("");
    expect(box).toHaveFocus();
    await waitFor(() => expect(window.location.search).toBe("?tab=all"));

    await user.type(box, "tariffs");
    await waitFor(() => expect(window.location.search).toBe("?tab=all&q=tariffs"));
    await user.keyboard("{Escape}");
    expect(box).toHaveValue("");
    await waitFor(() => expect(window.location.search).toBe("?tab=all"));
  });

  it("is reachable with the / key and caps the query length", async () => {
    mockFeed(() => results);
    const user = userEvent.setup();
    renderFeed();
    const box = screen.getByRole("textbox", { name: "Search titles, abstracts and authors" });
    expect(box).toHaveAttribute("maxLength", "100");
    expect(box).toHaveAttribute("aria-keyshortcuts", "/");
    await user.keyboard("/");
    expect(box).toHaveFocus();
    expect(box).toHaveValue("");
  });

  it("suggests searching everything when a search finds nothing", async () => {
    setUrl("/?tab=publications&preset=top5_journals&q=xyzzy");
    mockFeed((u) => (u.searchParams.get("preset") ? none : results));
    const user = userEvent.setup();
    renderFeed();

    expect(await screen.findByText("No updates match “xyzzy”.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Search all updates, without filters" }));

    await waitFor(() => expect(window.location.search).toBe("?tab=all&q=xyzzy"));
    const last = publicationRequests().at(-1)!;
    expect(last.searchParams.get("search")).toBe("xyzzy");
    expect(last.searchParams.get("preset")).toBeNull();
    expect(last.searchParams.get("event_type")).toBeNull();
    expect(await screen.findByText("Automation")).toBeInTheDocument();
  });

  it("offers only Clear search when nothing else narrows the search", async () => {
    setUrl("/?tab=all&q=xyzzy");
    mockFeed(() => none);
    const user = userEvent.setup();
    renderFeed();

    expect(await screen.findByText("No updates match “xyzzy”.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Search all updates, without filters" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear the search" }));
    await waitFor(() => expect(window.location.search).toBe("?tab=all"));
  });
});
