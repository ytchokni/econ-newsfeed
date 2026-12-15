import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Settings",
  robots: { index: false, follow: false },
};

// Rendered per request so the strict nonce-based CSP applies (see lib/csp.ts).
// The page itself is a client component, so the route-segment config lives here
// in the (server) layout.
export const dynamic = "force-dynamic";

export default function SettingsLayout({ children }: { children: React.ReactNode }) {
  return children;
}
