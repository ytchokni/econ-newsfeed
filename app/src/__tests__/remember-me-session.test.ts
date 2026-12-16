/**
 * @jest-environment node
 */
import { decode } from "next-auth/jwt";
import type { JWT } from "next-auth/jwt";
import { buildAuthOptions, endBackendSession, type AuthRequestState } from "@/lib/auth-options";
import { finalizeAuthResponse, planAuthRequest, type AuthRequestInfo } from "@/lib/auth-route";
import {
  ABSOLUTE_SESSION_SECONDS,
  BROWSER_SESSION_IDLE_SECONDS,
  LEGACY_AUTH_TIME,
  REMEMBERED_SESSION_SECONDS,
  isSessionTokenCookie,
  withoutExpiry,
} from "@/lib/session-policy";

const SECRET = "test-secret";
const SESSION_COOKIE =
  "__Secure-next-auth.session-token=abc; Path=/; Expires=Wed, 01 Jan 2031 00:00:00 GMT; HttpOnly; Secure; SameSite=Lax";

function request(overrides: Partial<AuthRequestInfo> & { form?: Record<string, unknown>; cookies?: Record<string, string> }): AuthRequestInfo {
  const { form = {}, cookies = {}, ...rest } = overrides;
  return {
    method: "GET",
    headers: new Headers(),
    cookie: (name) => cookies[name],
    readForm: async () => form,
    ...rest,
  };
}

beforeEach(() => {
  process.env.NEXTAUTH_URL = "https://www.econnewsfeed.org";
});

describe("session cookie helpers", () => {
  it("recognises the session token and its chunks, not their removal", () => {
    expect(isSessionTokenCookie(SESSION_COOKIE)).toBe(true);
    expect(isSessionTokenCookie("next-auth.session-token.1=x; Path=/")).toBe(true);
    expect(isSessionTokenCookie("__Secure-next-auth.session-token=; Path=/; Max-Age=0")).toBe(false);
    expect(isSessionTokenCookie("__Secure-next-auth.callback-url=x; Path=/")).toBe(false);
    expect(isSessionTokenCookie("__Secure-next-auth.session-tokenx=x; Path=/")).toBe(false);
  });

  it("makes a cookie last only for the browser session", () => {
    expect(withoutExpiry(SESSION_COOKIE)).toBe(
      "__Secure-next-auth.session-token=abc; Path=/; HttpOnly; Secure; SameSite=Lax",
    );
    expect(withoutExpiry("a=b; Max-Age=60; Path=/")).toBe("a=b; Path=/");
  });
});

describe("planAuthRequest", () => {
  it("reads Remember me from the email-code credentials POST", async () => {
    const plan = await planAuthRequest(request({
      method: "POST", action: "callback", providerId: "email-code", form: { remember: "true" },
    }));
    expect(plan).toMatchObject({ signInRemember: true, clearPref: false, secure: true });
    expect(plan.rememberForGoogle).toBeUndefined();
  });

  it("keeps the Google choice for the round trip and reads it back on the callback", async () => {
    const start = await planAuthRequest(request({
      method: "POST", action: "signin", providerId: "google", form: { remember: "true" },
    }));
    expect(start.rememberForGoogle).toBe(true);

    const back = await planAuthRequest(request({
      action: "callback", providerId: "google", cookies: { "__Host-enf.remember-me": "1" },
    }));
    expect(back).toMatchObject({ signInRemember: true, clearPref: true });

    const noPref = await planAuthRequest(request({ action: "callback", providerId: "google" }));
    expect(noPref.signInRemember).toBe(false);
  });

  it("does not read the body of other requests", async () => {
    const readForm = jest.fn(async () => ({}));
    await planAuthRequest(request({ action: "session", readForm }));
    await planAuthRequest(request({ method: "POST", action: "signout", readForm }));
    expect(readForm).not.toHaveBeenCalled();
  });

  it("uses an unprefixed, non-Secure pref cookie on plain http", async () => {
    process.env.NEXTAUTH_URL = "http://localhost:3000";
    const back = await planAuthRequest(request({
      action: "callback", providerId: "google", cookies: { "enf.remember-me": "1" },
    }));
    expect(back).toMatchObject({ secure: false, signInRemember: true });
  });
});

describe("finalizeAuthResponse", () => {
  function nextAuthResponse(cookies: string[], body: string | null = null, location?: string) {
    const headers = new Headers();
    for (const c of cookies) headers.append("Set-Cookie", c);
    if (location) headers.set("Location", location);
    if (body) headers.set("Content-Type", "application/json");
    return new Response(body, { status: location ? 302 : 200, headers });
  }

  it("drops the session cookie's expiry for a browser session only", async () => {
    const plan = { secure: true, signInRemember: false, clearPref: false };
    const browser = await finalizeAuthResponse(nextAuthResponse([SESSION_COOKIE]), plan, false);
    expect(browser.headers.getSetCookie()).toEqual([withoutExpiry(SESSION_COOKIE)]);

    const remembered = await finalizeAuthResponse(nextAuthResponse([SESSION_COOKIE]), plan, true);
    expect(remembered.headers.getSetCookie()).toEqual([SESSION_COOKIE]);
  });

  it("sets the pref cookie only when NextAuth sends the visitor to Google", async () => {
    const plan = { secure: true, signInRemember: false, clearPref: false, rememberForGoogle: true };
    const ok = await finalizeAuthResponse(
      nextAuthResponse([], JSON.stringify({ url: "https://accounts.google.com/o/oauth2/v2/auth?x=1" })),
      plan, undefined,
    );
    const set = ok.headers.getSetCookie();
    expect(set).toHaveLength(1);
    expect(set[0]).toMatch(/^__Host-enf\.remember-me=1; Path=\/; Max-Age=600; HttpOnly; SameSite=Lax; Secure$/);
    expect(await ok.json()).toEqual({ url: "https://accounts.google.com/o/oauth2/v2/auth?x=1" });

    // A failed CSRF check sends the visitor back to our sign-in page instead.
    const refused = await finalizeAuthResponse(
      nextAuthResponse([], JSON.stringify({ url: "https://www.econnewsfeed.org/api/auth/signin?csrf=true" })),
      plan, undefined,
    );
    expect(refused.headers.getSetCookie()).toEqual([]);
  });

  it("deletes the pref cookie once the Google callback used it", async () => {
    const res = await finalizeAuthResponse(
      nextAuthResponse([SESSION_COOKIE], null, "https://www.econnewsfeed.org/"),
      { secure: true, signInRemember: false, clearPref: true },
      false,
    );
    const set = res.headers.getSetCookie();
    expect(set[0]).toBe(withoutExpiry(SESSION_COOKIE));
    expect(set[1]).toMatch(/^__Host-enf\.remember-me=; Path=\/; Max-Age=0/);
    expect(res.status).toBe(302);
    expect(res.headers.get("Location")).toBe("https://www.econnewsfeed.org/");
  });
});

describe("buildAuthOptions", () => {
  const jwtCallback = (state: AuthRequestState) => buildAuthOptions(state, SECRET).callbacks!.jwt!;
  type JwtParams = Parameters<ReturnType<typeof jwtCallback>>[0];

  it("records the choice, a session id and the sign-in time on sign-in", async () => {
    const state: AuthRequestState = { signInRemember: true };
    const before = Math.floor(Date.now() / 1000);
    const token = await jwtCallback(state)({
      token: { sub: "user:7" },
      account: { provider: "email-code", type: "credentials", providerAccountId: "user:7" },
      user: { id: "user:7" },
    } as unknown as JwtParams);
    expect(token.remember).toBe(true);
    expect(token.sid).toMatch(/^[0-9a-f-]{36}$/);
    expect(token.auth_time).toBeGreaterThanOrEqual(before);
  });

  it("gives older sessions a session id and a fixed sign-in time, and keeps them remembered", async () => {
    const token = await jwtCallback({ signInRemember: false })({
      token: { sub: "google-1" },
    } as unknown as JwtParams);
    expect(token.sid).toEqual(expect.any(String));
    expect(token.remember).toBeUndefined();
    // Not the renewal time: a renewal after "Sign out of all devices" must stay older than it.
    expect(token.auth_time).toBe(LEGACY_AUTH_TIME);
    const again = await jwtCallback({ signInRemember: false })({ token } as unknown as JwtParams);
    expect(again.auth_time).toBe(LEGACY_AUTH_TIME);
  });

  it("ends older sessions a year after the fixed sign-in time", async () => {
    const yearLater = (LEGACY_AUTH_TIME + ABSOLUTE_SESSION_SECONDS + 60) * 1000;
    const now = jest.spyOn(Date, "now").mockReturnValue(yearLater);
    try {
      await expect(jwtCallback({ signInRemember: true })({
        token: { sub: "google-1" },
      } as unknown as JwtParams)).rejects.toThrow("session_too_old");
      await expect(jwtCallback({ signInRemember: true })({
        token: { sub: "google-1", sid: "s", auth_time: LEGACY_AUTH_TIME },
      } as unknown as JwtParams)).rejects.toThrow("session_too_old");
    } finally {
      now.mockRestore();
    }
  });

  it("refuses to renew a session older than the absolute limit", async () => {
    const old = Math.floor(Date.now() / 1000) - ABSOLUTE_SESSION_SECONDS - 60;
    await expect(jwtCallback({ signInRemember: true })({
      token: { sub: "google-1", sid: "s", auth_time: old },
    } as unknown as JwtParams)).rejects.toThrow("session_too_old");
  });

  it.each([
    [true, REMEMBERED_SESSION_SECONDS],
    [false, BROWSER_SESSION_IDLE_SECONDS],
    [undefined, REMEMBERED_SESSION_SECONDS],
  ])("encodes a session token with remember=%s for %i seconds", async (remember, seconds) => {
    const state: AuthRequestState = { signInRemember: false };
    const options = buildAuthOptions(state, SECRET);
    const token: JWT = { sub: "user:7", ...(remember === undefined ? {} : { remember }) };
    const encoded = await options.jwt!.encode!({ token, secret: SECRET, maxAge: REMEMBERED_SESSION_SECONDS });
    const decoded = await decode({ token: encoded, secret: SECRET });
    expect(Number(decoded!.exp) - Number(decoded!.iat)).toBe(seconds);
    expect(state.issuedRemember).toBe(remember !== false);
  });
});

describe("endBackendSession", () => {
  afterEach(() => jest.restoreAllMocks());

  it("ends the session at the backend with its own token", async () => {
    const fetchMock = jest.fn(async () => new Response(null, { status: 204 }));
    global.fetch = fetchMock as unknown as typeof fetch;
    const ok = await endBackendSession({ sub: "user:7", sid: "abc" }, SECRET, "203.0.113.5", "http://api:8000");
    expect(ok).toBe(true);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("http://api:8000/api/users/sessions/end");
    expect(init.method).toBe("POST");
    expect((init.headers as Record<string, string>).Authorization).toMatch(/^Bearer [\w-]+\.[\w-]+\.[\w-]+$/);
  });

  it("never throws when the backend is unreachable", async () => {
    jest.spyOn(console, "warn").mockImplementation(() => {});
    global.fetch = jest.fn(async () => { throw new Error("down"); }) as unknown as typeof fetch;
    await expect(endBackendSession({ sub: "user:7", sid: "abc" }, SECRET, undefined)).resolves.toBe(false);
  });

  it("skips sessions without an id", async () => {
    const fetchMock = jest.fn();
    global.fetch = fetchMock as unknown as typeof fetch;
    await expect(endBackendSession({ sub: "user:7" }, SECRET, undefined)).resolves.toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
