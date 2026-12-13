/**
 * Tests for next.config.mjs to prevent regressions that break local dev.
 *
 * These verify:
 * - API rewrite defaults to localhost (not Docker service name)
 * - CSP includes 'unsafe-eval' in development (required for webpack HMR)
 * - CSP omits 'unsafe-eval' in production
 */
import { readFileSync } from "fs";
import { join } from "path";

const configContent = readFileSync(
  join(__dirname, "../../next.config.mjs"),
  "utf-8"
);

describe("next.config.mjs", () => {
  describe("ISR cache", () => {
    // Self-hosted: the default cache writes every page to disk with no eviction.
    it("keeps the cache in bounded memory and off the disk", () => {
      expect(configContent).toMatch(/isrFlushToDisk:\s*false/);
      const size = configContent.match(/cacheMaxMemorySize:\s*(\d+)\s*\*\s*1024\s*\*\s*1024/);
      expect(size).not.toBeNull();
      const mb = Number(size![1]);
      expect(mb).toBeGreaterThanOrEqual(16);
      expect(mb).toBeLessThanOrEqual(128);
    });
  });

  describe("API rewrite destination", () => {
    it("defaults to http://localhost:8000, not a Docker service name", () => {
      // The fallback must be localhost for local dev to work
      expect(configContent).toContain('"http://localhost:8000"');
      expect(configContent).not.toContain('"http://api:8000"');
    });

    it("allows override via API_INTERNAL_URL env var", () => {
      expect(configContent).toContain("process.env.API_INTERNAL_URL");
    });
  });

  describe("Content-Security-Policy", () => {
    it("conditionally adds unsafe-eval for dev mode", () => {
      // Webpack HMR in dev mode requires 'unsafe-eval' in script-src
      expect(configContent).toContain("'unsafe-eval'");
      // Must be conditional on isDev, not unconditional
      expect(configContent).toMatch(/isDev\s*\?.*unsafe-eval/);
    });

    it("defines isDev based on NODE_ENV", () => {
      expect(configContent).toMatch(
        /const isDev\s*=\s*process\.env\.NODE_ENV\s*!==\s*"production"/
      );
    });
  });

  describe("search engines", () => {
    it("redirects the vercel.app alias and apex to the canonical www host, except /api", () => {
      expect(configContent).toContain('"https://www.econnewsfeed.org"');
      expect(configContent).toContain('["econ-newsfeed.vercel.app", "econnewsfeed.org"]');
      expect(configContent).toContain('source: "/:path((?!api/).*)"');
      expect(configContent).toMatch(/type: "host"/);
      expect(configContent).toMatch(/permanent: true/);
    });

    it("marks preview deployments and API responses noindex", () => {
      expect(configContent).toMatch(/process\.env\.VERCEL_ENV !== "production"/);
      expect(configContent).toContain('value: "noindex, nofollow"');
      expect(configContent).toMatch(/source: "\/api\/:path\*",\s*headers: \[\{ key: "X-Robots-Tag", value: "noindex" \}\]/);
    });
  });
});
