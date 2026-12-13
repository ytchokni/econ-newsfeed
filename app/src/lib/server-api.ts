// Server-side fetches from the backend API (pages, sitemap). Not for client code.
import { internalApiHeaders } from "./internal-api";

export function apiBase(env: NodeJS.ProcessEnv = process.env): string {
  return env.API_INTERNAL_URL || "http://localhost:8000";
}

/**
 * Headers for server-side backend calls. Pages are rendered once and cached
 * (ISR) for every visitor, so these name no visitor. With INTERNAL_API_KEY
 * (same value as on the API) the backend treats them as the frontend itself:
 * no rate limit, no paging caps.
 */
export function backendHeaders(env: NodeJS.ProcessEnv = process.env): Record<string, string> {
  return internalApiHeaders(undefined, env);
}

export class BackendError extends Error {
  constructor(readonly status: number, path: string) {
    super(`Backend returned ${status} for ${path}`);
    this.name = "BackendError";
  }

  /** The request itself was bad (not rate limiting or a server fault). */
  get isClientError(): boolean {
    return this.status >= 400 && this.status < 500 && this.status !== 429;
  }
}

/**
 * GET a backend JSON resource. Returns null only on 404, so missing records
 * become real 404 pages; any other failure (including a 429) throws (a 5xx
 * page), which tells crawlers to retry instead of dropping the URL.
 * Reads no request headers, so pages using it can be cached (ISR).
 */
export async function fetchBackend<T>(path: string, revalidate: number): Promise<T | null> {
  const res = await fetch(`${apiBase()}${path}`, { headers: backendHeaders(), next: { revalidate } });
  if (res.status === 404) return null;
  if (!res.ok) throw new BackendError(res.status, path);
  return res.json() as Promise<T>;
}
