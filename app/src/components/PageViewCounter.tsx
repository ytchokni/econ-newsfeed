"use client";

import { useEffect, useRef } from "react";
import { usePathname } from "next/navigation";
import {
  countUrl,
  externalReferrer,
  isExcludedPath,
  sendPageView,
  statsEndpoint,
  visitorOptedOut,
} from "@/lib/page-view";

/** After a client navigation the new page's <title> can arrive a moment later. */
export const TITLE_DELAY_MS = 1000;

/**
 * Counts one page view per path change with the self-hosted, cookie-free
 * counter (lib/page-view.ts). Mounted once in the root layout, so it sees
 * every App Router navigation. It keys on the pathname only: the newsfeed's
 * filter changes and the researcher tabs rewrite the query string with
 * history.replaceState, which leaves the pathname alone and counts nothing.
 * Renders nothing, and does nothing at all without
 * NEXT_PUBLIC_STATS_ENDPOINT (local dev, tests, previews).
 */
export default function PageViewCounter() {
  const pathname = usePathname();
  const counted = useRef<string | null>(null);
  const lastTitle = useRef<string | null>(null);

  useEffect(() => {
    const endpoint = statsEndpoint(process.env.NEXT_PUBLIC_STATS_ENDPOINT);
    if (!endpoint || !pathname || pathname === counted.current) return;
    const firstView = counted.current === null;
    // Recorded for excluded pages too, so returning from /admin counts again.
    counted.current = pathname;
    if (isExcludedPath(pathname) || visitorOptedOut(navigator as Navigator & { globalPrivacyControl?: boolean })) {
      return;
    }

    const referrer = firstView ? externalReferrer(document.referrer, window.location.origin) : "";

    let sent = false;
    const send = () => {
      if (sent) return;
      sent = true;
      // A title still equal to the previous page's has not been updated yet;
      // leave it out rather than file this path under the wrong title.
      const title = !firstView && document.title === lastTitle.current ? "" : document.title;
      lastTitle.current = document.title;
      sendPageView(countUrl(endpoint, { path: pathname, title, referrer }));
    };

    if (firstView) {
      send();
      return;
    }
    const timer = window.setTimeout(send, TITLE_DELAY_MS);
    window.addEventListener("pagehide", send);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("pagehide", send);
      // The next navigation (or unmount) came first: count this one now.
      send();
    };
  }, [pathname]);

  return null;
}
