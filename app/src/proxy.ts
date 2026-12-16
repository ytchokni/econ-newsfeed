import { NextResponse, type NextRequest } from "next/server";
import {
  INTERNAL_KEY_HEADER,
  VISITOR_IP_HEADER,
  VISITOR_SOURCE_HEADER,
  internalApiHeaders,
  visitorIp,
} from "@/lib/internal-api";
import { detailPageLimiter } from "@/lib/page-rate-limit";
import { HARDENED_CSP_PATHS } from "@/lib/csp";

// Browser calls to /api/* are rewritten to the backend by next.config.mjs.
// Request headers set here travel with the rewrite, so the backend can apply
// rate limits to the real visitor instead of the frontend server's IP.
// Paper and researcher pages get a per-visitor limit here instead (see
// lib/page-rate-limit.ts): their cached renders cannot name the visitor.
// This file also sets the HTML Content-Security-Policy (the non-nonce security
// headers stay static in next.config.mjs). See lib/csp.ts for why only some
// paths get the strict nonce policy.
// (Next 16 names this file proxy.ts; it used to be middleware.ts.)

const isDev = process.env.NODE_ENV !== "production";

let warnedMissingKey = false;
let warnedUnknownIp = false;

// Shared directives for every page response.
const COMMON_CSP = [
  "default-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: https:",
  "font-src 'self'",
  "connect-src 'self' https://accounts.google.com",
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "object-src 'none'",
];

// Permissive policy for statically/ISR-rendered pages (the cached paper and
// researcher detail pages). Their prerendered HTML cannot carry a per-request
// nonce, so script-src keeps 'unsafe-inline'. This is the long-standing policy
// and the no-op fallback for any page not on the hardened list.
function permissiveCsp(): string {
  return [
    ...COMMON_CSP,
    `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""}`,
  ].join("; ");
}

// Strict policy for dynamically-rendered pages: script-src carries a
// per-request nonce and 'strict-dynamic' instead of 'unsafe-inline'. Next.js
// stamps the nonce onto every script it injects, those trusted scripts load
// the rest, and no inline <script> an attacker could inject would run. 'self'
// is kept as a fallback for pre-CSP3 browsers that ignore 'strict-dynamic'.
// 'unsafe-eval' is only needed by the dev bundler.
function hardenedCsp(nonce: string): string {
  return [
    ...COMMON_CSP,
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${isDev ? " 'unsafe-eval'" : ""}`,
  ].join("; ");
}

// Returns a 429 response when the visitor is over the detail-page limit, or
// null when the request may proceed.
function detailPageOverLimit(request: NextRequest): NextResponse | null {
  const ip = visitorIp(request.headers);
  if (ip === "unknown") {
    // No X-Real-IP (Caddy sets it in production): one shared bucket would
    // throttle every visitor at once, so don't limit.
    if (!warnedUnknownIp) {
      warnedUnknownIp = true;
      console.warn("Detail page request without a visitor IP; page rate limit not applied.");
    }
    return null;
  }
  const { allowed, retryAfterSeconds, log } = detailPageLimiter.hit(ip);
  if (allowed) return null;
  if (log) console.warn(`page_rate_limited ip=${ip} path=${request.nextUrl.pathname}`);
  return new NextResponse("Too many requests. Please slow down.\n", {
    status: 429,
    headers: {
      "Retry-After": String(retryAfterSeconds),
      "Cache-Control": "no-store",
      "Content-Type": "text/plain; charset=utf-8",
    },
  });
}

function handleApi(request: NextRequest): NextResponse {
  const internal = internalApiHeaders({ ip: visitorIp(request.headers), source: "proxy" });
  if (!internal[INTERNAL_KEY_HEADER]) {
    if (!warnedMissingKey) {
      warnedMissingKey = true;
      console.warn("INTERNAL_API_KEY is not set; /api requests reach the backend without visitor IPs.");
    }
    return NextResponse.next();
  }

  const headers = new Headers(request.headers);
  // Never pass through values a client supplied for these.
  headers.delete(INTERNAL_KEY_HEADER);
  headers.delete(VISITOR_IP_HEADER);
  headers.delete(VISITOR_SOURCE_HEADER);
  for (const [name, value] of Object.entries(internal)) headers.set(name, value);
  return NextResponse.next({ request: { headers } });
}

function handlePage(request: NextRequest): NextResponse {
  const { pathname } = request.nextUrl;
  if (pathname.startsWith("/papers/") || pathname.startsWith("/researchers/")) {
    const overLimit = detailPageOverLimit(request);
    if (overLimit) return overLimit;
  }

  // Only the hardened (force-dynamic) pages can carry a per-request nonce; a
  // nonce on a cached page would not match its prerendered scripts and would
  // block them. Everything else keeps the permissive policy.
  if (!HARDENED_CSP_PATHS.has(pathname)) {
    const response = NextResponse.next();
    response.headers.set("Content-Security-Policy", permissiveCsp());
    return response;
  }

  const nonce = btoa(crypto.randomUUID());
  const csp = hardenedCsp(nonce);

  // Next.js reads the nonce from the request's Content-Security-Policy header
  // and stamps it onto the scripts it renders.
  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("content-security-policy", csp);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export function proxy(request: NextRequest) {
  if (request.nextUrl.pathname.startsWith("/api/")) return handleApi(request);
  return handlePage(request);
}

// /api/* (auth, admin and me/ are route handlers in this app, not proxied) keeps
// the internal-key injection; every other path gets a CSP. Static assets, Next
// internals and image/metadata files are excluded so they stay cacheable and
// need no CSP. Matchers must be literals.
export const config = {
  matcher: [
    "/api/:path((?!auth|admin|me/).*)",
    "/((?!api/|_next/static|_next/image|favicon.ico|icon.svg|apple-icon.png|robots.txt|sitemap.xml|sitemaps/).*)",
  ],
};
