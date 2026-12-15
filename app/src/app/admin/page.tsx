import { Metadata } from "next";
import AdminDashboard from "./AdminDashboard";

// Rendered per request so the strict nonce-based CSP applies (see lib/csp.ts).
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "Admin Dashboard",
  robots: "noindex, nofollow",
};

export default function AdminPage() {
  return <AdminDashboard />;
}
