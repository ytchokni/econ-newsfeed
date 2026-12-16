"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { signOut } from "next-auth/react";
import Link from "next/link";
import { useAuth } from "@/lib/auth";

/**
 * Account menu for a signed-in visitor (WAI-ARIA menu button pattern):
 * Enter, Space or ArrowDown opens it on the first item, ArrowUp on the last;
 * arrows, Home and End move between items; Escape closes it and returns
 * focus to the button; Tab or a click or tap outside closes it.
 */
export default function UserMenu() {
  const { user } = useAuth();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const itemRefs = useRef<(HTMLElement | null)[]>([]);
  const pendingFocus = useRef<number | null>(null);
  const menuId = useId();

  const focusItem = useCallback((index: number) => {
    const items = itemRefs.current.filter(Boolean) as HTMLElement[];
    if (items.length === 0) return;
    items[(index + items.length) % items.length].focus();
  }, []);

  const openMenu = useCallback((focusIndex: number) => {
    pendingFocus.current = focusIndex;
    setOpen(true);
  }, []);

  const closeMenu = useCallback((returnFocus: boolean) => {
    setOpen(false);
    if (returnFocus) buttonRef.current?.focus();
  }, []);

  useEffect(() => {
    if (!open) return;
    if (pendingFocus.current !== null) {
      focusItem(pendingFocus.current);
      pendingFocus.current = null;
    }
    // pointerdown covers mouse, touch and pen.
    function handlePointerDown(e: PointerEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    }
    document.addEventListener("pointerdown", handlePointerDown);
    return () => document.removeEventListener("pointerdown", handlePointerDown);
  }, [open, focusItem]);

  if (!user) return null;

  const label = user.name || user.email || "Account";

  function onButtonKeyDown(e: KeyboardEvent<HTMLButtonElement>) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      openMenu(0);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      openMenu(-1);
    } else if (e.key === "Escape" && open) {
      e.preventDefault();
      closeMenu(true);
    }
  }

  function onMenuKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    const items = itemRefs.current.filter(Boolean) as HTMLElement[];
    const current = items.indexOf(document.activeElement as HTMLElement);
    if (e.key === "Escape") {
      e.preventDefault();
      closeMenu(true);
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      focusItem(current + 1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      focusItem(current - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      focusItem(0);
    } else if (e.key === "End") {
      e.preventDefault();
      focusItem(-1);
    } else if (e.key === "Tab") {
      setOpen(false);
    }
  }

  const itemClass =
    "block w-full text-left px-3 py-2.5 font-sans text-sm text-[var(--text-secondary)] hover:bg-[var(--border-light)] focus:bg-[var(--border-light)] focus:outline-none transition-colors";

  return (
    <div className="relative" ref={ref}>
      <button
        ref={buttonRef}
        type="button"
        onClick={() => (open ? closeMenu(false) : openMenu(0))}
        onKeyDown={onButtonKeyDown}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        aria-label={`Account menu for ${label}`}
        className="flex items-center gap-2 rounded-full hover:opacity-80 transition-opacity focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
      >
        {user.image ? (
          <img
            src={user.image}
            alt=""
            className="w-7 h-7 rounded-full"
            referrerPolicy="no-referrer"
          />
        ) : (
          <span
            aria-hidden="true"
            className="w-7 h-7 rounded-full bg-[var(--accent)] flex items-center justify-center text-white text-xs font-bold"
          >
            {label[0].toUpperCase()}
          </span>
        )}
        <span aria-hidden="true" className="font-sans text-xs text-[var(--muted)] hidden sm:inline">
          {user.name?.split(" ")[0]}
        </span>
      </button>

      {open && (
        <div
          id={menuId}
          role="menu"
          aria-label="Account"
          onKeyDown={onMenuKeyDown}
          className="absolute right-0 top-full mt-2 w-56 max-w-[calc(100vw-2rem)] rounded-lg bg-[var(--bg-card)] shadow-lg border border-[var(--border)] py-1 z-50"
        >
          <div role="none" className="px-3 py-2 border-b border-[var(--border)]">
            <p className="font-sans text-sm font-medium text-[var(--text-primary)] truncate">
              {user.name}
            </p>
            <p className="font-sans text-xs text-[var(--text-muted)] truncate">
              {user.email}
            </p>
          </div>
          <Link
            ref={(el) => { itemRefs.current[0] = el; }}
            href="/settings"
            role="menuitem"
            tabIndex={-1}
            onClick={() => setOpen(false)}
            className={itemClass}
          >
            Settings
          </Link>
          <Link
            ref={(el) => { itemRefs.current[1] = el; }}
            href="/tracked"
            role="menuitem"
            tabIndex={-1}
            onClick={() => setOpen(false)}
            className={itemClass}
          >
            Tracked papers
          </Link>
          <button
            ref={(el) => { itemRefs.current[2] = el; }}
            type="button"
            role="menuitem"
            tabIndex={-1}
            onClick={() => {
              setOpen(false);
              signOut();
            }}
            className={itemClass}
          >
            Sign out
          </button>
        </div>
      )}
    </div>
  );
}
