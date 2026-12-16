"use client";

import { useState } from "react";
import Link from "next/link";
import { useAuth } from "@/lib/auth";
import { updateNotificationPrefs, useCapabilities, useNotificationPrefs } from "@/lib/api";

/**
 * The sign-up question about the weekly digest, shown once after an account
 * is created (Google and email sign-in alike: the backend marks a new account
 * with `digest_choice_pending`). The box starts unchecked, so the digest is
 * sent only to people who ask for it. Any answer closes the question; it is
 * not shown while digest delivery is unavailable.
 */
export default function DigestSignupPrompt() {
  const { isAuthenticated, accessToken } = useAuth();
  // Signed-in visitors only: anonymous page views make no extra request.
  const { data: capabilities, error: capabilityError } = useCapabilities(isAuthenticated);
  const digestAvailable = !capabilityError && capabilities?.weekly_digest_available === true;
  const { data: prefs, mutate } = useNotificationPrefs(
    isAuthenticated && digestAvailable ? accessToken : null,
  );
  const [wantsDigest, setWantsDigest] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answered, setAnswered] = useState(false);

  if (!digestAvailable || !accessToken || !prefs?.digest_choice_pending || answered) {
    return null;
  }

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await updateNotificationPrefs({ digest_enabled: wantsDigest }, accessToken);
      setAnswered(true);
      // Same SWR key as the settings page, so its switch shows the answer.
      mutate({ ...prefs, digest_enabled: wantsDigest, digest_choice_pending: false }, false);
    } catch {
      setError("Could not save your choice. Please try again.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/50 backdrop-blur-sm">
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="digest-signup-title"
        className="bg-[var(--bg-card)] rounded-2xl shadow-2xl w-full max-w-sm mx-4 p-8"
      >
        <h2 id="digest-signup-title" className="text-xl font-bold text-[var(--text-primary)] mb-2">
          Welcome to Econ Newsfeed
        </h2>
        <p className="text-sm text-[var(--text-muted)] mb-5 leading-relaxed">
          Follow researchers to see their new papers in your Following feed.
        </p>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <label className="flex items-start gap-3 text-sm text-[var(--text-primary)] cursor-pointer">
            <input
              type="checkbox"
              checked={wantsDigest}
              onChange={(e) => setWantsDigest(e.target.checked)}
              className="mt-0.5 h-4 w-4 shrink-0 accent-[var(--accent)]"
            />
            <span>Send me the weekly digest of new papers from researchers I follow</span>
          </label>
          <p className="mt-2 ml-7 text-xs text-[var(--text-muted)] leading-relaxed">
            One email on Monday mornings. You can change this any time in{" "}
            <Link href="/settings" className="text-[var(--link)] hover:underline">
              Settings
            </Link>
            , and every digest has an unsubscribe link. See our{" "}
            <Link href="/privacy" className="text-[var(--link)] hover:underline">
              privacy policy
            </Link>
            .
          </p>
          {error && (
            <p role="alert" className="mt-3 text-sm text-red-600">
              {error}
            </p>
          )}
          <button
            type="submit"
            disabled={saving}
            className="mt-6 w-full rounded-lg bg-[var(--accent)] px-4 py-3 text-sm font-semibold text-white hover:opacity-90 disabled:opacity-60"
          >
            {saving ? "Saving…" : "Continue"}
          </button>
        </form>
      </div>
    </div>
  );
}
