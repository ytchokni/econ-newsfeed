/**
 * Request and response handling around NextAuth's route handler for the
 * "Remember me" choice (see session-policy.ts and auth-options.ts).
 *
 * - Email code: the choice arrives with the code in the credentials POST.
 * - Google: it arrives in NextAuth's sign-in POST (CSRF-checked by
 *   NextAuth). Once NextAuth answers with Google's authorization URL, an
 *   httpOnly pref cookie keeps the choice for 10 minutes; the callback from
 *   Google reads it and deletes it.
 * - A browser session's token cookie loses its Expires on every response
 *   that sets it, so the browser forgets it when it closes.
 */
import { EMAIL_CODE_PROVIDER_ID } from "@/lib/email-code-provider";
import {
  clearRememberPrefCookie,
  isSessionTokenCookie,
  parseRemember,
  rememberPrefCookie,
  rememberPrefCookieName,
  withoutExpiry,
} from "@/lib/session-policy";

export interface AuthRequestInfo {
  action?: string;
  providerId?: string;
  method: string;
  headers: Headers;
  cookie: (name: string) => string | undefined;
  /** Reads the form body without consuming the request NextAuth will read. */
  readForm: () => Promise<Record<string, unknown>>;
}

export interface AuthRequestPlan {
  secure: boolean;
  /** "Remember me" for a sign-in completed by this request. */
  signInRemember: boolean;
  /** Choice to keep for the Google round trip this request starts. */
  rememberForGoogle?: boolean;
  /** Whether to delete the pref cookie (the Google callback consumed it). */
  clearPref: boolean;
}

export function isSecureRequest(headers: Headers, env: NodeJS.ProcessEnv = process.env): boolean {
  // NextAuth uses Secure cookies exactly when NEXTAUTH_URL is https (always in production).
  if (env.NEXTAUTH_URL) return env.NEXTAUTH_URL.startsWith("https://");
  return headers.get("x-forwarded-proto")?.split(",")[0]?.trim() === "https";
}

export function visitorIp(headers: Headers): string | undefined {
  const raw = headers.get("x-real-ip") ?? headers.get("x-forwarded-for");
  return raw?.split(",")[0]?.trim() || undefined;
}

export async function planAuthRequest(req: AuthRequestInfo): Promise<AuthRequestPlan> {
  const secure = isSecureRequest(req.headers);
  const plan: AuthRequestPlan = { secure, signInRemember: false, clearPref: false };
  if (req.method === "POST" && (req.action === "signin" || req.action === "callback")) {
    const form = await req.readForm();
    if (req.action === "signin" && req.providerId === "google") {
      plan.rememberForGoogle = parseRemember(form.remember);
    }
    if (req.action === "callback" && req.providerId === EMAIL_CODE_PROVIDER_ID) {
      plan.signInRemember = parseRemember(form.remember);
    }
  }
  if (req.action === "callback" && req.providerId === "google") {
    // Missing (blocked, or over 10 minutes at Google): the shorter session.
    plan.signInRemember = parseRemember(req.cookie(rememberPrefCookieName(secure)));
    plan.clearPref = true;
  }
  return plan;
}

function redirectTarget(res: Response, body: string | null): string | null {
  const location = res.headers.get("Location");
  if (location) return location;
  if (!body) return null;
  try {
    const parsed = JSON.parse(body);
    return typeof parsed?.url === "string" ? parsed.url : null;
  } catch {
    return null;
  }
}

function startsGoogleSignIn(target: string | null): boolean {
  if (!target) return false;
  try {
    return new URL(target).hostname === "accounts.google.com";
  } catch {
    return false;
  }
}

/** Apply the plan to NextAuth's response: session-cookie lifetime and the pref cookie. */
export async function finalizeAuthResponse(
  res: Response,
  plan: AuthRequestPlan,
  issuedRemember: boolean | undefined,
): Promise<Response> {
  const browserSession = issuedRemember === false;
  if (!browserSession && plan.rememberForGoogle === undefined && !plan.clearPref) return res;

  // The body is read only for the sign-in POST, whose answer is a small JSON {url}.
  const body = plan.rememberForGoogle !== undefined ? await res.text() : null;
  const cookies = res.headers
    .getSetCookie()
    .map((c) => (browserSession && isSessionTokenCookie(c) ? withoutExpiry(c) : c));
  // Only once NextAuth accepted the sign-in (CSRF token valid) and sends the visitor to Google.
  if (plan.rememberForGoogle !== undefined && startsGoogleSignIn(redirectTarget(res, body))) {
    cookies.push(rememberPrefCookie(plan.rememberForGoogle, plan.secure));
  }
  if (plan.clearPref) cookies.push(clearRememberPrefCookie(plan.secure));

  const headers = new Headers(res.headers);
  headers.delete("Set-Cookie");
  for (const c of cookies) headers.append("Set-Cookie", c);
  return new Response(body ?? res.body, { status: res.status, statusText: res.statusText, headers });
}
