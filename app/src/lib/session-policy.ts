/**
 * How long a sign-in lasts, and the cookie plumbing that enforces it.
 *
 * "Remember me" ticked: the session cookie and the encrypted session token
 * both last REMEMBERED_SESSION_SECONDS from the last visit (each visit renews
 * them). Unticked: the cookie has no Expires, so the browser drops it when it
 * closes, and the token itself expires BROWSER_SESSION_IDLE_SECONDS after the
 * last visit, which also covers browsers that restore "session" cookies on
 * restart. Any session must sign in again ABSOLUTE_SESSION_SECONDS after it
 * started, so a revoked session id (backend `revoked_sessions`) need only be
 * remembered that long.
 *
 * Server-only module (no browser APIs); the modal imports nothing from here.
 */

export const REMEMBERED_SESSION_SECONDS = 30 * 24 * 60 * 60;
export const BROWSER_SESSION_IDLE_SECONDS = 12 * 60 * 60;
export const ABSOLUTE_SESSION_SECONDS = 365 * 24 * 60 * 60;

/**
 * The sign-in time given to sessions issued before sign-in times were
 * recorded (16 Dec 2026 00:00 UTC, before this code was deployed). A fixed
 * time, not the renewal time: it starts their one-year limit, and keeps them
 * older than any later "Sign out of all devices", which therefore ends them.
 */
export const LEGACY_AUTH_TIME = 1797379200;

/** Carries the Google sign-in's "Remember me" across the OAuth round trip. */
export const REMEMBER_PREF_MAX_AGE_SECONDS = 10 * 60;

export function rememberPrefCookieName(secure: boolean): string {
  // __Host-: Secure, Path=/, no Domain, so no subdomain can plant or read it.
  return secure ? "__Host-enf.remember-me" : "enf.remember-me";
}

export function sessionCookieName(secure: boolean): string {
  // NextAuth v4's own naming (core/lib/cookie.js).
  return secure ? "__Secure-next-auth.session-token" : "next-auth.session-token";
}

export function rememberPrefCookie(remember: boolean, secure: boolean): string {
  const attrs = [
    `${rememberPrefCookieName(secure)}=${remember ? "1" : "0"}`,
    "Path=/",
    `Max-Age=${REMEMBER_PREF_MAX_AGE_SECONDS}`,
    "HttpOnly",
    // Lax: sent on Google's top-level redirect back to our callback.
    "SameSite=Lax",
  ];
  if (secure) attrs.push("Secure");
  return attrs.join("; ");
}

export function clearRememberPrefCookie(secure: boolean): string {
  const attrs = [`${rememberPrefCookieName(secure)}=`, "Path=/", "Max-Age=0", "HttpOnly", "SameSite=Lax"];
  if (secure) attrs.push("Secure");
  return attrs.join("; ");
}

/** The form/credentials value the client sends ("true"/"false"). */
export function parseRemember(value: unknown): boolean {
  return value === "true" || value === true || value === "1";
}

/** A token without the flag predates "Remember me": it was a 30-day session. */
export function tokenIsRemembered(token: object | null | undefined): boolean {
  return (token as { remember?: unknown } | null | undefined)?.remember !== false;
}

export function sessionMaxAgeFor(remember: boolean): number {
  return remember ? REMEMBERED_SESSION_SECONDS : BROWSER_SESSION_IDLE_SECONDS;
}

function cookieNameOf(setCookie: string): string {
  return setCookie.slice(0, setCookie.indexOf("=")).trim();
}

function cookieValueOf(setCookie: string): string {
  const first = setCookie.split(";", 1)[0];
  return first.slice(first.indexOf("=") + 1);
}

/** Whether a Set-Cookie line sets (not clears) the session token or one of its chunks. */
export function isSessionTokenCookie(setCookie: string): boolean {
  const name = cookieNameOf(setCookie);
  const named = [true, false].some((secure) => {
    const base = sessionCookieName(secure);
    return name === base || (name.startsWith(base) && /^\.\d+$/.test(name.slice(base.length)));
  });
  return named && cookieValueOf(setCookie) !== "";
}

/** Turn a persistent Set-Cookie into a browser-session one (no Expires/Max-Age). */
export function withoutExpiry(setCookie: string): string {
  return setCookie
    .split(/;\s*/)
    .filter((part, i) => i === 0 || !/^(expires|max-age)=/i.test(part))
    .join("; ");
}
