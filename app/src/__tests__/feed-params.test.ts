import {
  buildPublicationsUrl,
  defaultFeedUrl,
  FEED_SECTIONS,
  FEED_VIEWS,
  feedRequestFilters,
  feedSection,
  filtersFromParams,
  MAX_SEARCH_CHARS,
  mergeTabFilters,
  NEW_PAPER_STAGES,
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

describe("feed labels", () => {
  it("name whose papers in the tabs: Everyone, Following, Tracked papers", () => {
    expect(FEED_VIEWS.map((v) => [v.key, v.label])).toEqual([
      ["everyone", "Everyone"],
      ["following", "Following"],
      ["tracked", "Tracked papers"],
    ]);
  });

  it("name the kind of update in the switch, with a single All", () => {
    expect(FEED_SECTIONS.map((s) => [s.key, s.label])).toEqual([
      ["publications", "Journal news"],
      ["new_papers", "New papers"],
      ["all", "All updates"],
    ]);
    const labels = [...FEED_VIEWS, ...FEED_SECTIONS].map((x) => x.label);
    expect(labels.filter((l) => /^all\b/i.test(l))).toEqual(["All updates"]);
  });

  it("name the narrower stages with the words on the cards' status pills", () => {
    expect(NEW_PAPER_STAGES).toEqual([
      { tab: "working_papers", label: "Working papers", chip: "Working papers only" },
      { tab: "work_in_progress", label: "Work in progress", chip: "Work in progress only" },
    ]);
  });
});

describe("kind of update (?tab=)", () => {
  it("maps each switch choice to the API's event type and statuses", () => {
    expect(mergeTabFilters({}, "publications")).toEqual({
      event_type: "status_change", status: "revise_and_resubmit,accepted,published",
    });
    expect(mergeTabFilters({}, "new_papers")).toEqual({
      event_type: "new_paper", status: "working_paper,work_in_progress",
    });
    expect(mergeTabFilters({}, "all")).toEqual({});
  });

  it("opens old Working Papers and Work in Progress links as New papers, narrowed as before", () => {
    expect(parseTab("working_papers")).toBe("working_papers");
    expect(parseTab("work_in_progress")).toBe("work_in_progress");
    expect(feedSection("working_papers")).toBe("new_papers");
    expect(feedSection("work_in_progress")).toBe("new_papers");
    expect(mergeTabFilters({}, "working_papers")).toEqual({ event_type: "new_paper", status: "working_paper" });
    expect(mergeTabFilters({}, "work_in_progress")).toEqual({ event_type: "new_paper", status: "work_in_progress" });
  });

  it("keeps Journal news (tab=publications) the default and unknown tabs on it", () => {
    expect(parseTab(null)).toBe("publications");
    expect(parseTab("nonsense")).toBe("publications");
    expect(feedSection("publications")).toBe("publications");
    expect(feedSection("all")).toBe("all");
  });
});

describe("whose papers (?feed=)", () => {
  it("defaults to Everyone and reads feed=following", () => {
    expect(parseFeedView(new URLSearchParams())).toBe("everyone");
    expect(parseFeedView(new URLSearchParams("tab=all&feed=following"))).toBe("following");
    expect(parseFeedView(new URLSearchParams("feed=nonsense"))).toBe("everyone");
  });

  it("opens old All links (feed=all) as Everyone without a preset, as All showed", () => {
    const params = new URLSearchParams("tab=all&feed=all&preset=top20&q=trade");
    expect(parseFeedView(params)).toBe("everyone");
    expect(filtersFromParams(params)).toEqual({ search: "trade" });
    // A bare feed=all link was every update, not the default Top-50 list.
    expect(filtersFromParams(new URLSearchParams("feed=all"))).toEqual({});
  });

  it("maps old My Feed links (preset=following) to Following without keeping the preset", () => {
    const params = new URLSearchParams("tab=publications&preset=following");
    expect(parseFeedView(params)).toBe("following");
    expect(filtersFromParams(params)).toEqual({});
  });

  it("keeps Everyone requests identical to the default feed", () => {
    const params = new URLSearchParams();
    const url = buildPublicationsUrl(1, 20, feedRequestFilters(filtersFromParams(params), parseTab(null), "everyone"));
    expect(url).toBe(defaultFeedUrl());
  });

  it("keeps the user's preset on Everyone", () => {
    expect(feedRequestFilters({ preset: "top5_and_field", search: "trade" }, "all", "everyone")).toEqual({
      preset: "top5_and_field",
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
