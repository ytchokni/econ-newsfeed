/**
 * NextAuth options, built once per request so the "Remember me" choice of a
 * sign-in can set that session's lifetime (see session-policy.ts).
 *
 * Every session token carries:
 * - `remember`: the choice; missing on sessions from before it existed,
 *   which count as remembered (they were 30-day sessions).
 * - `sid`: a random id per sign-in. Signing out records it in the backend's
 *   `revoked_sessions`, so a copy of this session's API token stops working
 *   at once, not when it expires.
 * - `auth_time`: when the sign-in happened (seconds). "Sign out of all
 *   devices" rejects every token signed in before it. Sessions issued
 *   before this existed get LEGACY_AUTH_TIME on their next renewal.
 */
import { randomUUID } from "crypto";
import type { NextAuthOptions } from "next-auth";
import { encode } from "next-auth/jwt";
import CredentialsProvider from "next-auth/providers/credentials";
import GoogleProvider from "next-auth/providers/google";
import { encodeBackendJwt } from "@/lib/backend-jwt";
import { authorizeEmailCode, EMAIL_CODE_PROVIDER_ID } from "@/lib/email-code-auth";
import { internalApiHeaders } from "@/lib/internal-api";
import {
  ABSOLUTE_SESSION_SECONDS,
  LEGACY_AUTH_TIME,
  REMEMBERED_SESSION_SECONDS,
  sessionMaxAgeFor,
  tokenIsRemembered,
} from "@/lib/session-policy";

export interface AuthRequestState {
  /** "Remember me" of the sign-in this request completes, if it completes one. */
  signInRemember: boolean;
  /** Set when this request issues a session token: whether it is remembered. */
  issuedRemember?: boolean;
  /** The visitor, forwarded to the backend when signing out. */
  visitorIp?: string;
}

const nowSeconds = () => Math.floor(Date.now() / 1000);

/** Tell the backend this session's API tokens are no longer valid. Never throws. */
export async function endBackendSession(
  token: Record<string, unknown> | null | undefined,
  secret: string,
  visitorIp: string | undefined,
  apiBase: string = process.env.API_INTERNAL_URL || "http://localhost:8000",
): Promise<boolean> {
  if (!token?.sub || !token.sid || !secret) return false;
  try {
    const res = await fetch(`${apiBase}/api/users/sessions/end`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${encodeBackendJwt(token, secret)}`,
        ...internalApiHeaders({ ip: visitorIp ?? "unknown", source: "proxy" }),
      },
      cache: "no-store",
      // Sign-out must not hang on a slow backend; the cookie is cleared anyway.
      signal: AbortSignal.timeout(3000),
    });
    // 401: already revoked, expired or the account is gone; nothing to end.
    return res.ok || res.status === 401;
  } catch {
    console.warn("Sign-out: could not reach the backend to end the session");
    return false;
  }
}

export function buildAuthOptions(state: AuthRequestState, secret: string): NextAuthOptions {
  return {
    secret,
    providers: [
      GoogleProvider({
        clientId: process.env.GOOGLE_CLIENT_ID || "",
        clientSecret: process.env.GOOGLE_CLIENT_SECRET || "",
      }),
      // Passwordless login: the backend emails a one-time code and checks it.
      CredentialsProvider({
        id: EMAIL_CODE_PROVIDER_ID,
        name: "Email code",
        credentials: {
          email: { label: "Email", type: "email" },
          code: { label: "Code", type: "text" },
        },
        authorize: (credentials, req) => authorizeEmailCode(credentials, req?.headers),
      }),
    ],
    session: {
      strategy: "jwt",
      // The longest a session can last; a browser session gets less (jwt.encode).
      maxAge: REMEMBERED_SESSION_SECONDS,
    },
    jwt: {
      async encode(params) {
        const remember = tokenIsRemembered(params.token);
        state.issuedRemember = remember;
        return encode({ ...params, maxAge: sessionMaxAgeFor(remember) });
      },
    },
    callbacks: {
      async jwt({ token, account, profile }) {
        if (account) {
          // A new sign-in (Google or email code).
          token.remember = state.signInRemember;
          token.sid = randomUUID();
          token.auth_time = nowSeconds();
        } else {
          // Sessions from before session ids get one, so signing out can end them,
          // and a fixed sign-in time (never "now": see LEGACY_AUTH_TIME).
          if (typeof token.sid !== "string") token.sid = randomUUID();
          const authTime = typeof token.auth_time === "number" ? token.auth_time : LEGACY_AUTH_TIME;
          token.auth_time = authTime;
          if (nowSeconds() - authTime > ABSOLUTE_SESSION_SECONDS) {
            // NextAuth clears the cookie when this callback throws.
            throw new Error("session_too_old");
          }
        }
        if (account && profile) {
          token.sub = profile.sub;
          token.email = profile.email;
          token.name = profile.name;
          token.picture = (profile as { picture?: string }).picture;
        }
        if (account?.provider === "google" && profile) {
          // Lets the backend attach an existing email-code account to this login.
          token.email_verified =
            (profile as { email_verified?: boolean }).email_verified === true;
        }
        return token;
      },
      async session({ session, token }) {
        if (!tokenIsRemembered(token)) {
          session.expires = new Date(Date.now() + sessionMaxAgeFor(false) * 1000).toISOString();
        }
        if (session.user) {
          // No backend token here: the session is readable by page JavaScript.
          // Signed-in API calls go through /api/me/*, which mints one on the
          // server from the httpOnly session cookie (lib/me-proxy.ts).
          (session.user as { id?: string }).id = token.sub;
        }
        return session;
      },
    },
    events: {
      async signOut({ token }) {
        await endBackendSession(token as Record<string, unknown> | null, secret, state.visitorIp);
      },
    },
  };
}
