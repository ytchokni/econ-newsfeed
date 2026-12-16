/**
 * @jest-environment node
 */
import { createHmac } from "crypto";
import { readFileSync } from "fs";
import { join } from "path";
import { NextRequest } from "next/server";
import { encode, type JWT } from "next-auth/jwt";
import { buildAuthOptions } from "@/lib/auth-options";
import { backendTokenForSession, crossSiteRefusal } from "@/lib/me-proxy";
import { ABSOLUTE_SESSION_SECONDS, LEGACY_AUTH_TIME } from "@/lib/session-policy";

const SECRET = "test-nextauth-secret";
const KEY = "test-internal-key";
const SITE = "https://www.econnewsfeed.org";
const COOKIE = "__Secure-next-auth.session-token";
const fetchMock = jest.fn();
const saved = { ...process.env };

beforeEach(() => {
  jest.resetModules();
  fetchMock.mockReset();
  global.fetch = fetchMock as unknown as typeof fetch;
  process.env.NEXTAUTH_SECRET = SECRET;
  process.env.NEXTAUTH_URL = SITE;
  process.env.INTERNAL_API_KEY = KEY;
  process.env.API_INTERNAL_URL = "http://api:8000";
  jest.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  process.env = { ...saved };
  jest.restoreAllMocks();
});

const now = () => Math.floor(Date.now() / 1000);

async function sessionCookie(token: JWT = { sub: "user:7", sid: "sid-1", auth_time: now() - 60 }) {
  return `${COOKIE}=${await encode({ token, secret: SECRET })}`;
}

function request(
  path: string,
  { method = "GET", headers = {}, body }: { method?: string; headers?: Record<string, string>; body?: string } = {},
) {
  return new NextRequest(`${SITE}${path}`, {
    method,
    headers: { host: "www.econnewsfeed.org", "x-real-ip": "203.0.113.5", ...headers },
    body,
  });
}

const sameOrigin = { "sec-fetch-site": "same-origin", origin: SITE };

async function call(path: string, init: Parameters<typeof request>[1] = {}) {
  const { GET, POST, PATCH, DELETE } = await import("../app/api/me/[...path]/route");
  const handlers = { GET, POST, PATCH, DELETE } as Record<string, typeof GET>;
  const method = init.method ?? "GET";
  const segments = path.split("?")[0].replace(/^\/api\/me\//, "").split("/");
  return handlers[method](request(path, init), { params: Promise.resolve({ path: segments }) });
}

function upstream(status: number, body?: unknown, headers: Record<string, string> = {}) {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

function decodeBackendJwt(authorization: string) {
  const token = authorization.replace(/^Bearer /, "");
  const [header, payload, signature] = token.split(".");
  const expected = createHmac("sha256", SECRET).update(`${header}.${payload}`).digest("base64url");
  expect(signature).toBe(expected);
  return JSON.parse(Buffer.from(payload, "base64url").toString());
}

describe("/api/me proxy", () => {
  it("forwards a signed-in GET with a token minted from the session cookie", async () => {
    fetchMock.mockResolvedValue(upstream(200, { researcher_ids: [3] }));
    const res = await call("/api/me/following", { headers: { cookie: await sessionCookie(), ...sameOrigin } });

    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ researcher_ids: [3] });
    expect(res.headers.get("cache-control")).toBe("no-store");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://api:8000/api/users/following");
    const headers = init.headers as Record<string, string>;
    const claims = decodeBackendJwt(headers.Authorization);
    expect(claims).toEqual(expect.objectContaining({ sub: "user:7", sid: "sid-1" }));
    expect(typeof claims.exp).toBe("number");
    expect(headers["X-Internal-Api-Key"]).toBe(KEY);
    expect(headers["X-Visitor-IP"]).toBe("203.0.113.5");
    expect(headers["X-Visitor-Source"]).toBe("proxy");
  });

  it("refuses without a session and never calls the backend", async () => {
    const res = await call("/api/me/following", { headers: sameOrigin });
    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a forged or foreign cookie", async () => {
    const foreign = `${COOKIE}=${await encode({ token: { sub: "user:7" }, secret: "other-secret" })}`;
    const res = await call("/api/me/following", { headers: { cookie: foreign, ...sameOrigin } });
    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not accept a session token in an Authorization header instead of the cookie", async () => {
    const jwe = await encode({ token: { sub: "user:7", auth_time: now() }, secret: SECRET });
    const res = await call("/api/me/following", { headers: { authorization: `Bearer ${jwe}`, ...sameOrigin } });
    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("passes the backend's 401 through, so the page signs out", async () => {
    fetchMock.mockResolvedValue(upstream(401, { error: { code: "unauthorized", message: "revoked" } }));
    const res = await call("/api/me/notifications", { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(401);
  });

  it("follows and unfollows with same-origin requests", async () => {
    fetchMock.mockResolvedValue(upstream(204));
    const cookie = await sessionCookie();
    const follow = await call("/api/me/follow/42", { method: "POST", headers: { cookie, ...sameOrigin } });
    expect(follow.status).toBe(204);
    expect(await follow.text()).toBe("");
    const unfollow = await call("/api/me/follow/42", { method: "DELETE", headers: { cookie, ...sameOrigin } });
    expect(unfollow.status).toBe(204);
    expect(fetchMock.mock.calls.map(([url, init]) => [url, init.method])).toEqual([
      ["http://api:8000/api/users/follow/42", "POST"],
      ["http://api:8000/api/users/follow/42", "DELETE"],
    ]);
    expect(fetchMock.mock.calls[0][1].body).toBeUndefined();
  });

  it("saves notification preferences with a JSON body", async () => {
    fetchMock.mockResolvedValue(upstream(200, { digest_enabled: true }));
    const res = await call("/api/me/notifications", {
      method: "PATCH",
      headers: { cookie: await sessionCookie(), ...sameOrigin, "content-type": "application/json" },
      body: JSON.stringify({ digest_enabled: true }),
    });
    expect(res.status).toBe(200);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://api:8000/api/users/notifications");
    expect(init.method).toBe("PATCH");
    expect(init.body).toBe('{"digest_enabled":true}');
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
  });

  it("forwards the Following feed query to /api/publications", async () => {
    fetchMock.mockResolvedValue(upstream(200, { items: [], total: 0, page: 1, per_page: 20, pages: 0 }));
    const res = await call("/api/me/feed?page=1&per_page=20&preset=following", {
      headers: { cookie: await sessionCookie(), ...sameOrigin },
    });
    expect(res.status).toBe(200);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://api:8000/api/publications?page=1&per_page=20&preset=following",
    );
  });

  it("forwards the Tracked feed and tracked-paper calls", async () => {
    fetchMock.mockResolvedValue(upstream(200, { items: [], total: 0, page: 1, per_page: 20, pages: 0 }));
    const cookie = await sessionCookie();
    expect((await call("/api/me/feed?preset=tracked", { headers: { cookie, ...sameOrigin } })).status).toBe(200);
    fetchMock.mockImplementation(async () => upstream(200, { paper_ids: [5], max: 500 }));
    expect((await call("/api/me/tracked-papers", { headers: { cookie, ...sameOrigin } })).status).toBe(200);
    expect((await call("/api/me/tracked-papers/details", { headers: { cookie, ...sameOrigin } })).status).toBe(200);
    fetchMock.mockResolvedValue(upstream(409, { error: { code: "conflict", message: "limit" } }));
    const full = await call("/api/me/tracked-papers/5", { method: "POST", headers: { cookie, ...sameOrigin } });
    expect(full.status).toBe(409);
    fetchMock.mockResolvedValue(upstream(204));
    expect((await call("/api/me/tracked-papers/5", { method: "DELETE", headers: { cookie, ...sameOrigin } })).status).toBe(204);
    expect(fetchMock.mock.calls.map(([url, init]) => [url, init.method])).toEqual([
      ["http://api:8000/api/publications?preset=tracked", "GET"],
      ["http://api:8000/api/users/tracked-papers", "GET"],
      ["http://api:8000/api/users/tracked-papers/details", "GET"],
      ["http://api:8000/api/users/tracked-papers/5", "POST"],
      ["http://api:8000/api/users/tracked-papers/5", "DELETE"],
    ]);
  });

  it("takes a .bib import of up to 1 MiB, and small bodies elsewhere", async () => {
    const cookie = await sessionCookie();
    const json = { ...sameOrigin, cookie, "content-type": "application/json" };
    const bib = JSON.stringify({ bibtex: "x".repeat(900_000) });
    fetchMock.mockImplementation(async () => upstream(200, { entries: 0, matched: [], unmatched: [] }));
    const ok = await call("/api/me/tracked-papers/import/preview", { method: "POST", headers: json, body: bib });
    expect(ok.status).toBe(200);
    expect(fetchMock.mock.calls[0][0]).toBe("http://api:8000/api/users/tracked-papers/import/preview");
    expect(fetchMock.mock.calls[0][1].body).toBe(bib);

    const huge = JSON.stringify({ bibtex: "x".repeat(1024 * 1024) });
    const tooBig = await call("/api/me/tracked-papers/import/preview", { method: "POST", headers: json, body: huge });
    expect(tooBig.status).toBe(413);

    const bulk = await call("/api/me/tracked-papers/bulk", {
      method: "POST", headers: json, body: JSON.stringify({ paper_ids: [1, 2] }),
    });
    expect(bulk.status).toBe(200);
    const bigPrefs = await call("/api/me/notifications", {
      method: "PATCH", headers: json, body: JSON.stringify({ pad: "x".repeat(100_000) }),
    });
    expect(bigPrefs.status).toBe(413);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("passes a rate-limited .bib preview through with Retry-After", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ error: { code: "rate_limit_exceeded" } }), {
        status: 429,
        statusText: "Too Many Requests",
        headers: { "content-type": "application/json", "retry-after": "60" },
      }),
    );
    const res = await call("/api/me/tracked-papers/import/preview", {
      method: "POST",
      headers: { cookie: await sessionCookie(), ...sameOrigin, "content-type": "application/json" },
      body: JSON.stringify({ bibtex: "@article{a, title={T}}" }),
    });
    expect(res.status).toBe(429);
    expect(res.statusText).toBe("Too Many Requests");
    expect(res.headers.get("retry-after")).toBe("60");
  });

  it("refuses a cross-site Track", async () => {
    const res = await call("/api/me/tracked-papers/5", {
      method: "POST",
      headers: { cookie: await sessionCookie(), "sec-fetch-site": "cross-site", origin: "https://evil.example" },
    });
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["a repeated preset", "?preset=following&preset=top20"],
    ["a repeated preset, allowed value last", "?preset=top20&preset=following"],
    ["a percent-encoded repeat of the name", "?preset=following&pre%73et=top20"],
    ["a repeated filter", "?preset=following&page=1&page=2"],
    ["an unknown parameter", "?preset=following&foo=1"],
    // No date filter: a paper's history is not published.
    ["a date filter", "?preset=following&since=2026-01-01"],
  ])("refuses the feed with %s, before minting a token", async (_label, query) => {
    const res = await call(`/api/me/feed${query}`, { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("forwards a feed query it rebuilt from what the client sends", async () => {
    const { buildPublicationsUrl } = await import("@/lib/feed-params");
    const { personalFeedUrl } = await import("@/lib/api");
    const url = personalFeedUrl(
      buildPublicationsUrl(2, 20, {
        preset: "tracked", status: "accepted,published", institution: "MIT", year: "2026",
        search: "trade & tariffs", event_type: "status_change", jel_code: "F",
        researcher_id: "1,2", journal: "Journal of Political Economy",
      }),
    );
    fetchMock.mockResolvedValue(upstream(200, { items: [], total: 0, page: 2, per_page: 20, pages: 0 }));
    const res = await call(url, { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(200);
    expect(fetchMock.mock.calls[0][0]).toBe(`http://api:8000/api/publications?${url.split("?")[1]}`);
  });

  it("refuses a query on routes that take none", async () => {
    const res = await call("/api/me/following?preset=top20", { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("only proxies the personal feeds, not other publication queries", async () => {
    const res = await call("/api/me/feed?preset=has_top5", { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("signs out everywhere through the proxy", async () => {
    fetchMock.mockResolvedValue(upstream(204));
    const res = await call("/api/me/sessions/revoke-all", {
      method: "POST",
      headers: { cookie: await sessionCookie(), ...sameOrigin },
    });
    expect(res.status).toBe(204);
    expect(fetchMock.mock.calls[0][0]).toBe("http://api:8000/api/users/sessions/revoke-all");
  });

  it.each([
    ["/api/me/sessions/end", "POST"],
    ["/api/me/../admin/scrape", "POST"],
    ["/api/me/follow/abc", "POST"],
    ["/api/me/unsubscribe", "POST"],
  ])("refuses unknown paths (%s)", async (path, method) => {
    const res = await call(path, { method, headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(404);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a method the route does not take", async () => {
    const res = await call("/api/me/following", { method: "DELETE", headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(405);
    expect(res.headers.get("allow")).toBe("GET");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("passes rate limits through with Retry-After", async () => {
    fetchMock.mockResolvedValue(upstream(429, { error: { code: "rate_limit_exceeded" } }, { "retry-after": "30" }));
    const res = await call("/api/me/following", { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(429);
    expect(res.headers.get("retry-after")).toBe("30");
  });

  it("answers 502 when the backend cannot be reached", async () => {
    fetchMock.mockRejectedValue(new TypeError("fetch failed"));
    const res = await call("/api/me/following", { headers: { cookie: await sessionCookie(), ...sameOrigin } });
    expect(res.status).toBe(502);
  });
});

describe("/api/me cross-site protection", () => {
  it.each([
    ["Sec-Fetch-Site cross-site", { "sec-fetch-site": "cross-site", origin: "https://evil.example" }],
    ["Sec-Fetch-Site same-site", { "sec-fetch-site": "same-site", origin: "https://evil.econnewsfeed.org" }],
    ["a foreign Origin without Fetch Metadata", { origin: "https://evil.example" }],
    ["a look-alike Origin", { origin: "https://www.econnewsfeed.org.evil.example" }],
    ["no Origin and no Fetch Metadata", {}],
  ])("refuses a POST with %s", async (_label, headers) => {
    const res = await call("/api/me/follow/42", {
      method: "POST",
      headers: { cookie: await sessionCookie(), ...headers },
    });
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a cross-site form post (text/plain body) even from this origin's headers", async () => {
    const res = await call("/api/me/notifications", {
      method: "PATCH",
      headers: { cookie: await sessionCookie(), ...sameOrigin, "content-type": "text/plain" },
      body: '{"digest_enabled":false}',
    });
    expect(res.status).toBe(415);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a cross-site GET too", async () => {
    const res = await call("/api/me/following", {
      headers: { cookie: await sessionCookie(), "sec-fetch-site": "cross-site" },
    });
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("accepts a POST from an older browser whose Origin names this host", async () => {
    fetchMock.mockResolvedValue(upstream(204));
    const res = await call("/api/me/follow/42", {
      method: "POST",
      headers: { cookie: await sessionCookie(), origin: SITE },
    });
    expect(res.status).toBe(204);
  });

  it("decides by Fetch Metadata first, then Origin", () => {
    const h = (o: Record<string, string>) => new Headers({ host: "www.econnewsfeed.org", ...o });
    expect(crossSiteRefusal("POST", h({ "sec-fetch-site": "same-origin" }))).toBeNull();
    expect(crossSiteRefusal("POST", h({ "sec-fetch-site": "none" }))).not.toBeNull();
    expect(crossSiteRefusal("GET", h({ "sec-fetch-site": "none" }))).toBeNull();
    expect(crossSiteRefusal("GET", h({}))).toBeNull();
    expect(crossSiteRefusal("DELETE", h({ origin: "null" }))).not.toBeNull();
    // Behind Caddy the forwarded host counts as this host too.
    expect(
      crossSiteRefusal("POST", new Headers({ host: "127.0.0.1:3000", "x-forwarded-host": "www.econnewsfeed.org", origin: SITE })),
    ).toBeNull();
  });
});

describe("backend token for a session", () => {
  it("applies the sign-in age limit the jwt callback applies", () => {
    const t = now();
    expect(backendTokenForSession(null, SECRET)).toBeNull();
    expect(backendTokenForSession({ sid: "x" }, SECRET)).toBeNull();
    expect(backendTokenForSession({ sub: "user:7", auth_time: t }, "")).toBeNull();
    expect(backendTokenForSession({ sub: "user:7", auth_time: t - ABSOLUTE_SESSION_SECONDS - 1 }, SECRET, t)).toBeNull();
    const legacy = backendTokenForSession({ sub: "user:7" }, SECRET, LEGACY_AUTH_TIME + 10);
    expect(decodeBackendJwt(`Bearer ${legacy}`).auth_time).toBe(LEGACY_AUTH_TIME);
  });
});

describe("session object", () => {
  it("no longer carries a backend token for page JavaScript", async () => {
    const options = buildAuthOptions({ signInRemember: true }, SECRET);
    const sessionCallback = options.callbacks!.session! as unknown as (p: unknown) => Promise<{ user?: unknown }>;
    const session = await sessionCallback({
      session: { user: { name: "A", email: "a@example.test" }, expires: "2031-01-01T00:00:00.000Z" },
      token: { sub: "user:7", sid: "sid-1", auth_time: now(), remember: true },
    });
    expect(session.user).toEqual({ name: "A", email: "a@example.test", id: "user:7" });
    expect(JSON.stringify(session)).not.toMatch(/accessToken|eyJ/);
  });
});

describe("routing", () => {
  it("leaves /api/me/ out of the backend rewrite and the API proxy matcher", async () => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    const { pathToRegexp } = require("next/dist/compiled/path-to-regexp");
    const nextConfig = readFileSync(join(__dirname, "../../next.config.mjs"), "utf-8");
    const source = nextConfig.match(/source: "(\/api\/:path[^"]+)"/)![1];
    const { config } = await import("../proxy");
    expect(config.matcher[0]).toBe(source);
    const rewritten = pathToRegexp(source, [], {});
    expect(rewritten.test("/api/me/follow/1")).toBe(false);
    expect(rewritten.test("/api/me/feed")).toBe(false);
    expect(rewritten.test("/api/auth/session")).toBe(false);
    // Everything else still reaches the backend, including the token-free
    // unsubscribe links and paths that merely start with "me".
    expect(rewritten.test("/api/users/unsubscribe")).toBe(true);
    expect(rewritten.test("/api/metrics")).toBe(true);
    expect(rewritten.test("/api/publications")).toBe(true);
  });
});
