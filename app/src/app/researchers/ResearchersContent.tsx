"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams, useRouter, usePathname } from "next/navigation";
import { useFilterOptions, useResearchersPage } from "@/lib/api";
import type { ResearcherFilters } from "@/lib/types";
import { joinInstitutions, splitInstitutions } from "@/lib/institution-list";
import ResearcherCard from "@/components/ResearcherCard";
import SuggestedResearchers from "@/components/SuggestedResearchers";
import ResearcherCardSkeleton from "@/components/ResearcherCardSkeleton";
import ErrorMessage from "@/components/ErrorMessage";
import EmptyState from "@/components/EmptyState";
import SearchableCheckboxDropdown from "@/components/SearchableCheckboxDropdown";
import SearchInput from "@/components/SearchInput";
import ActiveFilterChips from "@/components/ActiveFilterChips";
import type { FilterChip } from "@/components/ActiveFilterChips";

const FILTER_PARAM_KEYS = ["institution", "field", "position", "search", "preset"] as const satisfies readonly (keyof ResearcherFilters)[];

const PRESET_LABELS: Record<string, string> = {
  top5_rr_accepted: "R&R / Accepted at Top-5",
  top20: "Top-20 Departments",
  has_top5: "Researchers with a Top-5",
};

const RESEARCHER_PRESETS = [
  { value: "top5_rr_accepted", label: "R&R / Accepted at Top-5" },
  { value: "top20", label: "Top-20 Depts" },
  { value: "has_top5", label: "Has Top-5" },
];

function filtersFromParams(params: URLSearchParams): ResearcherFilters {
  const filters: ResearcherFilters = {};
  for (const key of FILTER_PARAM_KEYS) {
    const val = params.get(key);
    if (val) (filters as Record<string, string>)[key] = val;
  }
  return filters;
}

function filtersToParams(filters: ResearcherFilters): URLSearchParams {
  const params = new URLSearchParams();
  for (const key of FILTER_PARAM_KEYS) {
    const val = (filters as Record<string, string | undefined>)[key];
    if (val) params.set(key, val);
  }
  return params;
}

export default function ResearchersContent() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();

  const [filters, setFilters] = useState<ResearcherFilters>(() =>
    filtersFromParams(searchParams)
  );
  const [page, setPage] = useState(() => {
    const requestedPage = Number(searchParams.get("page"));
    return Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1;
  });
  const { data: filterOptions } = useFilterOptions();
  const hasAnyFilter = !!(filters.search || filters.institution || filters.field || filters.position || filters.preset);
  const { data, error, isLoading } = useResearchersPage(hasAnyFilter ? filters : undefined, page, !hasAnyFilter);
  const researchers = data?.items;
  // While the next query loads, the previous results stay on screen, dimmed.
  const isStale = isLoading && data !== undefined;

  if (data && !isStale && data.page === page && page > Math.max(1, data.pages)) {
    setPage(Math.max(1, data.pages));
  }

  const isInitialMount = useRef(true);
  useEffect(() => {
    if (isInitialMount.current) {
      isInitialMount.current = false;
      return;
    }
    const params = filtersToParams(filters);
    if (page > 1 && hasAnyFilter) params.set("page", String(page));
    const qs = params.toString();
    const next = qs ? `${pathname}?${qs}` : pathname;
    router.replace(next, { scroll: false });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filters, pathname, page, hasAnyFilter]);

  const handleFilterChange = useCallback((next: ResearcherFilters) => {
    setFilters(next);
    setPage(1);
  }, []);

  const clearAll = useCallback(() => {
    setFilters({});
    setPage(1);
  }, []);

  const institutionOptions = (filterOptions?.institutions ?? []).map((i) => ({
    label: i,
    value: i,
  }));
  const positionOptions = (filterOptions?.positions ?? []).map((p) => ({
    label: p,
    value: p,
  }));
  const fieldOptions = (filterOptions?.fields ?? []).map((f) => ({
    label: f.name,
    value: f.slug,
  }));

  const selectedInstitutions = splitInstitutions(filters.institution);
  const selectedPositions = filters.position ? filters.position.split(",") : [];
  const selectedFields = filters.field ? filters.field.split(",") : [];

  const handleInstitutionChange = useCallback((selected: string[]) => {
    setPage(1);
    setFilters((prev) => ({
      ...prev,
      institution: selected.length > 0 ? joinInstitutions(selected) : undefined,
    }));
  }, []);

  const handlePositionChange = useCallback((selected: string[]) => {
    setPage(1);
    setFilters((prev) => ({ ...prev, position: selected.join(",") || undefined }));
  }, []);

  const handleFieldChange = useCallback((selected: string[]) => {
    setPage(1);
    setFilters((prev) => ({ ...prev, field: selected.join(",") || undefined }));
  }, []);

  const handlePresetClick = useCallback((value: string) => {
    setPage(1);
    setFilters((prev) => ({
      ...prev,
      preset: prev.preset === value ? undefined : value,
    }));
  }, []);

  /* ---------- build chips ---------- */

  const chips = useMemo<FilterChip[]>(() => {
    const result: FilterChip[] = [];

    if (filters.preset) {
      result.push({
        key: `preset:${filters.preset}`,
        label: PRESET_LABELS[filters.preset] ?? filters.preset,
        onRemove: () => handleFilterChange({ ...filters, preset: undefined }),
      });
    }

    for (const inst of selectedInstitutions) {
      result.push({
        key: `inst:${inst}`,
        label: inst,
        onRemove: () => {
          const remaining = selectedInstitutions.filter((i) => i !== inst);
          handleFilterChange({
            ...filters,
            institution: remaining.length > 0 ? joinInstitutions(remaining) : undefined,
          });
        },
      });
    }

    for (const field of selectedFields) {
      const opt = fieldOptions.find((f) => f.value === field);
      result.push({
        key: `field:${field}`,
        label: opt?.label ?? field,
        onRemove: () => {
          const remaining = selectedFields.filter((f) => f !== field);
          handleFilterChange({
            ...filters,
            field: remaining.length > 0 ? remaining.join(",") : undefined,
          });
        },
      });
    }

    for (const pos of selectedPositions) {
      result.push({
        key: `pos:${pos}`,
        label: pos,
        onRemove: () => {
          const remaining = selectedPositions.filter((p) => p !== pos);
          handleFilterChange({
            ...filters,
            position: remaining.length > 0 ? remaining.join(",") : undefined,
          });
        },
      });
    }

    // The search box already shows the query and has its own clear button.
    return result;
  }, [filters, selectedInstitutions, selectedFields, selectedPositions, fieldOptions, handleFilterChange]);

  return (
    <div>
      {/* Search + Quick-filter presets */}
      <div className="flex items-center justify-between gap-[18px] flex-wrap">
        <div className="flex-1 min-w-[240px] max-w-[360px]">
          <SearchInput
            value={filters.search ?? ""}
            onChange={(v) => handleFilterChange({ ...filters, search: v || undefined })}
            placeholder="Search by name or institution..."
          />
        </div>
        <div className="flex gap-2 flex-wrap">
          {RESEARCHER_PRESETS.map((p) => (
            <button
              key={p.value}
              onClick={() => handlePresetClick(p.value)}
              className="text-xs font-medium tracking-[0.01em] px-[13px] py-[7px] rounded-sm cursor-pointer border bg-transparent text-[var(--ink2)] border-[var(--line2)] hover:border-[var(--muted)] transition-colors"
            >
              {p.label}
            </button>
          ))}
        </div>
      </div>

      {/* Filters row */}
      <div className="mt-4 flex items-center gap-3 flex-wrap">
        <span className="text-[10px] font-bold tracking-[0.16em] uppercase text-[var(--muted)]">
          Filter
        </span>

        <SearchableCheckboxDropdown
          label="Institution"
          options={institutionOptions}
          selected={selectedInstitutions}
          onChange={handleInstitutionChange}
          requireSearch
        />

        <SearchableCheckboxDropdown
          label="Field"
          options={fieldOptions}
          selected={selectedFields}
          onChange={handleFieldChange}
          requireSearch
        />

        <SearchableCheckboxDropdown
          label="Position"
          options={positionOptions}
          selected={selectedPositions}
          onChange={handlePositionChange}
          requireSearch
        />
      </div>

      {/* Active filter chips */}
      <ActiveFilterChips chips={chips} onClearAll={clearAll} />

      {/* Results line */}
      {hasAnyFilter && (
        <div className="mt-[18px] flex items-center gap-[14px] min-h-[20px]">
          <p aria-live="polite" className="m-0 text-[13px] text-[var(--muted)]">
            {isLoading
              ? (data ? "Searching…" : "")
              : data && researchers && researchers.length > 0
                ? `Showing ${((data.page - 1) * data.per_page + 1).toLocaleString()}–${((data.page - 1) * data.per_page + researchers.length).toLocaleString()} of ${data.total.toLocaleString()} researchers`
                : ""}
          </p>
        </div>
      )}

      {hasAnyFilter && !isStale && data?.suggestion && filters.search && (
        <p role="status" className="mt-2 mb-0 text-[13px] text-[var(--ink2)]">
          {researchers?.every((r) => r.match === "similar") &&
            <>No exact matches for “{filters.search}”. </>}
          Did you mean{" "}
          <button
            type="button"
            onClick={() => handleFilterChange({ ...filters, search: data.suggestion ?? undefined })}
            className="p-0 bg-transparent border-none cursor-pointer font-semibold text-[var(--accent)] underline underline-offset-2"
          >
            {data.suggestion}
          </button>
          ?
        </p>
      )}

      {/* Content */}
      <div className="pb-[90px]">
        {!hasAnyFilter && (
          <>
            <SuggestedResearchers />
            <p className="mt-10 text-center text-sm text-[var(--muted)]">
              Search by name or apply a filter to find researchers.
            </p>
          </>
        )}

        {hasAnyFilter && isLoading && !data && (
          <div className="mt-8 space-y-0">
            {Array.from({ length: 3 }).map((_, i) => (
              <ResearcherCardSkeleton key={i} />
            ))}
          </div>
        )}

        {hasAnyFilter && error && !researchers && (
          <div className="mt-8">
            <ErrorMessage message="Failed to load researchers." />
          </div>
        )}

        {hasAnyFilter && !isLoading && researchers && researchers.length === 0 && (
          filters.search ? (
            <EmptyState
              message={`No researchers match “${filters.search}”.`}
              hint={
                <>
                  Check the spelling, try just the surname, or search an institution such as “DIW” or
                  “Harvard”.
                  {chips.length > 0 && " Other filters may be hiding matches."}
                </>
              }
              onClear={chips.length > 0 ? clearAll : undefined}
            />
          ) : (
            <EmptyState message="No researchers match the current filters." onClear={clearAll} />
          )
        )}

        {hasAnyFilter && researchers && researchers.length > 0 && (
          <div
            className={`mt-2 transition-opacity ${isStale ? "opacity-50" : ""}`}
            aria-busy={isStale}
          >
            {researchers.map((r) => (
              <ResearcherCard key={r.id} researcher={r} />
            ))}
          </div>
        )}

        {hasAnyFilter && data && data.pages > 1 && (
          <nav aria-label="Researcher result pages" className="flex items-center justify-center gap-3 pt-8">
            <button
              onClick={() => setPage((current) => Math.max(1, current - 1))}
              disabled={page <= 1 || isLoading}
              className="px-5 py-2 text-sm border border-[var(--line2)] rounded-sm disabled:opacity-40"
            >
              Previous
            </button>
            <span className="text-sm text-[var(--muted)]">Page {data.page} of {data.pages}</span>
            <button
              onClick={() => setPage((current) => current + 1)}
              disabled={page >= data.pages || isLoading}
              className="px-5 py-2 text-sm border border-[var(--line2)] rounded-sm disabled:opacity-40"
            >
              Next
            </button>
          </nav>
        )}
      </div>
    </div>
  );
}
