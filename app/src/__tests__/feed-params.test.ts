import {
  buildPublicationsUrl,
  defaultFeedUrl,
  feedRequestFilters,
  filtersFromParams,
  MAX_SEARCH_CHARS,
  mergeTabFilters,
  parseFeedView,
  parseTab,
  setFilterParams,
} from "@/lib/feed-params";

it("describes the default feed a visitor without query parameters sees", () => {
  expect(defaultFeedUrl()).toBe(
    "/api/publications?page=1&per_page=20&status=revise_and_resubmit%2Caccepted%2Cpublished" +
      "&preset=repec_top50&event_type=status_change",
  );
});

it("matches what the feed component requests for an empty URL", () => {
  const params = new URLSearchParams();
  const url = buildPublicationsUrl(1, 20, mergeTabFilters(filtersFromParams(params), parseTab(params.get("tab"))));
  expect(url).toBe(defaultFeedUrl());
});

it("keeps explicit tabs free of the default preset", () => {
  expect(filtersFromParams(new URLSearchParams("tab=all"))).toEqual({});
  expect(mergeTabFilters({}, "all")).toEqual({});
});

it("matches the homepage view the production monitor watches", () => {
  // scripts/monitor.py DEFAULT_VIEW_QUERY is a hand copy of defaultFeedUrl()
  // (with per_page=1) for its homepage_default_view check. A changed default
  // tab or preset must change both.
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const fs = require("fs") as typeof import("fs");
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const path = require("path") as typeof import("path");
  const source = fs.readFileSync(path.join(__dirname, "../../../scripts/monitor.py"), "utf8");
  const literal = source.match(/^DEFAULT_VIEW_QUERY = \(([\s\S]*?)\)$/m);
  expect(literal).not.toBeNull();
  const monitorUrl = Array.from(literal![1].matchAll(/"([^"]*)"/g), (m) => m[1]).join("");
  const params = (url: string) => {
    const p = new URLSearchParams(url.split("?")[1]);
    p.delete("per_page");
    return Object.fromEntries([...p.entries()].sort());
  };
  expect(monitorUrl.split("?")[0]).toBe(defaultFeedUrl().split("?")[0]);
  expect(params(monitorUrl)).toEqual(params(defaultFeedUrl()));
  expect(params(monitorUrl)).toEqual({
    event_type: "status_change",
    page: "1",
    preset: "repec_top50",
    status: "revise_and_resubmit,accepted,published",
  });
});

describe("For You / Following view", () => {
  it("defaults to For You and reads feed=following", () => {
    expect(parseFeedView(new URLSearchParams())).toBe("for_you");
    expect(parseFeedView(new URLSearchParams("tab=all&feed=following"))).toBe("following");
    expect(parseFeedView(new URLSearchParams("feed=nonsense"))).toBe("for_you");
    expect(parseFeedView(new URLSearchParams("tab=all&feed=all"))).toBe("all");
  });

  it("maps old My Feed links (preset=following) to Following without keeping the preset", () => {
    const params = new URLSearchParams("tab=publications&preset=following");
    expect(parseFeedView(params)).toBe("following");
    expect(filtersFromParams(params)).toEqual({});
  });

  it("keeps For You requests identical to the default feed", () => {
    const params = new URLSearchParams();
    const url = buildPublicationsUrl(1, 20, feedRequestFilters(filtersFromParams(params), parseTab(null), "for_you"));
    expect(url).toBe(defaultFeedUrl());
  });

  it("drops the user's preset on All", () => {
    expect(feedRequestFilters({ preset: "top5_and_field", search: "trade" }, "all", "all")).toEqual({
      search: "trade",
    });
  });

  it("reads feed=tracked and requests tracked papers in place of the user's preset", () => {
    expect(parseFeedView(new URLSearchParams("tab=all&feed=tracked"))).toBe("tracked");
    expect(filtersFromParams(new URLSearchParams("tab=all&preset=tracked"))).toEqual({});
    expect(feedRequestFilters({ preset: "top5_and_field", search: "trade" }, "all", "tracked")).toEqual({
      preset: "tracked",
      search: "trade",
    });
  });

  it("requests followed researchers in place of the user's preset", () => {
    expect(feedRequestFilters({ preset: "top5_and_field", search: "trade" }, "all", "following")).toEqual({
      preset: "following",
      search: "trade",
    });
  });
});

describe("search in the feed URL", () => {
  it("reads ?q= and older ?search= links", () => {
    expect(filtersFromParams(new URLSearchParams("tab=all&q=minimum+wage")).search).toBe("minimum wage");
    expect(filtersFromParams(new URLSearchParams("tab=all&search=trade")).search).toBe("trade");
    expect(filtersFromParams(new URLSearchParams("tab=all&q=new&search=old")).search).toBe("new");
  });

  it("writes the search as ?q=", () => {
    const params = new URLSearchParams();
    setFilterParams(params, { search: "trade war", preset: "top5_journals" });
    expect(params.toString()).toBe("preset=top5_journals&q=trade+war");
  });

  it("caps a search from the URL at the length the API accepts", () => {
    const long = "x".repeat(150);
    expect(filtersFromParams(new URLSearchParams(`tab=all&q=${long}`)).search).toHaveLength(MAX_SEARCH_CHARS);
  });

  it("asks the API with its own parameter name", () => {
    expect(buildPublicationsUrl(1, 20, { search: "trade" })).toBe("/api/publications?page=1&per_page=20&search=trade");
  });
});
