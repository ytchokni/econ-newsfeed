/**
 * @jest-environment node
 *
 * Keeps the /api/me allowlist (lib/me-proxy.ts) and the code that uses it in
 * step, so a new signed-in feature cannot ship calls the proxy answers with
 * 404, or a page that sends the backend token itself.
 *
 * - Frontend: every "/api/me/..." call in src/ must be on the allowlist with
 *   its method; no page code may call /api/users/* or send Authorization.
 * - Backend: every /api/users/* route in backend/api.py must be on the
 *   allowlist or listed in NOT_FROM_THE_BROWSER with the reason.
 */
import { readdirSync, readFileSync, statSync } from "fs";
import { join, relative } from "path";
import { ME_ROUTES, matchMeRoute } from "@/lib/me-proxy";

const SRC = join(__dirname, "..");
const BACKEND_API = join(__dirname, "../../../backend/api.py");

/** Server-side code that talks to the backend with a token it minted itself. */
const SERVER_SIDE = new Set([
  "lib/me-proxy.ts",
  "lib/auth-options.ts",
  "lib/backend-jwt.ts",
]);
const isServerSide = (file: string) => SERVER_SIDE.has(file) || file.startsWith("app/api/");

/** /api/users routes the browser must not reach through /api/me, and why. */
const NOT_FROM_THE_BROWSER: Record<string, string> = {
  "GET /api/users/me": "not used by the site",
  "POST /api/users/sessions/end": "called by the Next server at sign-out (auth-options.ts)",
  "GET /api/users/unsubscribe": "authorised by the signed link in the email, not the session",
  "POST /api/users/unsubscribe": "authorised by the signed link in the email, not the session",
  "POST /api/users/resubscribe": "authorised by the signed link in the email, not the session",
};

/** Page code that calls /api/users directly, and why that is fine. */
const DIRECT_USERS_CALLS: Record<string, string> = {
  "app/unsubscribe/UnsubscribeContent.tsx": "unsubscribe/resubscribe with the email's signed token",
};

/**
 * Allowlisted routes whose backend endpoint is not on this branch yet
 * (.bib import, PR #391). Remove an entry once its endpoint exists.
 */
const AWAITING_BACKEND = new Set([
  "POST /api/users/tracked-papers/import/preview",
  "POST /api/users/tracked-papers/bulk",
]);

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "__tests__" ? [] : sourceFiles(path);
    return /\.(ts|tsx)$/.test(name) && !/\.test\.tsx?$/.test(name) ? [path] : [];
  });
}

const files = sourceFiles(SRC).map((path) => ({
  file: relative(SRC, path).split("\\").join("/"),
  text: readFileSync(path, "utf-8"),
}));

/** Every quoted "/api/me/..." in page code, with the method of its call. */
function meCallSites() {
  const sites: { file: string; path: string; method: string }[] = [];
  for (const { file, text } of files) {
    if (isServerSide(file)) continue;
    for (const m of text.matchAll(/[`"']\/api\/me\/([^`"'?]*)/g)) {
      // The call ends at the next ";": its init, if any, names the method.
      const rest = text.slice(m.index! + m[0].length, text.indexOf(";", m.index!));
      const method = rest.match(/method:\s*["'](\w+)["']/)?.[1] ?? "GET";
      sites.push({ file, path: m[1].replace(/\$\{[^}]*\}/g, "1"), method });
    }
  }
  return sites;
}

const normalise = (path: string) => path.replace(/\{[^}]*\}/g, "{}");

function backendUserRoutes(): string[] {
  const api = readFileSync(BACKEND_API, "utf-8");
  return Array.from(api.matchAll(/@app\.(get|post|put|patch|delete)\("(\/api\/users\/[^"]+)"/g)).map(
    (m) => `${m[1].toUpperCase()} ${normalise(m[2])}`,
  );
}

const allowlisted = new Set(
  ME_ROUTES.flatMap((route) => route.methods.map((method) => `${method} ${normalise(route.backend)}`)),
);

describe("/api/me allowlist", () => {
  it("finds the site's signed-in calls (the scan itself works)", () => {
    const sites = meCallSites();
    const seen = new Set(sites.map((s) => `${s.method} ${s.path}`));
    for (const expected of [
      "GET following",
      "POST follow/1",
      "DELETE follow/1",
      "GET tracked-papers",
      "GET tracked-papers/details",
      "POST tracked-papers/1",
      "DELETE tracked-papers/1",
      "GET notifications",
      "PATCH notifications",
      "POST sessions/revoke-all",
      "GET feed",
    ]) {
      expect(seen).toContain(expected);
    }
  });

  it("covers every /api/me call in the frontend, method included", () => {
    const missing = meCallSites().filter(({ path, method }) => {
      const found = matchMeRoute(path);
      return !found || !found.route.methods.includes(method);
    });
    expect(missing).toEqual([]);
  });

  it("leaves no page code calling /api/users directly or sending a token", () => {
    const offenders = files
      .filter(({ file }) => !isServerSide(file))
      .flatMap(({ file, text }) => {
        const found: string[] = [];
        if (/\/api\/users\//.test(text) && !(file in DIRECT_USERS_CALLS)) found.push(`${file}: /api/users/`);
        if (/Authorization|Bearer |accessToken/.test(text)) found.push(`${file}: token`);
        return found;
      });
    expect(offenders).toEqual([]);
  });

  it("maps or explains every /api/users route of the backend", () => {
    const routes = backendUserRoutes();
    expect(routes.length).toBeGreaterThanOrEqual(10);
    const unexplained = routes.filter((r) => !allowlisted.has(r) && !(r in NOT_FROM_THE_BROWSER));
    expect(unexplained).toEqual([]);
  });

  it("forwards only to routes the backend has (or that are on their way)", () => {
    const backend = new Set([...backendUserRoutes(), "GET /api/publications"]);
    const dangling = Array.from(allowlisted).filter((r) => !backend.has(r) && !AWAITING_BACKEND.has(r));
    expect(dangling).toEqual([]);
    // Nothing on the allowlist is also declared off limits.
    expect(Array.from(allowlisted).filter((r) => r in NOT_FROM_THE_BROWSER)).toEqual([]);
  });
});
