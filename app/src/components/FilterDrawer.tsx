"use client";

import { useEffect, useRef } from "react";
import ResearcherDropdown from "@/components/ResearcherDropdown";
import SearchableCheckboxDropdown from "@/components/SearchableCheckboxDropdown";

type DatePresetKey = "7d" | "month" | "quarter";

interface FilterDrawerProps {
  open: boolean;
  onClose: () => void;
  presets: { value: string; label: string }[];
  activePreset: string | undefined;
  onPresetClick: (value: string) => void;
  datePreset: DatePresetKey | null;
  onDatePreset: (key: DatePresetKey) => void;
  since: string | undefined;
  until: string | undefined;
  onSinceChange: (value: string) => void;
  onUntilChange: (value: string) => void;
  onAllTime: () => void;
  institutionOptions: { label: string; value: string }[];
  selectedInstitutions: string[];
  onInstitutionChange: (selected: string[]) => void;
  jelOptions: { label: string; value: string }[];
  selectedJelCodes: string[];
  onJelChange: (selected: string[]) => void;
  selectedResearchers: string[];
  onResearcherChange: (selected: string[]) => void;
  onResetAll: () => void;
  totalResults: number | null;
  minDate: string;
}

const DATE_PRESETS: { key: DatePresetKey; label: string }[] = [
  { key: "7d", label: "Last 7 days" },
  { key: "month", label: "This month" },
  { key: "quarter", label: "This quarter" },
];

export default function FilterDrawer({
  open,
  onClose,
  presets,
  activePreset,
  onPresetClick,
  datePreset,
  onDatePreset,
  since,
  until,
  onSinceChange,
  onUntilChange,
  onAllTime,
  institutionOptions,
  selectedInstitutions,
  onInstitutionChange,
  jelOptions,
  selectedJelCodes,
  onJelChange,
  selectedResearchers,
  onResearcherChange,
  onResetAll,
  totalResults,
  minDate,
}: FilterDrawerProps) {
  const panelRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef(onClose);
  useEffect(() => { closeRef.current = onClose; }, [onClose]);

  useEffect(() => {
    if (!open) return;
    const trigger = document.activeElement as HTMLElement | null;
    const panel = panelRef.current;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const focusable = () => Array.from(panel?.querySelectorAll<HTMLElement>(
      'button:not([disabled]), input:not([disabled]), select:not([disabled]), a[href], [tabindex="0"]'
    ) ?? []);
    focusable()[0]?.focus();
    function handleKey(e: KeyboardEvent) {
      if (e.defaultPrevented) return;
      if (e.key === "Escape") {
        e.preventDefault();
        closeRef.current();
      }
      if (e.key === "Tab") {
        const items = focusable();
        const first = items[0];
        const last = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last?.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first?.focus();
        }
      }
    }
    function keepFocus(e: FocusEvent) {
      if (!panel?.contains(e.target as Node)) focusable()[0]?.focus();
    }
    document.addEventListener("keydown", handleKey);
    document.addEventListener("focusin", keepFocus);
    return () => {
      document.removeEventListener("keydown", handleKey);
      document.removeEventListener("focusin", keepFocus);
      document.body.style.overflow = previousOverflow;
      trigger?.focus();
    };
  }, [open]);

  if (!open) return null;

  const hasActiveFilters = !!(
    activePreset || selectedInstitutions.length > 0 ||
    selectedJelCodes.length > 0 || selectedResearchers.length > 0 ||
    datePreset || since || until
  );

  return (
    <>
      {/* Backdrop */}
      <div
        className={`fixed inset-0 bg-black/20 z-40 transition-opacity duration-200 ${
          open ? "opacity-100" : "opacity-0 pointer-events-none"
        }`}
        onClick={onClose}
      />

      {/* Panel */}
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="filter-drawer-title"
        className={`fixed top-0 right-0 h-full w-[380px] max-w-[90vw] bg-white z-50 shadow-[-4px_0_24px_rgba(0,0,0,0.08)] flex flex-col transition-transform duration-200 ease-out ${
          open ? "translate-x-0" : "translate-x-full"
        }`}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 pt-6 pb-4">
          <h2 id="filter-drawer-title" className="text-xl font-bold text-[var(--ink)]">Filters</h2>
          <button
            onClick={onClose}
            className="text-[var(--muted)] hover:text-[var(--ink)] transition-colors text-xl leading-none cursor-pointer"
            aria-label="Close filters"
          >
            &times;
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-6 pb-6 space-y-7">
          {/* Quick Filters */}
          {presets.length > 0 && (
            <section>
              <h3 className="text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)] mb-3">
                Quick Filters
              </h3>
              <div className="flex flex-wrap gap-2">
                {presets.map((p) => (
                  <button
                    key={p.value}
                    onClick={() => onPresetClick(p.value)}
                    className={`text-xs font-medium px-[13px] py-[7px] rounded-sm cursor-pointer border transition-colors ${
                      activePreset === p.value
                        ? "bg-[var(--accent)] text-white border-[var(--accent)] hover:bg-[var(--accent-hover)] hover:border-[var(--accent-hover)]"
                        : "bg-transparent text-[var(--ink2)] border-[var(--line2)] hover:border-[var(--muted)] hover:bg-[var(--hover-bg)] hover:text-[var(--ink)]"
                    }`}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            </section>
          )}

          {/* Date */}
          <section>
            <h3 className="text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)] mb-3">
              Date
            </h3>
            <div className="flex flex-wrap gap-2 mb-4">
              <button
                onClick={onAllTime}
                className={`text-xs font-medium px-[13px] py-[7px] rounded-sm cursor-pointer border transition-colors ${
                  !datePreset && !since && !until
                    ? "bg-[var(--accent)] text-white border-[var(--accent)] hover:bg-[var(--accent-hover)] hover:border-[var(--accent-hover)]"
                    : "bg-transparent text-[var(--ink2)] border-[var(--line2)] hover:border-[var(--muted)] hover:bg-[var(--hover-bg)] hover:text-[var(--ink)]"
                }`}
              >
                All time
              </button>
              {DATE_PRESETS.map((dp) => (
                <button
                  key={dp.key}
                  onClick={() => onDatePreset(dp.key)}
                  className={`text-xs font-medium px-[13px] py-[7px] rounded-sm cursor-pointer border transition-colors ${
                    datePreset === dp.key
                      ? "bg-[var(--accent)] text-white border-[var(--accent)] hover:bg-[var(--accent-hover)] hover:border-[var(--accent-hover)]"
                      : "bg-transparent text-[var(--ink2)] border-[var(--line2)] hover:border-[var(--muted)] hover:bg-[var(--hover-bg)] hover:text-[var(--ink)]"
                  }`}
                >
                  {dp.label}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-[7px] text-[var(--muted)] text-xs">
              <span>From</span>
              <input
                type="date"
                aria-label="From date"
                value={since ?? ""}
                min={minDate}
                onChange={(e) => onSinceChange(e.target.value)}
                className="text-xs text-[var(--ink)] border border-[var(--line2)] rounded-sm px-2 py-1.5 bg-white flex-1"
              />
              <span>to</span>
              <input
                type="date"
                aria-label="To date"
                value={until ?? ""}
                min={minDate}
                onChange={(e) => onUntilChange(e.target.value)}
                className="text-xs text-[var(--ink)] border border-[var(--line2)] rounded-sm px-2 py-1.5 bg-white flex-1"
              />
            </div>
          </section>

          {/* Institution */}
          <section>
            <h3 className="text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)] mb-3">
              Institution
            </h3>
            <SearchableCheckboxDropdown
              label={selectedInstitutions.length > 0 ? `${selectedInstitutions.length} selected` : "All"}
              options={institutionOptions}
              selected={selectedInstitutions}
              onChange={onInstitutionChange}
              requireSearch
            />
          </section>

          {/* Field */}
          <section>
            <h3 className="text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)] mb-3">
              Field
            </h3>
            <SearchableCheckboxDropdown
              label={selectedJelCodes.length > 0 ? `${selectedJelCodes.length} selected` : "All"}
              options={jelOptions}
              selected={selectedJelCodes}
              onChange={onJelChange}
              requireSearch
            />
          </section>

          {/* Researcher */}
          <section>
            <h3 className="text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)] mb-3">
              Researcher
            </h3>
            <ResearcherDropdown selected={selectedResearchers} onChange={onResearcherChange} />
          </section>
        </div>

        {/* Footer */}
        <div className="border-t border-[var(--line)] px-6 py-4 flex items-center justify-between">
          {hasActiveFilters ? (
            <button
              onClick={onResetAll}
              className="text-sm text-[var(--muted)] hover:text-[var(--ink)] bg-transparent border-none cursor-pointer p-0 transition-colors"
            >
              Reset all
            </button>
          ) : (
            <span />
          )}
          <button
            onClick={onClose}
            className="text-sm font-semibold text-white bg-[var(--accent)] px-5 py-2 rounded-sm cursor-pointer border-none hover:brightness-110 transition-all"
          >
            {totalResults !== null
              ? `Show ${totalResults.toLocaleString()} result${totalResults === 1 ? "" : "s"}`
              : "Show results"}
          </button>
        </div>
      </div>
    </>
  );
}
