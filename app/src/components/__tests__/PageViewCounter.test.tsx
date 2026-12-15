import { act, render } from "@testing-library/react";
import { StrictMode } from "react";
import PageViewCounter, { TITLE_DELAY_MS } from "../PageViewCounter";
import { countUrl, externalReferrer, statsEndpoint } from "@/lib/page-view";

let mockPathname = "/";
jest.mock("next/navigation", () => ({ usePathname: () => mockPathname }));

const fetchMock = jest.fn<Promise<Response>, [string, RequestInit?]>(() => Promise.resolve(new Response(null)));
const ENV = process.env.NEXT_PUBLIC_STATS_ENDPOINT;

function sentPaths(): string[] {
  return fetchMock.mock.calls.map(([url]) => new URL(String(url), "https://example.org").searchParams.get("p")!);
}

function sentParams(i: number): URLSearchParams {
  const [url] = fetchMock.mock.calls[i] as unknown as [string];
  return new URL(url, "https://example.org").searchParams;
}

function renderAt(path: string, options?: { strict?: boolean }) {
  mockPathname = path;
  const ui = options?.strict ? <StrictMode><PageViewCounter /></StrictMode> : <PageViewCounter />;
  const result = render(ui);
  return {
    ...result,
    navigate(next: string, title?: string) {
      mockPathname = next;
      if (title !== undefined) document.title = title;
      result.rerender(options?.strict ? <StrictMode><PageViewCounter /></StrictMode> : <PageViewCounter />);
    },
  };
}

beforeEach(() => {
  jest.useFakeTimers();
  fetchMock.mockClear();
  global.fetch = fetchMock as unknown as typeof fetch;
  process.env.NEXT_PUBLIC_STATS_ENDPOINT = "/stats/count";
  document.title = "Econ Newsfeed";
  Object.defineProperty(navigator, "doNotTrack", { value: null, configurable: true });
  Object.defineProperty(navigator, "globalPrivacyControl", { value: undefined, configurable: true });
  Object.defineProperty(navigator, "webdriver", { value: false, configurable: true });
  window.history.replaceState(null, "", "/");
});

afterEach(() => {
  jest.useRealTimers();
  process.env.NEXT_PUBLIC_STATS_ENDPOINT = ENV;
});

describe("PageViewCounter", () => {
  it("sends nothing without NEXT_PUBLIC_STATS_ENDPOINT", () => {
    delete process.env.NEXT_PUBLIC_STATS_ENDPOINT;
    const page = renderAt("/");
    page.navigate("/researchers");
    act(() => jest.advanceTimersByTime(5000));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("renders nothing", () => {
    const { container } = renderAt("/");
    expect(container).toBeEmptyDOMElement();
  });

  it("counts the first page at once, same-origin and without cookies", () => {
    renderAt("/papers/12");
    expect(sentPaths()).toEqual(["/papers/12"]);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url.startsWith("/stats/count?")).toBe(true);
    expect(init).toMatchObject({ method: "POST", keepalive: true, credentials: "omit", mode: "same-origin" });
    expect(sentParams(0).get("t")).toBe("Econ Newsfeed");
  });

  it("never sends the query string", () => {
    window.history.replaceState(null, "", "/unsubscribe?token=secret");
    renderAt("/unsubscribe");
    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).not.toContain("secret");
    expect(sentParams(0).get("p")).toBe("/unsubscribe");
  });

  it("counts a client navigation once, with the new page's title", () => {
    const page = renderAt("/");
    page.navigate("/researchers/7", "Jane Doe | Econ Newsfeed");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    act(() => jest.advanceTimersByTime(TITLE_DELAY_MS));
    expect(sentPaths()).toEqual(["/", "/researchers/7"]);
    expect(sentParams(1).get("t")).toBe("Jane Doe | Econ Newsfeed");
    expect(sentParams(1).get("r")).toBeNull();
  });

  it("leaves out a title that has not changed yet", () => {
    const page = renderAt("/");
    page.navigate("/about");
    act(() => jest.advanceTimersByTime(TITLE_DELAY_MS));
    expect(sentParams(1).get("p")).toBe("/about");
    expect(sentParams(1).get("t")).toBeNull();
  });

  it("does not count the feed's replaceState filter changes", () => {
    const page = renderAt("/");
    for (const q of ["?status=published", "?status=published&field=E", "?q=labor"]) {
      window.history.replaceState(null, "", `/${q}`);
      page.navigate("/");
    }
    act(() => jest.advanceTimersByTime(5000));
    expect(sentPaths()).toEqual(["/"]);
  });

  it("sends a pending view when the next navigation comes first", () => {
    const page = renderAt("/");
    page.navigate("/researchers");
    page.navigate("/researchers/3");
    expect(sentPaths()).toEqual(["/", "/researchers"]);
    act(() => jest.advanceTimersByTime(TITLE_DELAY_MS));
    expect(sentPaths()).toEqual(["/", "/researchers", "/researchers/3"]);
  });

  it("sends a pending view when the page is hidden", () => {
    const page = renderAt("/");
    page.navigate("/about");
    act(() => { window.dispatchEvent(new Event("pagehide")); });
    expect(sentPaths()).toEqual(["/", "/about"]);
    act(() => jest.advanceTimersByTime(TITLE_DELAY_MS));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("never counts /admin, and counts the page again after it", () => {
    const page = renderAt("/admin");
    page.navigate("/admin/health");
    page.navigate("/");
    act(() => jest.advanceTimersByTime(TITLE_DELAY_MS));
    expect(sentPaths()).toEqual(["/"]);
  });

  it.each([
    ["Do Not Track", "doNotTrack", "1"],
    ["Global Privacy Control", "globalPrivacyControl", true],
    ["an automated browser", "webdriver", true],
  ])("sends nothing for %s", (_label, prop, value) => {
    Object.defineProperty(navigator, prop, { value, configurable: true });
    const page = renderAt("/");
    page.navigate("/about");
    act(() => jest.advanceTimersByTime(5000));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("sends the external referrer on the first view only, without its query", () => {
    Object.defineProperty(document, "referrer", { value: "https://www.google.com/search?q=x", configurable: true });
    const page = renderAt("/");
    page.navigate("/about", "About");
    act(() => jest.advanceTimersByTime(TITLE_DELAY_MS));
    expect(sentParams(0).get("r")).toBe("https://www.google.com/search");
    expect(sentParams(1).get("r")).toBeNull();
    Object.defineProperty(document, "referrer", { value: "", configurable: true });
  });

  it("counts the first page once under StrictMode", () => {
    renderAt("/", { strict: true });
    act(() => jest.advanceTimersByTime(5000));
    expect(sentPaths()).toEqual(["/"]);
  });
});

describe("page-view helpers", () => {
  it("accepts only a same-origin path as the endpoint", () => {
    expect(statsEndpoint("/stats/count")).toBe("/stats/count");
    expect(statsEndpoint(" /stats/count ")).toBe("/stats/count");
    for (const bad of [undefined, "", "stats/count", "//evil.example/count", "/\\evil", "https://stats.example.org/count", "/stats/count?x=1"]) {
      expect(statsEndpoint(bad)).toBeNull();
    }
  });

  it("drops internal and non-http referrers", () => {
    expect(externalReferrer("", "https://www.econnewsfeed.org")).toBe("");
    expect(externalReferrer("https://www.econnewsfeed.org/papers/1", "https://www.econnewsfeed.org")).toBe("");
    expect(externalReferrer("android-app://com.google.android.gm/", "https://www.econnewsfeed.org")).toBe("");
    expect(externalReferrer("not a url", "https://www.econnewsfeed.org")).toBe("");
    expect(externalReferrer("https://scholar.google.com/x?q=1#y", "https://www.econnewsfeed.org")).toBe("https://scholar.google.com/x");
  });

  it("builds the GoatCounter count URL", () => {
    expect(countUrl("/stats/count", { path: "/papers/1", title: "A & B" })).toBe("/stats/count?p=%2Fpapers%2F1&t=A+%26+B");
    expect(countUrl("/stats/count", { path: "/" })).toBe("/stats/count?p=%2F");
  });
});
