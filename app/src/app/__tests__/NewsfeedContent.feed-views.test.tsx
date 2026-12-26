import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SWRConfig } from "swr";
import NewsfeedContent from "../NewsfeedContent";
import { useAuth } from "@/lib/auth";
import { defaultFeedUrl } from "@/lib/feed-params";
import type { PaginatedResponse, Publication } from "@/lib/types";

import { setUrl, spyOnUrlWrites } from "../../../__mocks__/feed-url";

// The feed's own URL writes (history.replaceState).
const mockReplace = jest.fn();

jest.mock("next/navigation", () => ({
  useSearchParams: () => jest.requireActual("../../../__mocks__/feed-url").useSearchParams(),
  usePathname: () => "/",
}));

const mockOpenLoginModal = jest.fn();
jest.mock("@/lib/auth", () => ({
  useAuth: jest.fn(),
  useLoginModal: () => ({ openLoginModal: mockOpenLoginModal }),
}));

const USER_ID = "user:1";

function signedIn() {
  (useAuth as jest.Mock).mockReturnValue({
    user: { name: "Test" }, isAuthenticated: true, isLoading: false, userId: USER_ID,
  });
}

function signedOut() {
  (useAuth as jest.Mock).mockReturnValue({
    user: null, isAuthenticated: false, isLoading: false, userId: null,
  });
}

function pub(id: number, title: string): Publication {
  return {
    id,
    title,
    authors: [{ id, first_name: "Max", last_name: "Steinhardt", affiliation: null }],
    year: "2025",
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
  };
}

function feed(items: Publication[]): PaginatedResponse<Publication> {
  return { items, total: items.length, page: 1, per_page: 20, pages: items.length ? 1 : 0 };
}

function mockFetch({
  followed = [7],
  followingItems = [pub(2, "Followed Paper")],
  tracked = [3],
  trackedItems = [pub(3, "Tracked Paper")],
} = {}) {
  (global.fetch as jest.Mock).mockImplementation((url: string) => {
    const json = (body: unknown) => Promise.resolve({ ok: true, status: 200, json: async () => body });
    if (url.includes("/api/filter-options")) return json({ institutions: [], positions: [], fields: [] });
    if (url.includes("/api/jel-codes")) return json({ items: [] });
    if (url.includes("/api/me/following")) return json({ researcher_ids: followed });
    if (url.includes("/api/me/tracked-papers")) return json({ paper_ids: tracked, max: 500 });
    if (url.includes("preset=following")) return json(feed(followingItems));
    if (url.includes("preset=tracked")) return json(feed(trackedItems));
    return json(feed([pub(1, "Everyone Paper")]));
  });
}

function publicationCalls(): { url: string; auth?: string }[] {
  return (global.fetch as jest.Mock).mock.calls
    .filter(([url]: [string]) => url.includes("/api/publications") || url.includes("/api/me/feed"))
    .map(([url, init]: [string, RequestInit | undefined]) => ({
      url,
      auth: (init?.headers as Record<string, string> | undefined)?.Authorization,
    }));
}

const feedTree = () => (
  <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
    <NewsfeedContent />
  </SWRConfig>
);

function renderFeed() {
  return render(feedTree());
}

const lastUrl = () => new URLSearchParams((mockReplace.mock.calls.at(-1)![0] as string).split("?")[1]);

beforeEach(() => {
  jest.resetAllMocks();
  global.fetch = jest.fn();
  setUrl("/");
  spyOnUrlWrites(mockReplace);
});

afterEach(() => {
  jest.restoreAllMocks();
});

describe("Everyone / Following / Tracked papers tabs", () => {
  it("are hidden for signed-out visitors, whose feed is the default view", async () => {
    signedOut();
    mockFetch();
    renderFeed();

    await screen.findByText("Everyone Paper");
    expect(screen.queryByRole("tablist", { name: "Feed" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Following" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /my feed/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/sign in to see updates/i)).not.toBeInTheDocument();
    expect(publicationCalls().map((c) => c.url)).toEqual([defaultFeedUrl()]);
  });

  it("ask signed-out visitors on a Following link to sign in, keeping the link", async () => {
    signedOut();
    setUrl("/?tab=publications&feed=following");
    mockFetch();
    renderFeed();

    // They see Everyone under the prompt; nothing asks for the following preset.
    await screen.findByText("Everyone Paper");
    expect(screen.getByText("Sign in to see updates from researchers you follow.")).toBeInTheDocument();
    expect(publicationCalls().every((c) => !c.url.includes("preset=following"))).toBe(true);
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(mockOpenLoginModal).toHaveBeenCalledTimes(1);

    // feed=following stays in the URL so Google's redirect comes back to it.
    await user.click(screen.getByRole("button", { name: "All updates" }));
    await waitFor(() => expect(lastUrl().get("tab")).toBe("all"));
    expect(lastUrl().get("feed")).toBe("following");
  });

  it("land on Following once the visitor signs in from the prompt", async () => {
    signedOut();
    setUrl("/?feed=following");
    mockFetch();
    const { rerender } = renderFeed();
    await screen.findByText("Sign in to see updates from researchers you follow.");

    // An email-code sign-in updates the session in place.
    signedIn();
    rerender(feedTree());

    await screen.findByText("Followed Paper");
    expect(screen.getByRole("tab", { name: "Following" })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByText(/sign in to see updates/i)).not.toBeInTheDocument();
    const followingCall = publicationCalls().find((c) => c.url.includes("preset=following"));
    // Through the signed-in proxy, with no token from the page.
    expect(followingCall?.url).toMatch(/^\/api\/me\/feed\?/);
    expect(followingCall?.auth).toBeUndefined();
  });

  it("drop the Following link when the visitor chooses Not now", async () => {
    signedOut();
    setUrl("/?tab=publications&feed=following");
    mockFetch();
    renderFeed();
    await screen.findByText("Sign in to see updates from researchers you follow.");

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByText(/sign in to see updates/i)).not.toBeInTheDocument();
    await waitFor(() => expect(mockReplace).toHaveBeenCalled());
    expect(lastUrl().has("feed")).toBe(false);
    await user.click(screen.getByRole("button", { name: "All updates" }));
    await waitFor(() => expect(lastUrl().get("tab")).toBe("all"));
    expect(lastUrl().has("feed")).toBe(false);
  });

  it("show no prompt while the session is still loading", async () => {
    (useAuth as jest.Mock).mockReturnValue({
      user: null, isAuthenticated: false, isLoading: true, userId: null,
    });
    setUrl("/?feed=following");
    mockFetch();
    renderFeed();
    await waitFor(() => {
      expect((global.fetch as jest.Mock).mock.calls.some(([u]: [string]) => u.includes("/api/jel-codes"))).toBe(true);
    });
    expect(screen.queryByText(/sign in to see updates/i)).not.toBeInTheDocument();
  });

  it("support arrow keys, Home and End with one tab stop", async () => {
    signedIn();
    mockFetch();
    renderFeed();
    await screen.findByText("Everyone Paper");

    const everyone = screen.getByRole("tab", { name: "Everyone" });
    const followingTab = screen.getByRole("tab", { name: "Following" });
    expect(everyone).toHaveAttribute("tabindex", "0");
    expect(followingTab).toHaveAttribute("tabindex", "-1");
    expect(everyone).toHaveAttribute("aria-controls", "feed-panel");
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", everyone.id);

    const user = userEvent.setup();
    everyone.focus();
    await user.keyboard("{ArrowRight}");
    expect(followingTab).toHaveFocus();
    expect(followingTab).toHaveAttribute("aria-selected", "true");
    expect(followingTab).toHaveAttribute("tabindex", "0");
    expect(everyone).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", followingTab.id);
    await screen.findByText("Followed Paper");

    const trackedTab = screen.getByRole("tab", { name: "Tracked papers" });
    await user.keyboard("{ArrowRight}");
    expect(trackedTab).toHaveFocus();
    expect(trackedTab).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowRight}");
    expect(everyone).toHaveFocus();
    expect(everyone).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowLeft}");
    expect(trackedTab).toHaveFocus();
    await user.keyboard("{Home}");
    expect(everyone).toHaveFocus();
    await user.keyboard("{End}");
    expect(trackedTab).toHaveFocus();
    expect(trackedTab).toHaveAttribute("aria-selected", "true");
  });

  it("leave arrow keys with Alt, Ctrl or Meta to the browser", async () => {
    signedIn();
    mockFetch();
    renderFeed();
    await screen.findByText("Everyone Paper");

    const everyone = screen.getByRole("tab", { name: "Everyone" });
    everyone.focus();
    for (const modifier of ["altKey", "ctrlKey", "metaKey"] as const) {
      for (const key of ["ArrowRight", "ArrowLeft", "Home", "End"]) {
        const event = new KeyboardEvent("keydown", { key, [modifier]: true, bubbles: true, cancelable: true });
        everyone.dispatchEvent(event);
        expect(event.defaultPrevented).toBe(false);
      }
    }
    expect(everyone).toHaveFocus();
    expect(everyone).toHaveAttribute("aria-selected", "true");

    // Without a modifier the same key still moves.
    const user = userEvent.setup();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: "Following" })).toHaveFocus();
  });

  it("have no tab panel for signed-out visitors", async () => {
    signedOut();
    mockFetch();
    renderFeed();
    await screen.findByText("Everyone Paper");
    expect(screen.queryByRole("tabpanel")).not.toBeInTheDocument();
  });

  it("open on Everyone, the default view, for signed-in users", async () => {
    signedIn();
    mockFetch();
    renderFeed();

    await screen.findByText("Everyone Paper");
    expect(screen.getByRole("tab", { name: "Everyone" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: "Following" })).toHaveAttribute("aria-selected", "false");
    expect(screen.queryByRole("button", { name: /my feed/i })).not.toBeInTheDocument();
    expect(publicationCalls().map((c) => c.url)).toEqual([defaultFeedUrl()]);
    expect(screen.getByRole("button", { name: "Remove RePEc Top-50 Journals (default)" })).toBeInTheDocument();
  });

  it("switch to Following: followed researchers only, signed request, linkable URL", async () => {
    signedIn();
    mockFetch();
    renderFeed();
    await screen.findByText("Everyone Paper");

    const user = userEvent.setup();
    await user.click(screen.getByRole("tab", { name: "Following" }));

    await screen.findByText("Followed Paper");
    expect(screen.getByRole("tab", { name: "Following" })).toHaveAttribute("aria-selected", "true");
    const followingCall = publicationCalls().find((c) => c.url.includes("preset=following"));
    // Through the signed-in proxy, with no token from the page.
    expect(followingCall?.url).toMatch(/^\/api\/me\/feed\?/);
    expect(followingCall?.auth).toBeUndefined();
    // The user's own preset does not apply here, so its chip is hidden...
    expect(screen.queryByRole("button", { name: "Remove RePEc Top-50 Journals (default)" })).not.toBeInTheDocument();
    // ...but it stays in the URL for when they go back to Everyone.
    const url = new URLSearchParams((mockReplace.mock.calls.at(-1)![0] as string).split("?")[1]);
    expect(url.get("feed")).toBe("following");
    expect(url.get("preset")).toBe("repec_top50");

    await user.click(screen.getByRole("tab", { name: "Everyone" }));
    await screen.findByText("Everyone Paper");
    const back = new URLSearchParams((mockReplace.mock.calls.at(-1)![0] as string).split("?")[1]);
    expect(back.has("feed")).toBe(false);
    expect(screen.getByRole("button", { name: "Remove RePEc Top-50 Journals (default)" })).toBeInTheDocument();
  });

  it("name whose papers the feed shows, with no All among them", async () => {
    signedIn();
    mockFetch();
    renderFeed();
    await screen.findByText("Everyone Paper");
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Everyone", "Following", "Tracked papers"]);
  });

  it("open old All links (feed=all) on Everyone without the preset, and drop feed=all", async () => {
    signedIn();
    setUrl("/?tab=all&feed=all&preset=top20");
    mockFetch();
    renderFeed();

    await screen.findByText("Everyone Paper");
    expect(screen.getByRole("tab", { name: "Everyone" })).toHaveAttribute("aria-selected", "true");
    expect(publicationCalls().map((c) => c.url)).toEqual(["/api/publications?page=1&per_page=20"]);
    expect(screen.queryByRole("button", { name: /^Remove Top-20/ })).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Journal news" }));
    await waitFor(() => expect(lastUrl().get("tab")).toBe("publications"));
    expect(lastUrl().has("feed")).toBe(false);
    expect(lastUrl().has("preset")).toBe(false);
  });

  it("open old All links on Everyone for signed-out visitors too", async () => {
    signedOut();
    setUrl("/?tab=publications&feed=all");
    mockFetch();
    renderFeed();

    await screen.findByText("Everyone Paper");
    expect(publicationCalls().map((c) => c.url)).toEqual([
      "/api/publications?page=1&per_page=20&status=revise_and_resubmit%2Caccepted%2Cpublished&event_type=status_change",
    ]);
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "All updates" }));
    await waitFor(() => expect(mockReplace).toHaveBeenCalled());
    for (const [next] of mockReplace.mock.calls as [string][]) {
      expect(next).not.toContain("feed=");
    }
  });

  it("restore Following from the URL after a refresh", async () => {
    signedIn();
    setUrl("/?tab=all&feed=following");
    mockFetch();
    renderFeed();

    await screen.findByText("Followed Paper");
    expect(screen.getByRole("tab", { name: "Following" })).toHaveAttribute("aria-selected", "true");
    expect(publicationCalls().every((c) => c.url.includes("preset=following"))).toBe(true);
  });

  it("open old My Feed links (preset=following) on the Following tab", async () => {
    signedIn();
    setUrl("/?tab=publications&preset=following");
    mockFetch();
    renderFeed();

    await screen.findByText("Followed Paper");
    expect(screen.getByRole("tab", { name: "Following" })).toHaveAttribute("aria-selected", "true");
  });

  it("wait for the session before loading a Following link", async () => {
    (useAuth as jest.Mock).mockReturnValue({
      user: null, isAuthenticated: false, isLoading: true, userId: null,
    });
    setUrl("/?tab=all&feed=following");
    mockFetch();
    renderFeed();

    await waitFor(() => {
      expect((global.fetch as jest.Mock).mock.calls.some(([u]: [string]) => u.includes("/api/jel-codes"))).toBe(true);
    });
    expect(publicationCalls()).toEqual([]);
  });

  it("point to the researcher directory when the user follows nobody", async () => {
    signedIn();
    setUrl("/?tab=all&feed=following");
    mockFetch({ followed: [], followingItems: [] });
    renderFeed();

    expect(await screen.findByText("You're not following anyone yet.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Browse researchers" })).toHaveAttribute("href", "/researchers");
  });

  it("offer all kinds of updates when followed researchers have none in this tab", async () => {
    signedIn();
    setUrl("/?tab=publications&feed=following");
    mockFetch({ followed: [7], followingItems: [] });
    renderFeed();

    expect(await screen.findByText("No updates from researchers you follow.")).toBeInTheDocument();
    expect(screen.queryByText("You're not following anyone yet.")).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Show all kinds of updates" }));
    await waitFor(() => {
      const url = new URLSearchParams((mockReplace.mock.calls.at(-1)![0] as string).split("?")[1]);
      expect(url.get("tab")).toBe("all");
      expect(url.get("feed")).toBe("following");
    });
  });
});

describe("Tracked papers tab", () => {
  it("shows updates on tracked papers through the signed-in proxy", async () => {
    signedIn();
    setUrl("/?tab=all&feed=tracked");
    mockFetch();
    renderFeed();

    await screen.findByText("Tracked Paper");
    expect(screen.getByRole("tab", { name: "Tracked papers" })).toHaveAttribute("aria-selected", "true");
    const calls = publicationCalls();
    expect(calls.every((c) => c.url.includes("preset=tracked"))).toBe(true);
    expect(calls.every((c) => c.url.startsWith("/api/me/feed?"))).toBe(true);
    expect(calls.every((c) => c.auth === undefined)).toBe(true);
  });

  it("asks signed-out visitors on a Tracked link to sign in", async () => {
    signedOut();
    setUrl("/?tab=all&feed=tracked");
    mockFetch();
    renderFeed();

    await screen.findByText("Everyone Paper");
    expect(screen.getByText("Sign in to see updates on papers you track.")).toBeInTheDocument();
    expect(publicationCalls().every((c) => !c.url.includes("preset=tracked"))).toBe(true);
  });

  it("explains how to track when the user tracks nothing", async () => {
    signedIn();
    setUrl("/?tab=all&feed=tracked");
    mockFetch({ tracked: [], trackedItems: [] });
    renderFeed();

    expect(await screen.findByText("You're not tracking any papers yet.")).toBeInTheDocument();
  });

  it("links to the tracked list when tracked papers have no updates", async () => {
    signedIn();
    setUrl("/?tab=all&feed=tracked");
    mockFetch({ tracked: [3], trackedItems: [] });
    renderFeed();

    expect(await screen.findByText("No updates on papers you track.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "See your tracked papers" })).toHaveAttribute("href", "/tracked");
  });
});
