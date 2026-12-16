import useSWR from "swr";
import {
  followResearcher,
  personalFeedUrl,
  followingSwrKey,
  notificationPrefsSwrKey,
  signOutEverywhere,
  trackPaper,
  trackedPaperDetailsSwrKey,
  trackedPapersSwrKey,
  untrackPaper,
  unfollowResearcher,
  updateNotificationPrefs,
  useFollowing,
  useNotificationPrefs,
  usePublications,
} from "@/lib/api";

jest.mock("swr", () => ({
  __esModule: true,
  default: jest.fn(),
}));

const mockedUseSWR = useSWR as jest.Mock;
const fetchMock = jest.fn();

beforeEach(() => {
  mockedUseSWR.mockReset();
  fetchMock.mockReset();
  global.fetch = fetchMock as unknown as typeof fetch;
});

function mockResponse(status: number, body?: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 204 ? "No Content" : "OK",
    json: jest.fn(async () => body),
  } as unknown as Response;
}

/** No call from the page carries a token: the session cookie does the work. */
function expectNoAuthorization(init: RequestInit | undefined) {
  const headers = (init?.headers ?? {}) as Record<string, string>;
  expect(Object.keys(headers).map((h) => h.toLowerCase())).not.toContain("authorization");
}

describe("signed-in API helpers", () => {
  it("follows through the /api/me proxy, sends no token and does not parse 204 as JSON", async () => {
    const response = mockResponse(204);
    fetchMock.mockResolvedValue(response);

    await expect(followResearcher(42)).resolves.toBeUndefined();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/me/follow/42");
    expect(init).toEqual(expect.objectContaining({ method: "POST", credentials: "same-origin" }));
    expectNoAuthorization(init);
    expect(response.json).not.toHaveBeenCalled();
  });

  it("unfollows through the /api/me proxy", async () => {
    const response = mockResponse(204);
    fetchMock.mockResolvedValue(response);

    await expect(unfollowResearcher(42)).resolves.toBeUndefined();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/me/follow/42");
    expect(init).toEqual(expect.objectContaining({ method: "DELETE" }));
    expectNoAuthorization(init);
    expect(response.json).not.toHaveBeenCalled();
  });

  it("saves notification preferences as JSON", async () => {
    fetchMock.mockResolvedValue(mockResponse(200, { digest_enabled: true }));
    await updateNotificationPrefs({ digest_enabled: true });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/me/notifications");
    expect(init.method).toBe("PATCH");
    expect(init.headers).toEqual({ "Content-Type": "application/json" });
    expect(init.body).toBe(JSON.stringify({ digest_enabled: true }));
  });

  it("signs out everywhere through the proxy", async () => {
    fetchMock.mockResolvedValue(mockResponse(204));
    await signOutEverywhere();
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/me/sessions/revoke-all");
    expect(init.method).toBe("POST");
    expectNoAuthorization(init);
  });

  it("keys the following and notification caches on the user id", async () => {
    expect(followingSwrKey(null)).toBeNull();
    expect(followingSwrKey("user:7")).toEqual(["/api/me/following", "user:7"]);
    expect(notificationPrefsSwrKey(undefined)).toBeNull();
    expect(notificationPrefsSwrKey("user:7")).toEqual(["/api/me/notifications", "user:7"]);

    mockedUseSWR.mockReturnValue({});
    useFollowing("user:7");
    useNotificationPrefs(null);
    expect(mockedUseSWR.mock.calls[0][0]).toEqual(["/api/me/following", "user:7"]);
    expect(mockedUseSWR.mock.calls[1][0]).toBeNull();

    fetchMock.mockResolvedValue(mockResponse(200, { researcher_ids: [1] }));
    await expect(mockedUseSWR.mock.calls[0][1](["/api/me/following", "user:7"])).resolves.toEqual({
      researcher_ids: [1],
    });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/me/following");
    expectNoAuthorization(fetchMock.mock.calls[0][1]);
  });

  it("loads the Following feed through /api/me/feed, keyed on the user", async () => {
    mockedUseSWR.mockReturnValue({});
    usePublications(2, 20, { preset: "following", event_type: "new_paper" }, "user:7");

    const [key, fetcher] = mockedUseSWR.mock.calls[0];
    expect(key).toEqual([
      "/api/me/feed?page=2&per_page=20&preset=following&event_type=new_paper",
      "user:7",
    ]);

    fetchMock.mockResolvedValue(
      mockResponse(200, { items: [], total: 0, page: 2, per_page: 20, pages: 0 }),
    );
    await fetcher(key);

    expect(fetchMock).toHaveBeenCalledWith(key[0], expect.objectContaining({ credentials: "same-origin" }));
    expectNoAuthorization(fetchMock.mock.calls[0][1]);
  });

  it("keeps other feeds on the public, cacheable URL", () => {
    mockedUseSWR.mockReturnValue({});
    usePublications(1, 20, { preset: "has_top5" }, "user:7");
    expect(mockedUseSWR.mock.calls[0][0]).toBe("/api/publications?page=1&per_page=20&preset=has_top5");
  });

  it("maps only the publications path to the feed proxy", () => {
    expect(personalFeedUrl("/api/publications?preset=following")).toBe("/api/me/feed?preset=following");
    expect(personalFeedUrl("/api/publications")).toBe("/api/me/feed");
    expect(personalFeedUrl("/api/publications-x?a=1")).toBe("/api/publications-x?a=1");
  });

  it("loads the Tracked feed and tracks papers through the proxy", async () => {
    mockedUseSWR.mockReturnValue({});
    usePublications(1, 20, { preset: "tracked" }, "user:7");
    expect(mockedUseSWR.mock.calls[0][0]).toEqual(["/api/me/feed?page=1&per_page=20&preset=tracked", "user:7"]);
    expect(trackedPapersSwrKey("user:7")).toEqual(["/api/me/tracked-papers", "user:7"]);
    expect(trackedPaperDetailsSwrKey(null)).toBeNull();

    fetchMock.mockResolvedValue(mockResponse(204));
    await trackPaper(5);
    await untrackPaper(5);
    expect(fetchMock.mock.calls.map(([url, init]) => [url, init.method])).toEqual([
      ["/api/me/tracked-papers/5", "POST"],
      ["/api/me/tracked-papers/5", "DELETE"],
    ]);
    fetchMock.mock.calls.forEach(([, init]) => expectNoAuthorization(init));
  });

  it("reports a refused session so the page can sign out", async () => {
    const { onSessionEnded } = await import("@/lib/api");
    const ended = jest.fn();
    onSessionEnded(ended);
    fetchMock.mockResolvedValue(mockResponse(401));
    await expect(followResearcher(1)).rejects.toThrow("UNAUTHORIZED");
    expect(ended).toHaveBeenCalledTimes(1);

    // A refused cross-site check (403) is not a lost session.
    fetchMock.mockResolvedValue(mockResponse(403));
    await expect(followResearcher(1)).rejects.toThrow("API error: 403");
    expect(ended).toHaveBeenCalledTimes(1);
    onSessionEnded(null);
  });
});
