// Cookie-free page-view counting with the self-hosted GoatCounter (the
// `stats` Compose service, proxied by Caddy at /stats/). See
// components/PageViewCounter.tsx for when a view is sent.
//
// What is sent: the page path (never the query string, which can hold search
// terms or unsubscribe tokens), the page title, and for the first page of a
// visit the referring site (origin and path only). Nothing else is read from
// the browser; GoatCounter derives browser, OS and country from the request
// and stores only aggregate counts (see the privacy page).

/**
 * The count endpoint from NEXT_PUBLIC_STATS_ENDPOINT, or null when counting is
 * off. Only a same-origin path (e.g. "/stats/count") is accepted, so the
 * Content-Security-Policy's connect-src 'self' covers it and no request ever
 * leaves the site's origin.
 */
export function statsEndpoint(value: string | undefined): string | null {
  const endpoint = (value ?? "").trim();
  return /^\/(?![/\\])[^\s?#\\]*$/.test(endpoint) ? endpoint : null;
}

/** The admin dashboard is never counted. */
export function isExcludedPath(pathname: string): boolean {
  return pathname === "/admin" || pathname.startsWith("/admin/");
}

type PrivacySignals = {
  doNotTrack?: string | null;
  globalPrivacyControl?: boolean;
  webdriver?: boolean;
};

/**
 * Visitors who ask not to be tracked (Do Not Track, Global Privacy Control)
 * and automated browsers are not counted at all.
 */
export function visitorOptedOut(nav: PrivacySignals): boolean {
  return nav.doNotTrack === "1" || nav.globalPrivacyControl === true || nav.webdriver === true;
}

/** The referring page as origin + path, or "" for none or an internal link. */
export function externalReferrer(referrer: string, origin: string): string {
  if (!referrer) return "";
  try {
    const url = new URL(referrer);
    if (url.origin === origin || !/^https?:$/.test(url.protocol)) return "";
    return `${url.origin}${url.pathname}`;
  } catch {
    return "";
  }
}

export function countUrl(
  endpoint: string,
  view: { path: string; title?: string; referrer?: string },
): string {
  const params = new URLSearchParams({ p: view.path.slice(0, 2048) });
  if (view.title) params.set("t", view.title.slice(0, 1024));
  if (view.referrer) params.set("r", view.referrer.slice(0, 2048));
  return `${endpoint}?${params.toString()}`;
}

/** Fire-and-forget; keepalive lets a view sent on page hide still arrive. */
export function sendPageView(url: string): void {
  try {
    void fetch(url, {
      method: "POST",
      keepalive: true,
      credentials: "omit",
      mode: "same-origin",
      cache: "no-store",
    }).catch(() => {});
  } catch {
    // Counting must never break the page.
  }
}
