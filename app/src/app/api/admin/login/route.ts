import { NextRequest, NextResponse } from "next/server";
import { createHmac, timingSafeEqual } from "crypto";
import { visitorIp } from "@/lib/internal-api";
import { loginLimiter } from "@/lib/login-rate-limit";

const ADMIN_PASSWORD = process.env.ADMIN_PASSWORD || "";
const COOKIE_NAME = "admin_session";
const COOKIE_MAX_AGE = 7 * 24 * 60 * 60; // 7 days in seconds

function signToken(timestamp: number): string {
  return createHmac("sha256", ADMIN_PASSWORD)
    .update(String(timestamp))
    .digest("hex");
}

export async function POST(request: NextRequest) {
  if (!ADMIN_PASSWORD) {
    return NextResponse.json(
      { error: "Admin not configured" },
      { status: 500 }
    );
  }

  const body = await request.json().catch(() => null);
  const password = body?.password || "";

  if (typeof password !== "string" || password.length === 0) {
    return NextResponse.json({ error: "Password required" }, { status: 400 });
  }

  // Rate-limit password guessing per visitor IP. This route compares the
  // password locally (it never reaches the backend's slowapi limits, and
  // proxy.ts excludes /api/admin from its throttling), so without this a
  // brute-force is bounded only by ADMIN_PASSWORD's strength. Only genuine
  // attempts (a non-empty password) are counted, so the limit is spent on
  // guesses rather than on malformed requests. Caddy sets X-Real-IP in
  // production; a missing IP shares one "unknown" bucket, so the limit still
  // applies (fails closed) rather than being skipped.
  const ip = visitorIp(request.headers);
  const { allowed, retryAfterSeconds, log } = loginLimiter.hit(ip);
  if (!allowed) {
    if (log) console.warn(`admin_login_rate_limited ip=${ip}`);
    return NextResponse.json(
      { error: "Too many attempts. Please try again later." },
      {
        status: 429,
        headers: {
          "Retry-After": String(retryAfterSeconds),
          "Cache-Control": "no-store",
        },
      },
    );
  }

  // Constant-time comparison
  const a = Buffer.from(password);
  const b = Buffer.from(ADMIN_PASSWORD);
  const valid =
    a.length === b.length && timingSafeEqual(a, b);

  if (!valid) {
    return NextResponse.json({ error: "Invalid password" }, { status: 401 });
  }

  const timestamp = Date.now();
  const token = `${timestamp}.${signToken(timestamp)}`;

  const response = NextResponse.json({ ok: true });
  response.cookies.set(COOKIE_NAME, token, {
    httpOnly: true,
    secure: process.env.NODE_ENV === "production",
    sameSite: "strict",
    maxAge: COOKIE_MAX_AGE,
    path: "/",
  });
  return response;
}
