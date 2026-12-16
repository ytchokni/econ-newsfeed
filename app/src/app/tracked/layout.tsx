import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Tracked papers",
  robots: { index: false, follow: false },
};

// Rendered per request so the strict nonce-based CSP applies (see lib/csp.ts),
// like /settings: the page itself is a client component.
export const dynamic = "force-dynamic";

export default function TrackedLayout({ children }: { children: React.ReactNode }) {
  return children;
}
