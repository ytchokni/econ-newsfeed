import { NextResponse, type NextRequest } from "next/server";
import {
  INTERNAL_KEY_HEADER,
  VISITOR_IP_HEADER,
  VISITOR_SOURCE_HEADER,
  internalApiHeaders,
  visitorIp,
} from "@/lib/internal-api";
import { detailPageLimiter } from "@/lib/page-rate-limit";

// Browser calls to /api/* are rewritten to the backend by next.config.mjs.
// Request headers set here travel with the rewrite, so the backend can apply
// rate limits to the real visitor instead of the frontend server's IP.
// Paper and researcher pages get a per-visitor limit here instead (see
// lib/page-rate-limit.ts): their cached renders cannot name the visitor.
// (Next 16 names this file proxy.ts; it used to be middleware.ts.)

let warnedMissingKey = false;
let warnedUnknownIp = false;

function limitDetailPage(request: NextRequest): NextResponse {
  const ip = visitorIp(request.headers);
  if (ip === "unknown") {
    // No X-Real-IP (Caddy sets it in production): one shared bucket would
    // throttle every visitor at once, so don't limit.
    if (!warnedUnknownIp) {
      warnedUnknownIp = true;
      console.warn("Detail page request without a visitor IP; page rate limit not applied.");
    }
    return NextResponse.next();
  }
  const { allowed, retryAfterSeconds, log } = detailPageLimiter.hit(ip);
  if (allowed) return NextResponse.next();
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

export function proxy(request: NextRequest) {
  if (!request.nextUrl.pathname.startsWith("/api/")) return limitDetailPage(request);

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

// The first is the same path as the /api rewrite in next.config.mjs (auth and
// admin are route handlers in this app, not proxied). Matchers must be literals.
export const config = {
  matcher: ["/api/:path((?!auth|admin).*)", "/papers/:id", "/researchers/:id"],
};
