import NextAuth from "next-auth";
import type { NextRequest } from "next/server";
import { buildAuthOptions, type AuthRequestState } from "@/lib/auth-options";
import { preferRequestHostForAuth } from "@/lib/auth-origin";
import { finalizeAuthResponse, planAuthRequest, visitorIp } from "@/lib/auth-route";

// Must run before NextAuth handles a request: a NEXTAUTH_URL naming one
// domain broke sign-in on every other domain the app is served from.
preferRequestHostForAuth();

const NEXTAUTH_SECRET = process.env.NEXTAUTH_SECRET || "";

type RouteContext = { params: Promise<{ nextauth?: string[] }> };

async function readForm(req: NextRequest): Promise<Record<string, unknown>> {
  const type = req.headers.get("content-type") ?? "";
  try {
    if (type.includes("application/x-www-form-urlencoded")) {
      return Object.fromEntries(new URLSearchParams(await req.clone().text()));
    }
    if (type.includes("application/json")) return (await req.clone().json()) ?? {};
  } catch {
    // Malformed body: NextAuth rejects it itself.
  }
  return {};
}

// Options are built per request: "Remember me" decides the session's lifetime.
async function handler(req: NextRequest, ctx: RouteContext): Promise<Response> {
  const [action, providerId] = (await ctx.params)?.nextauth ?? [];
  const plan = await planAuthRequest({
    action,
    providerId,
    method: req.method,
    headers: req.headers,
    cookie: (name) => req.cookies.get(name)?.value,
    readForm: () => readForm(req),
  });
  const state: AuthRequestState = {
    signInRemember: plan.signInRemember,
    visitorIp: visitorIp(req.headers),
  };
  // NextAuth v4's App Router form: (request, context, options).
  const runNextAuth = NextAuth as unknown as (
    req: NextRequest, ctx: RouteContext, options: ReturnType<typeof buildAuthOptions>,
  ) => Promise<Response>;
  const res = await runNextAuth(req, ctx, buildAuthOptions(state, NEXTAUTH_SECRET));
  return finalizeAuthResponse(res, plan, state.issuedRemember);
}

export { handler as GET, handler as POST };
