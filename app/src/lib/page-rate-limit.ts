// Per-visitor limit on paper and researcher detail pages, applied by proxy.ts.
//
// These pages are cached (ISR), so their renders cannot see the visitor and
// call the backend in its exempt `internal` tier. Each cache miss is a render
// plus a backend call, and Caddy 2.6 on the host has no rate limiting, so a
// scraper walking distinct IDs is stopped here instead: the proxy runs on
// every request, cache hit or not. The limits match the backend's `ssr` tier
// (RATE_LIMIT_SSR), which limited these renders per visitor when they were
// dynamic. A person reading pages stays far below them.
//
// Counts live in this process's memory: the frontend runs as one Node process,
// so they are global, and they reset on restart.

export interface WindowLimit {
  limit: number;
  windowMs: number;
}

export const DETAIL_PAGE_LIMITS: WindowLimit[] = [
  { limit: 120, windowMs: 60_000 }, // per minute
  { limit: 3000, windowMs: 3_600_000 }, // per hour
];

// Visitors tracked at most; expired entries are swept before this is reached.
const MAX_TRACKED = 50_000;

interface Entry {
  windows: number[]; // window index per limit
  counts: number[];
  expires: number; // when the longest window ends
  loggedAt: number; // last refusal reported for logging
}

export interface RateLimitResult {
  allowed: boolean;
  retryAfterSeconds: number;
  /** A refusal worth logging: at most one per visitor a minute. */
  log: boolean;
}

export class FixedWindowLimiter {
  private entries = new Map<string, Entry>();

  constructor(
    private readonly limits: WindowLimit[],
    private readonly maxTracked = MAX_TRACKED,
  ) {}

  hit(key: string, now = Date.now()): RateLimitResult {
    let entry = this.entries.get(key);
    if (!entry) {
      if (this.entries.size >= this.maxTracked) this.sweep(now);
      if (this.entries.size >= this.maxTracked) {
        // Still full of live visitors: drop the oldest (Map keeps insertion order).
        const oldest = this.entries.keys().next().value;
        if (oldest !== undefined) this.entries.delete(oldest);
      }
      entry = { windows: this.limits.map(() => -1), counts: this.limits.map(() => 0), expires: 0, loggedAt: -Infinity };
      this.entries.set(key, entry);
    }

    let retryAfterMs = 0;
    this.limits.forEach(({ limit, windowMs }, i) => {
      const window = Math.floor(now / windowMs);
      if (entry.windows[i] !== window) {
        entry.windows[i] = window;
        entry.counts[i] = 0;
      }
      if (entry.counts[i] >= limit) {
        retryAfterMs = Math.max(retryAfterMs, (window + 1) * windowMs - now);
      }
    });
    entry.expires = Math.max(
      ...this.limits.map(({ windowMs }) => (Math.floor(now / windowMs) + 1) * windowMs),
    );
    if (retryAfterMs > 0) {
      const log = now - entry.loggedAt >= 60_000;
      if (log) entry.loggedAt = now;
      return { allowed: false, retryAfterSeconds: Math.ceil(retryAfterMs / 1000), log };
    }
    entry.counts = entry.counts.map((c) => c + 1);
    return { allowed: true, retryAfterSeconds: 0, log: false };
  }

  get size(): number {
    return this.entries.size;
  }

  private sweep(now: number) {
    for (const [key, entry] of this.entries) {
      if (entry.expires <= now) this.entries.delete(key);
    }
  }
}

export const detailPageLimiter = new FixedWindowLimiter(DETAIL_PAGE_LIMITS);
