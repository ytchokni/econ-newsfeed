"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useAuth } from "@/lib/auth";
import { updateNotificationPrefs, useCapabilities, useNotificationPrefs } from "@/lib/api";

/** Set for this browser session when the question is put off ("Not now", ✕, Escape). */
export const DIGEST_PROMPT_DISMISSED_KEY = "digest-signup-prompt-dismissed";

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])';

function wasDismissedThisSession(): boolean {
  try {
    return window.sessionStorage.getItem(DIGEST_PROMPT_DISMISSED_KEY) === "1";
  } catch {
    return false;
  }
}

/**
 * The sign-up question about the weekly digest, shown after an account is
 * created (Google and email sign-in alike: the backend marks a new account
 * with `digest_choice_pending`). The box starts unchecked, so the digest is
 * sent only to people who ask for it. Saving an answer closes the question
 * for good; "Not now", ✕ and Escape close it for this browser session and
 * leave it open on the server, so it is asked again on a later visit. It is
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
  // Read once on the client; the first render is empty either way (prefs not loaded yet).
  const [closed, setClosed] = useState(
    () => typeof window !== "undefined" && wasDismissedThisSession(),
  );
  const dialogRef = useRef<HTMLDivElement>(null);
  const checkboxRef = useRef<HTMLInputElement>(null);

  const open = Boolean(
    digestAvailable && accessToken && prefs?.digest_choice_pending && !closed,
  );

  const dismiss = useCallback(() => {
    try {
      window.sessionStorage.setItem(DIGEST_PROMPT_DISMISSED_KEY, "1");
    } catch {
      // Storage blocked: the question still closes until the next page load.
    }
    setClosed(true);
  }, []);

  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement as HTMLElement | null;
    checkboxRef.current?.focus();
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        dismiss();
        return;
      }
      if (e.key !== "Tab" || !dialogRef.current) return;
      // Keep focus inside the dialog while it is open.
      const items = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE));
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      if (e.shiftKey && (active === first || !dialogRef.current.contains(active))) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (active === last || !dialogRef.current.contains(active))) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus?.();
    };
  }, [open, dismiss]);

  if (!open || !prefs || !accessToken) return null;

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await updateNotificationPrefs({ digest_enabled: wantsDigest }, accessToken);
      setClosed(true);
      // Same SWR key as the settings page, so its switch shows the answer.
      mutate({ ...prefs, digest_enabled: wantsDigest, digest_choice_pending: false }, false);
    } catch {
      setError("Could not save your choice. Please try again, or choose “Not now”.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-[100] flex items-center justify-center bg-black/50 backdrop-blur-sm"
      onClick={dismiss}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="digest-signup-title"
        className="relative bg-[var(--bg-card)] rounded-2xl shadow-2xl w-full max-w-sm mx-4 p-8"
        onClick={(e) => e.stopPropagation()}
      >
        <button
          type="button"
          onClick={dismiss}
          aria-label="Close"
          className="absolute top-4 right-4 text-[var(--text-muted)] hover:text-[var(--text-primary)] text-lg"
        >
          &times;
        </button>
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
              ref={checkboxRef}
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
          <button
            type="button"
            onClick={dismiss}
            className="mt-2 w-full rounded-lg px-4 py-2 text-sm font-medium text-[var(--text-muted)] hover:text-[var(--text-primary)]"
          >
            Not now
          </button>
        </form>
      </div>
    </div>
  );
}
