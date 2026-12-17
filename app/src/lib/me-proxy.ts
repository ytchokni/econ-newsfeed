/**
 * Backend-for-frontend for the signed-in API calls (/api/me/*).
 *
 * The browser never holds a backend API token. It calls /api/me/... with its
 * NextAuth session cookie (httpOnly, SameSite=Lax); this handler reads the
 * session on the server, mints the short HS256 token the backend verifies
 * (backend/auth.py, unchanged) and forwards the call to API_INTERNAL_URL with
 * the internal key and the visitor's IP. Script injected into a page can still
 * act as the visitor while the page is open, but it can no longer copy a token
 * that keeps working elsewhere.
 *
 * Because these calls now authenticate by cookie, a mutating request must come
 * from this site itself: it needs `Sec-Fetch-Site: same-origin` or, from a
 * browser that does not send that header, an `Origin` naming this host, and a
 * body, if any, must be JSON. Cross-site requests are refused for every method.
 *
 * Only the routes below are forwarded; anything else is a 404 here, so the
 * minted token never reaches another backend path.
 */
import type { NextRequest } from "next/server";
import { getToken, type JWT } from "next-auth/jwt";
import { encodeBackendJwt } from "@/lib/backend-jwt";
import { isSecureRequest } from "@/lib/auth-route";
import { internalApiHeaders, visitorIp } from "@/lib/internal-api";
import { ABSOLUTE_SESSION_SECONDS, LEGACY_AUTH_TIME, sessionCookieName } from "@/lib/session-policy";

export const ME_PREFIX = "/api/me";

export interface MeRoute {
  /** The path after /api/me/. */
  pattern: RegExp;
  methods: readonly string[];
  /** The backend path; {1}, {2}... are the pattern's capture groups. */
  backend: string;
  /** Query parameters that must be present, with one of these values. */
  requiredQuery?: Record<string, readonly string[]>;
  /** Other query parameters the route takes. Anything else is refused. */
  optionalQuery?: readonly string[];
  /** Largest request body accepted (bytes); DEFAULT_MAX_BODY_BYTES if unset. */
  maxBodyBytes?: number;
}

/** Small JSON bodies (a preference, a list of ids) fit easily. */
export const DEFAULT_MAX_BODY_BYTES = 64 * 1024;
/**
 * A .bib file sent for import (#391). Caddy refuses request bodies over 1 MB
 * before they get here; this only keeps the proxy from reading anything larger.
 */
export const BIB_IMPORT_MAX_BODY_BYTES = 1024 * 1024;

const ID = "(\\d{1,12})";

/**
 * Every signed-in call the site makes. Anything not listed is a 404 here.
 * A new /api/users endpoint the browser needs must be added below (the tests
 * in me-proxy-allowlist.test.ts fail until it is, or until it is listed there
 * as not called from the browser).
 */
export const ME_ROUTES: readonly MeRoute[] = [
  { pattern: /^following$/, methods: ["GET"], backend: "/api/users/following" },
  { pattern: new RegExp(`^follow/${ID}$`), methods: ["POST", "DELETE"], backend: "/api/users/follow/{1}" },
  { pattern: /^tracked-papers$/, methods: ["GET"], backend: "/api/users/tracked-papers" },
  { pattern: /^tracked-papers\/details$/, methods: ["GET"], backend: "/api/users/tracked-papers/details" },
  {
    pattern: /^tracked-papers\/import\/preview$/,
    methods: ["POST"],
    backend: "/api/users/tracked-papers/import/preview",
    maxBodyBytes: BIB_IMPORT_MAX_BODY_BYTES,
  },
  { pattern: /^tracked-papers\/bulk$/, methods: ["POST"], backend: "/api/users/tracked-papers/bulk" },
  {
    pattern: new RegExp(`^tracked-papers/${ID}$`),
    methods: ["POST", "DELETE"],
    backend: "/api/users/tracked-papers/{1}",
  },
  {
    pattern: /^suggested-researchers$/,
    methods: ["GET"],
    backend: "/api/users/suggested-researchers",
  },
  { pattern: /^notifications$/, methods: ["GET", "PATCH"], backend: "/api/users/notifications" },
  { pattern: /^sessions\/revoke-all$/, methods: ["POST"], backend: "/api/users/sessions/revoke-all" },
  // The Following and Tracked feeds: the publications queries that need the visitor.
  {
    pattern: /^feed$/,
    methods: ["GET"],
    backend: "/api/publications",
    requiredQuery: { preset: ["following", "tracked"] },
    // What buildPublicationsUrl (lib/feed-params.ts) sends besides the preset.
    optionalQuery: [
      "page", "per_page", "status", "institution", "year", "search", "event_type",
      "jel_code", "researcher_id", "journal",
    ],
  },
];

function backendPath(route: MeRoute, match: RegExpMatchArray): string {
  return route.backend.replace(/\{(\d)\}/g, (_, i: string) => match[Number(i)]);
}

const SAFE_METHODS = new Set(["GET", "HEAD"]);
const UPSTREAM_TIMEOUT_MS = 15_000;

function json(status: number, code: string, message: string, extra: Record<string, string> = {}): Response {
  return new Response(JSON.stringify({ error: { code, message } }), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...extra },
  });
}

function hostOf(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    return new URL(value).host.toLowerCase();
  } catch {
    return null;
  }
}

/** The hosts this request was addressed to (Caddy keeps Host and sets X-Forwarded-Host). */
function requestHosts(headers: Headers): string[] {
  const hosts = [headers.get("host"), headers.get("x-forwarded-host")?.split(",")[0]]
    .map((h) => h?.trim().toLowerCase())
    .filter((h): h is string => Boolean(h));
  return Array.from(new Set(hosts));
}

/**
 * Why this request must be refused as possibly cross-site, or null if it may
 * proceed. Browsers set Sec-Fetch-Site and Origin themselves; a page on another
 * site cannot fake either.
 */
export function crossSiteRefusal(method: string, headers: Headers): string | null {
  const site = headers.get("sec-fetch-site")?.trim().toLowerCase();
  const safe = SAFE_METHODS.has(method.toUpperCase());
  if (site) {
    if (site === "same-origin") return null;
    // "none": the visitor opened the URL themselves (address bar, bookmark).
    if (safe && site === "none") return null;
    return `sec-fetch-site ${site}`;
  }
  const origin = headers.get("origin");
  if (origin) {
    const originHost = hostOf(origin);
    if (originHost && requestHosts(headers).includes(originHost)) return null;
    return "origin mismatch";
  }
  // No Fetch Metadata and no Origin: an old browser's GET, or not a browser.
  return safe ? null : "no origin";
}

function isJson(contentType: string | null): boolean {
  const type = contentType?.split(";")[0]?.trim().toLowerCase();
  return type === "application/json";
}

const nowSeconds = () => Math.floor(Date.now() / 1000);

/**
 * The backend token for this NextAuth session, or null when there is no usable
 * session. Applies the same sign-in-time rules as the jwt callback in
 * auth-options.ts, which getToken does not run.
 */
export function backendTokenForSession(
  token: JWT | null,
  secret: string,
  now: number = nowSeconds(),
): string | null {
  if (!token || typeof token.sub !== "string" || !token.sub || !secret) return null;
  const authTime = typeof token.auth_time === "number" ? token.auth_time : LEGACY_AUTH_TIME;
  if (now - authTime > ABSOLUTE_SESSION_SECONDS) return null;
  return encodeBackendJwt({ ...token, auth_time: authTime }, secret);
}

async function sessionToken(request: NextRequest, secret: string): Promise<JWT | null> {
  const secure = isSecureRequest(request.headers);
  return getToken({
    // The session cookie only: an Authorization header must not stand in for it.
    req: { cookies: request.cookies, headers: new Headers() } as unknown as Parameters<typeof getToken>[0]["req"],
    secret,
    secureCookie: secure,
    cookieName: sessionCookieName(secure),
  });
}

/**
 * The query string to send to the backend, rebuilt from the parameters the
 * route takes, each given exactly once. Forwarding the visitor's string as is
 * would let a repeated parameter through the check: URLSearchParams.get reads
 * the first value and FastAPI the last, so ?preset=following&preset=top20
 * would pass as "following" and reach the backend as "top20", with the
 * visitor's token.
 */
export function forwardedQuery(
  route: MeRoute,
  params: URLSearchParams,
): { search: string } | { error: string } {
  const required = route.requiredQuery ?? {};
  const allowed = new Set([...Object.keys(required), ...(route.optionalQuery ?? [])]);
  const out = new URLSearchParams();
  for (const name of new Set(params.keys())) {
    if (!allowed.has(name)) return { error: `Unexpected query parameter: ${name}` };
    const values = params.getAll(name);
    if (values.length !== 1) return { error: `Give ${name} once` };
    out.set(name, values[0]);
  }
  for (const [name, values] of Object.entries(required)) {
    const value = out.get(name);
    if (value === null || !values.includes(value)) {
      return { error: `${name} must be one of: ${values.join(", ")}` };
    }
  }
  return { search: out.toString() };
}

export function matchMeRoute(path: string): { route: MeRoute; match: RegExpMatchArray } | null {
  for (const route of ME_ROUTES) {
    const match = path.match(route.pattern);
    if (match) return { route, match };
  }
  return null;
}

export async function proxyMeRequest(
  request: NextRequest,
  segments: string[] | undefined,
  env: NodeJS.ProcessEnv = process.env,
): Promise<Response> {
  const method = request.method.toUpperCase();
  const found = matchMeRoute((segments ?? []).join("/"));
  if (!found) return json(404, "not_found", "Not found");
  const { route, match } = found;
  if (!route.methods.includes(method)) {
    return json(405, "method_not_allowed", "Method not allowed", { Allow: route.methods.join(", ") });
  }

  const refusal = crossSiteRefusal(method, request.headers);
  if (refusal) {
    console.warn(`me_proxy_refused reason="${refusal}" path=${request.nextUrl.pathname}`);
    return json(403, "forbidden", "Cross-site request refused");
  }

  const contentType = request.headers.get("content-type");
  const sendsBody = !SAFE_METHODS.has(method) && contentType !== null;
  if (sendsBody && !isJson(contentType)) {
    return json(415, "unsupported_media_type", "Send JSON");
  }
  const maxBody = route.maxBodyBytes ?? DEFAULT_MAX_BODY_BYTES;
  if (Number(request.headers.get("content-length") ?? 0) > maxBody) {
    return json(413, "payload_too_large", "Request body too large");
  }

  const query = forwardedQuery(route, request.nextUrl.searchParams);
  if ("error" in query) return json(400, "bad_request", query.error);

  const secret = env.NEXTAUTH_SECRET || "";
  if (!secret) return json(500, "not_configured", "Sign-in is not configured");
  const backendToken = backendTokenForSession(await sessionToken(request, secret), secret);
  if (!backendToken) return json(401, "unauthorized", "Not signed in");

  const headers: Record<string, string> = {
    Authorization: `Bearer ${backendToken}`,
    Accept: "application/json",
    ...internalApiHeaders({ ip: visitorIp(request.headers), source: "proxy" }, env),
  };
  const init: RequestInit = { method, headers, cache: "no-store", signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS) };
  if (sendsBody) {
    const body = await request.text();
    // Content-Length can be missing (chunked uploads): measure what arrived.
    if (Buffer.byteLength(body) > maxBody) return json(413, "payload_too_large", "Request body too large");
    headers["Content-Type"] = "application/json";
    init.body = body;
  }

  const apiBase = env.API_INTERNAL_URL || "http://localhost:8000";
  const search = query.search ? `?${query.search}` : "";
  let upstream: Response;
  try {
    upstream = await fetch(`${apiBase}${backendPath(route, match)}${search}`, init);
  } catch {
    return json(502, "bad_gateway", "The API could not be reached");
  }

  const responseHeaders: Record<string, string> = { "Cache-Control": "no-store" };
  const upstreamType = upstream.headers.get("content-type");
  if (upstreamType) responseHeaders["Content-Type"] = upstreamType;
  const retryAfter = upstream.headers.get("retry-after");
  if (retryAfter) responseHeaders["Retry-After"] = retryAfter;
  const noBody = upstream.status === 204 || upstream.status === 304 || method === "HEAD";
  const body = noBody ? null : await upstream.text();
  return new Response(body, { status: upstream.status, statusText: upstream.statusText, headers: responseHeaders });
}
