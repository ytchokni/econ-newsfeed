"use client";

import { useEffect, useRef, useState } from "react";

interface SearchInputProps {
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  maxLength?: number;
  /** Focus the field when "/" is pressed outside other inputs. */
  slashShortcut?: boolean;
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
}

export default function SearchInput({
  value,
  onChange,
  placeholder = "Search...",
  maxLength,
  slashShortcut = false,
}: SearchInputProps) {
  const [local, setLocal] = useState(value);
  const [previousValue, setPreviousValue] = useState(value);
  if (value !== previousValue) {
    setPreviousValue(value);
    setLocal(value);
  }
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const onChangeRef = useRef(onChange);

  useEffect(() => {
    onChangeRef.current = onChange;
  }, [onChange]);

  useEffect(() => {
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = null;
  }, [value]);

  useEffect(() => {
    return () => { if (timerRef.current) clearTimeout(timerRef.current); };
  }, []);

  useEffect(() => {
    if (!slashShortcut) return;
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey || e.defaultPrevented) return;
      if (isTypingTarget(e.target) || document.querySelector("[aria-modal='true']")) return;
      e.preventDefault();
      inputRef.current?.focus();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [slashShortcut]);

  const handleChange = (next: string) => {
    setLocal(next);
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      onChangeRef.current(next);
    }, 300);
  };

  // Enter searches at once instead of waiting for the debounce.
  const flush = () => {
    if (!timerRef.current) return;
    clearTimeout(timerRef.current);
    timerRef.current = null;
    onChangeRef.current(local);
  };

  const handleClear = () => {
    setLocal("");
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = null;
    onChange("");
    // The clear button unmounts once the field is empty; keep typing focus.
    inputRef.current?.focus();
  };

  return (
    <div role="search" className="flex items-center gap-[9px] border border-[var(--line2)] rounded-sm bg-white px-3 py-[9px] text-[var(--muted)] focus-within:border-[var(--ink2)]">
      <svg aria-hidden="true" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
        <circle cx="10.5" cy="10.5" r="7" />
        <line x1="21" y1="21" x2="16" y2="16" />
      </svg>
      <input
        ref={inputRef}
        type="text"
        inputMode="search"
        enterKeyHint="search"
        autoComplete="off"
        spellCheck={false}
        aria-label={placeholder.replace(/\.+$|…$/, "")}
        value={local}
        onChange={(e) => handleChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") flush();
          // Escape empties the field; a second Escape (already empty) does nothing.
          if (e.key === "Escape" && local) {
            e.preventDefault();
            handleClear();
          }
        }}
        placeholder={placeholder}
        maxLength={maxLength}
        aria-keyshortcuts={slashShortcut ? "/" : undefined}
        // 16px on phones: iOS zooms into smaller inputs on focus.
        className="border-none outline-none bg-transparent text-base sm:text-sm text-[var(--ink)] w-full min-w-0 placeholder:text-[var(--muted)]"
      />
      {local && (
        <button
          type="button"
          onClick={handleClear}
          aria-label="Clear search"
          // At least 32px to tap on phones; the icon stays small.
          className="flex items-center justify-center -my-2 -mr-2 w-8 h-8 shrink-0 text-[var(--muted)] hover:text-[var(--ink)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[var(--accent)] rounded-sm transition-colors"
        >
          <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
          </svg>
        </button>
      )}
    </div>
  );
}
