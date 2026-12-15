/** @jest-environment node */
import { NextRequest } from "next/server";

jest.mock("next/headers", () => ({
  headers: jest.fn(async () => new Headers({ "x-real-ip": "198.51.100.77" })),
}));
jest.mock("../app/researchers/[id]/ResearcherDetailContent", () => ({
  __esModule: true, default: () => null,
}));
jest.mock("../app/papers/[id]/PaperDetailContent", () => ({
  __esModule: true, default: () => null,
}));

const KEY = "test-internal-key";
const originalKey = process.env.INTERNAL_API_KEY;

function apiRequest(headers: Record<string, string> = {}) {
  return new NextRequest("https://www.econnewsfeed.org/api/publications?page=1", { headers });
}

function forwarded(response: Response, name: string): string | null {
  // NextResponse.next({ request: { headers } }) encodes upstream request headers this way.
  return response.headers.get(`x-middleware-request-${name}`);
}

beforeEach(() => {
  jest.resetModules();
  jest.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  if (originalKey === undefined) delete process.env.INTERNAL_API_KEY;
  else process.env.INTERNAL_API_KEY = originalKey;
  jest.restoreAllMocks();
});

describe("proxy", () => {
  it("adds the internal key and the Vercel-reported visitor IP to proxied API calls", async () => {
    process.env.INTERNAL_API_KEY = KEY;
    const { proxy } = await import("../proxy");
    const res = proxy(apiRequest({
      "x-real-ip": "203.0.113.5",
      "x-forwarded-for": "203.0.113.5",
      "user-agent": "Mozilla/5.0",
    }));
    expect(forwarded(res, "x-internal-api-key")).toBe(KEY);
    expect(forwarded(res, "x-visitor-ip")).toBe("203.0.113.5");
    expect(forwarded(res, "x-visitor-source")).toBe("proxy");
    // Other request headers still travel with the rewrite.
    expect(forwarded(res, "user-agent")).toBe("Mozilla/5.0");
    expect(res.headers.get("x-middleware-override-headers")).toContain("x-internal-api-key");
  });

  it("overwrites visitor headers a client tried to supply", async () => {
    process.env.INTERNAL_API_KEY = KEY;
    const { proxy } = await import("../proxy");
    const res = proxy(apiRequest({
      "x-real-ip": "203.0.113.5",
      "x-visitor-ip": "6.6.6.6",
      "x-visitor-source": "ssr",
      "x-internal-api-key": "guess",
    }));
    expect(forwarded(res, "x-visitor-ip")).toBe("203.0.113.5");
    expect(forwarded(res, "x-visitor-source")).toBe("proxy");
    expect(forwarded(res, "x-internal-api-key")).toBe(KEY);
  });

  it("passes requests through unchanged when INTERNAL_API_KEY is unset", async () => {
    delete process.env.INTERNAL_API_KEY;
    const { proxy } = await import("../proxy");
    const res = proxy(apiRequest({ "x-real-ip": "203.0.113.5" }));
    expect(res.headers.get("x-middleware-next")).toBe("1");
    expect(res.headers.get("x-middleware-override-headers")).toBeNull();
    expect(forwarded(res, "x-internal-api-key")).toBeNull();
    expect(console.warn).toHaveBeenCalledTimes(1);
  });

  it("matches the /api rewrite plus a catch-all for page CSPs", async () => {
    const { readFileSync } = await import("fs");
    const { join } = await import("path");
    const { config } = await import("../proxy");
    const nextConfig = readFileSync(join(__dirname, "../../next.config.mjs"), "utf-8");
    // The first matcher is the same path as the /api rewrite in next.config.mjs.
    expect(nextConfig).toContain(`source: "${config.matcher[0]}"`);
    // The second is a catch-all so every HTML page gets a CSP. It excludes API
    // and static assets but still covers the detail routes (proven by the
    // detail-page rate-limit tests below).
    const pageMatcher = config.matcher[1];
    expect(pageMatcher).toMatch(/^\/\(\(\?!api\//);
    expect(pageMatcher).not.toContain("papers");
    expect(pageMatcher).not.toContain("researchers");
  });
});

function pageRequest(path: string, headers: Record<string, string> = {}) {
  return new NextRequest(`https://www.econnewsfeed.org${path}`, { headers });
}

describe("proxy on detail pages", () => {
  it("lets a visitor through, unchanged, up to the per-minute limit, then answers 429", async () => {
    process.env.INTERNAL_API_KEY = KEY;
    const { proxy } = await import("../proxy");
    const { DETAIL_PAGE_LIMITS } = await import("../lib/page-rate-limit");
    const perMinute = DETAIL_PAGE_LIMITS[0].limit;
    for (let i = 0; i < perMinute; i++) {
      const res = proxy(pageRequest(`/papers/${i + 1}`, { "x-real-ip": "203.0.113.9" }));
      expect(res.status).toBe(200);
      expect(res.headers.get("x-middleware-next")).toBe("1");
      // Pages never get the internal key: it is only for /api rewrites.
      expect(forwarded(res, "x-internal-api-key")).toBeNull();
    }
    const blocked = proxy(pageRequest("/researchers/5", { "x-real-ip": "203.0.113.9" }));
    expect(blocked.status).toBe(429);
    expect(Number(blocked.headers.get("retry-after"))).toBeGreaterThan(0);
    expect(blocked.headers.get("cache-control")).toBe("no-store");
    proxy(pageRequest("/researchers/6", { "x-real-ip": "203.0.113.9" }));
    expect(console.warn).toHaveBeenCalledTimes(1); // one line, not one per refusal
    // Another visitor is unaffected, and so are API calls of the limited one.
    expect(proxy(pageRequest("/papers/1", { "x-real-ip": "203.0.113.10" })).status).toBe(200);
    expect(proxy(apiRequest({ "x-real-ip": "203.0.113.9" })).status).toBe(200);
  });

  it("does not limit requests that carry no visitor IP", async () => {
    const { proxy } = await import("../proxy");
    for (let i = 0; i < 200; i++) {
      expect(proxy(pageRequest("/papers/1")).status).toBe(200);
    }
  });
});

describe("FixedWindowLimiter", () => {
  it("enforces every window and resets each when it ends", async () => {
    const { FixedWindowLimiter } = await import("../lib/page-rate-limit");
    const limiter = new FixedWindowLimiter([
      { limit: 2, windowMs: 1000 },
      { limit: 3, windowMs: 10_000 },
    ]);
    expect(limiter.hit("a", 0).allowed).toBe(true);
    expect(limiter.hit("a", 100).allowed).toBe(true);
    expect(limiter.hit("a", 200)).toEqual({ allowed: false, retryAfterSeconds: 1, log: true });
    expect(limiter.hit("a", 300).log).toBe(false); // one log line a minute per visitor
    expect(limiter.hit("a", 1000).allowed).toBe(true); // new second, third of ten
    expect(limiter.hit("a", 2000)).toEqual({ allowed: false, retryAfterSeconds: 8, log: false });
    expect(limiter.hit("a", 60_200).log).toBe(false); // allowed again: new windows
    expect(limiter.hit("a", 10_000).allowed).toBe(true);
  });

  it("stays bounded: sweeps expired visitors, then drops the oldest", async () => {
    const { FixedWindowLimiter } = await import("../lib/page-rate-limit");
    const limiter = new FixedWindowLimiter([{ limit: 1, windowMs: 1000 }], 3);
    limiter.hit("a", 0);
    limiter.hit("b", 0);
    limiter.hit("c", 0);
    limiter.hit("d", 5000); // a, b, c expired and swept
    expect(limiter.size).toBe(1);
    limiter.hit("e", 5000);
    limiter.hit("f", 5000);
    limiter.hit("g", 5000); // full of live entries: d is dropped
    expect(limiter.size).toBe(3);
    expect(limiter.hit("d", 5100).allowed).toBe(true);
  });
});

describe("visitorIp", () => {
  it("prefers x-real-ip, then the first x-forwarded-for entry", async () => {
    const { visitorIp } = await import("../lib/internal-api");
    expect(visitorIp(new Headers({ "x-real-ip": "1.1.1.1", "x-forwarded-for": "2.2.2.2" }))).toBe("1.1.1.1");
    expect(visitorIp(new Headers({ "x-forwarded-for": "2.2.2.2, 3.3.3.3" }))).toBe("2.2.2.2");
    expect(visitorIp(new Headers())).toBe("unknown");
  });
});

describe("server-rendered detail pages", () => {
  beforeEach(() => {
    delete process.env.API_INTERNAL_URL;
    global.fetch = jest.fn().mockResolvedValue({
      ok: true, status: 200, json: async () => ({ id: 42, first_name: "A", last_name: "B", title: "T", authors: [] }),
    });
  });

  // Reading request headers would make every hit a fresh render; the pages
  // are cached for everyone (ISR), so their fetches name no visitor.
  it.each([
    ["researchers", "http://localhost:8000/api/researchers/42"],
    ["papers", "http://localhost:8000/api/publications/42?include_history=true"],
  ])("send only the internal key from %s pages, never visitor headers", async (kind, url) => {
    process.env.INTERNAL_API_KEY = KEY;
    const nextHeaders = await import("next/headers");
    const { default: Page } = await import(`../app/${kind}/[id]/page`);
    await Page({ params: Promise.resolve({ id: "42" }) });
    expect(global.fetch).toHaveBeenCalledWith(
      url,
      expect.objectContaining({ headers: { "X-Internal-Api-Key": KEY }, next: { revalidate: 3600 } }),
    );
    expect(nextHeaders.headers).not.toHaveBeenCalled();
  });

  it.each(["researchers", "papers"])("make %s pages cacheable (ISR, any id on demand)", async (kind) => {
    const mod = await import(`../app/${kind}/[id]/page`);
    expect(mod.revalidate).toBe(3600);
    expect(mod.dynamicParams).toBe(true);
    expect(mod.generateStaticParams()).toEqual([]);
  });

  it("send no extra headers without INTERNAL_API_KEY", async () => {
    delete process.env.INTERNAL_API_KEY;
    const { default: Page } = await import("../app/papers/[id]/page");
    await Page({ params: Promise.resolve({ id: "42" }) });
    expect(global.fetch).toHaveBeenCalledWith(
      "http://localhost:8000/api/publications/42?include_history=true",
      expect.objectContaining({ headers: {} }),
    );
  });

  it("fail instead of returning 404 when the backend rate-limits the render", async () => {
    process.env.INTERNAL_API_KEY = KEY;
    global.fetch = jest.fn().mockResolvedValue({ ok: false, status: 429, json: async () => ({}) });
    const { default: Page } = await import("../app/papers/[id]/page");
    await expect(Page({ params: Promise.resolve({ id: "42" }) })).rejects.toThrow("Backend returned 429");
  });
});

describe("backendHeaders (sitemap and other visitor-less calls)", () => {
  it("send only the key, so the backend treats them as the frontend itself", async () => {
    const { backendHeaders } = await import("../lib/server-api");
    expect(backendHeaders({ INTERNAL_API_KEY: KEY } as unknown as NodeJS.ProcessEnv)).toEqual({ "X-Internal-Api-Key": KEY });
    expect(backendHeaders({} as NodeJS.ProcessEnv)).toEqual({});
  });
});

describe("fetchBackend caching", () => {
  beforeEach(() => {
    global.fetch = jest.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) });
  });

  it("caches every fetch for the given time", async () => {
    process.env.INTERNAL_API_KEY = KEY;
    const { fetchBackend } = await import("../lib/server-api");
    await fetchBackend("/api/sitemap", 3600);
    const init = (global.fetch as jest.Mock).mock.calls[0][1];
    expect(init.next).toEqual({ revalidate: 3600 });
    expect(init.cache).toBeUndefined();
  });
});
