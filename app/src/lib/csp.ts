// The pages that get the strict, nonce-based Content-Security-Policy (no
// script-src 'unsafe-inline'). A per-request nonce is only stamped onto pages
// that render per request, so every path here MUST export
// `dynamic = "force-dynamic"` from its page module. Pages not listed here keep
// the permissive policy, which lets the cached (ISR/static) paper and
// researcher detail pages stay off the request path — the caching the site
// depends on (see CLAUDE.md). The pairing is enforced by
// src/__tests__/csp-hardened-paths.test.ts.
//
// Keys are exact pathnames (no trailing slash except the root). Detail routes
// like /papers/<id> and /researchers/<id> are deliberately absent, as is
// /impressum (it only redirects to /contact, so it serves no scripts).
export const HARDENED_CSP_PATHS: ReadonlySet<string> = new Set([
  "/",
  "/about",
  "/admin",
  "/contact",
  "/privacy",
  "/researchers",
  "/settings",
  "/tracked",
  "/unsubscribe",
]);
