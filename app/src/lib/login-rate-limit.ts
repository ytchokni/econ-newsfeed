// Per-IP brute-force limit for the admin login route (app/api/admin/login).
//
// The admin dashboard authenticates with a single shared password
// (ADMIN_PASSWORD), compared in the Next.js login route itself — it never
// reaches the backend, so the backend's slowapi limits do not cover it, and
// proxy.ts deliberately excludes /api/admin from its own throttling. Without a
// limit here, password guessing is bounded only by ADMIN_PASSWORD's strength
// and network throughput. This caps attempts per visitor IP, reusing the
// in-process FixedWindowLimiter already used for detail pages
// (see page-rate-limit.ts).
//
// Counts live in this process's memory: the frontend runs as one Node process,
// so they are global, and they reset on restart. That is acceptable for a
// low-volume, high-value endpoint as defense-in-depth — a restart loop would
// clear the counters, but admin login is not a request path a restart loop
// would be driven by.

import { FixedWindowLimiter, type WindowLimit } from "@/lib/page-rate-limit";

// 5/minute lets a legitimate admin retype a mistyped password a few times;
// the 30/hour ceiling stops slow-drip guessing that stays under the per-minute
// cap, holding a single IP to at most ~720 attempts a day. Both are trivially
// above real admin use and far below what a brute-force needs against a strong
// random password.
export const LOGIN_LIMITS: WindowLimit[] = [
  { limit: 5, windowMs: 60_000 }, // per minute
  { limit: 30, windowMs: 3_600_000 }, // per hour
];

export const loginLimiter = new FixedWindowLimiter(LOGIN_LIMITS);
