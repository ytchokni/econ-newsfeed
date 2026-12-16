import type { NextRequest } from "next/server";
import { proxyMeRequest } from "@/lib/me-proxy";

// Signed-in API calls: the session cookie is turned into a backend token here,
// on the server, so page JavaScript never sees one (see lib/me-proxy.ts).
// next.config.mjs leaves /api/me/ out of its /api rewrite so this route runs.

export const dynamic = "force-dynamic";

type RouteContext = { params: Promise<{ path?: string[] }> };

async function handler(request: NextRequest, ctx: RouteContext): Promise<Response> {
  return proxyMeRequest(request, (await ctx.params)?.path);
}

export { handler as GET, handler as POST, handler as PATCH, handler as DELETE };
