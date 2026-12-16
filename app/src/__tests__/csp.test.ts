/**
 * Guards for the Content-Security-Policy, which moved from next.config.mjs into
 * src/proxy.ts so script-src can drop 'unsafe-inline' in favour of a per-request
 * nonce (red-team finding W2).
 *
 * The nonce only lands on dynamically-rendered pages, so the strict policy is
 * applied to an allowlist of force-dynamic pages (HARDENED_CSP_PATHS); the
 * ISR-cached /papers/[id] and /researchers/[id] detail pages keep the permissive
 * policy so they stay off the request path (CLAUDE.md). These tests pin that
 * contract so a future edit cannot silently reintroduce 'unsafe-inline' on the
 * hardened pages or break the hardened/force-dynamic pairing.
 */
import { readFileSync } from "fs";
import { join } from "path";
import { HARDENED_CSP_PATHS } from "@/lib/csp";

const appDir = join(__dirname, "..", "app");
const proxySource = readFileSync(join(__dirname, "..", "proxy.ts"), "utf-8");

// Each hardened path must be served by a page/layout module that opts into
// per-request rendering, or the nonce in the CSP header will not match the
// page's (cached) scripts and the browser will block them.
const forceDynamicModuleForPath: Record<string, string> = {
  "/": "page.tsx",
  "/about": "about/page.tsx",
  "/admin": "admin/page.tsx",
  "/contact": "contact/page.tsx",
  "/privacy": "privacy/page.tsx",
  "/researchers": "researchers/page.tsx",
  // The settings page is a client component; its config lives in the layout.
  "/settings": "settings/layout.tsx",
  "/tracked": "tracked/layout.tsx",
  "/unsubscribe": "unsubscribe/page.tsx",
};

describe("Content-Security-Policy (src/proxy.ts)", () => {
  it("hardened script-src uses a nonce and strict-dynamic, not 'unsafe-inline'", () => {
    const hardened = proxySource.match(/script-src 'self' 'nonce-\$\{nonce\}' 'strict-dynamic'[^`]*/);
    expect(hardened).not.toBeNull();
    expect(hardened![0]).not.toContain("unsafe-inline");
  });

  it("permissive script-src keeps 'unsafe-inline' for the cached detail pages", () => {
    expect(proxySource).toMatch(/script-src 'self' 'unsafe-inline'/);
  });

  it("only allows 'unsafe-eval' in development", () => {
    // Both script-src policies append unsafe-eval only when isDev (the dev
    // bundler needs it); neither emits it in production.
    const gatedRefs = proxySource.match(/isDev \? " 'unsafe-eval'" : ""/g) ?? [];
    expect(gatedRefs.length).toBe(2);
    // No policy carries an unconditional 'unsafe-eval' directive.
    expect(proxySource).not.toMatch(/'(?:self|unsafe-inline|strict-dynamic)' 'unsafe-eval'/);
  });

  it("keeps the hardening directives on every page", () => {
    expect(proxySource).toContain("object-src 'none'");
    expect(proxySource).toContain("base-uri 'self'");
    expect(proxySource).toContain("frame-ancestors 'none'");
    expect(proxySource).toContain("default-src 'self'");
  });
});

describe("Hardened CSP paths (src/lib/csp.ts)", () => {
  it("excludes the ISR-cached detail routes", () => {
    for (const p of HARDENED_CSP_PATHS) {
      expect(p.startsWith("/papers/")).toBe(false);
      expect(p.startsWith("/researchers/")).toBe(false);
    }
    expect(HARDENED_CSP_PATHS.has("/researchers")).toBe(true); // the directory, not a detail page
  });

  it("every hardened path renders per request (force-dynamic)", () => {
    for (const p of HARDENED_CSP_PATHS) {
      const modulePath = forceDynamicModuleForPath[p];
      expect(modulePath).toBeDefined(); // a new hardened path must be wired here
      const source = readFileSync(join(appDir, modulePath), "utf-8");
      expect(source).toMatch(/export const dynamic\s*=\s*["']force-dynamic["']/);
    }
  });
});
