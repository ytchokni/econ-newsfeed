"use client";

import { useCallback, useId, useRef, useState } from "react";
import type { DragEvent } from "react";
import { previewBibImport, trackPapers } from "@/lib/api";
import { slimBibtex } from "@/lib/bibtex-slim";
import { statusPillConfig } from "@/lib/publication-utils";
import type { BibImportMatch, BibImportPreview } from "@/lib/types";

// The API takes request bodies up to 1 MB; leave room for JSON escaping.
export const MAX_SLIM_BYTES = 800_000;
// Files bigger than this are not read at all (a whole library with PDFs listed).
const MAX_FILE_BYTES = 50_000_000;

type State =
  | { step: "idle" }
  | { step: "working"; message: string }
  | { step: "preview"; fileName: string; preview: BibImportPreview; selected: Set<number> }
  | { step: "done"; message: string };

/**
 * Ticked at first: papers not tracked yet that have something left to track,
 * unless only a short or generic title ("Introduction") with no authors in the
 * file connects the entry to the paper.
 */
function preselect(matches: BibImportMatch[]): Set<number> {
  return new Set(
    matches
      .filter((m) => !m.tracked && !m.review && m.paper.status !== "published")
      .map((m) => m.paper.id),
  );
}

/** The file as text (FileReader where File.text is missing: older browsers, jsdom). */
function readText(file: File): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(file);
  });
}

function utf8Length(text: string): number {
  let bytes = 0;
  for (const ch of text) {
    const code = ch.codePointAt(0) ?? 0;
    bytes += code < 0x80 ? 1 : code < 0x800 ? 2 : code < 0x10000 ? 3 : 4;
  }
  return bytes;
}

function errorText(e: unknown): string {
  const message = e instanceof Error ? e.message : "";
  if (message.includes("429")) return "Too many imports in a short time. Please wait a minute and try again.";
  if (message.includes("413") || message.includes("400")) {
    return "This file is too large to import at once. Export a smaller collection and try again.";
  }
  if (message === "UNAUTHORIZED") return "Your session has ended. Please sign in again.";
  return "Could not read the file. Please try again.";
}

/**
 * "Track papers from a .bib file": drop or choose a BibTeX export (Zotero,
 * Mendeley, JabRef, Google Scholar), see which entries are on the site, then
 * track the chosen ones. Abstracts and other fields are removed in the browser
 * before matching (lib/bibtex-slim.ts); the file is never stored.
 */
export default function BibImport({
  accessToken,
  onTracked,
}: {
  accessToken: string;
  onTracked: () => void;
}) {
  const [state, setState] = useState<State>({ step: "idle" });
  const [error, setError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const hintId = useId();

  const readFile = useCallback(
    async (file: File) => {
      setError(null);
      if (!/\.(bib|bibtex|txt)$/i.test(file.name)) {
        setError("Please choose a BibTeX file (.bib).");
        return;
      }
      if (file.size > MAX_FILE_BYTES) {
        setError("This file is too large to import. Export a smaller collection and try again.");
        return;
      }
      setState({ step: "working", message: `Reading ${file.name}…` });
      try {
        const bibtex = slimBibtex(await readText(file));
        if (utf8Length(bibtex) > MAX_SLIM_BYTES) {
          setState({ step: "idle" });
          setError("This file has too many entries to import at once. Export a smaller collection and try again.");
          return;
        }
        setState({ step: "working", message: "Looking for these papers on Econ Newsfeed…" });
        const preview = await previewBibImport(bibtex, accessToken);
        if (preview.entries === 0) {
          setState({ step: "idle" });
          setError("No BibTeX entries with a title were found in this file.");
          return;
        }
        setState({ step: "preview", fileName: file.name, preview, selected: preselect(preview.matched) });
      } catch (e) {
        setState({ step: "idle" });
        setError(errorText(e));
      }
    },
    [accessToken],
  );

  const onDrop = useCallback(
    (e: DragEvent<HTMLDivElement>) => {
      e.preventDefault();
      setDragging(false);
      const file = e.dataTransfer.files?.[0];
      if (file) void readFile(file);
    },
    [readFile],
  );

  const toggle = useCallback((paperId: number) => {
    setState((s) => {
      if (s.step !== "preview") return s;
      const selected = new Set(s.selected);
      if (selected.has(paperId)) selected.delete(paperId);
      else selected.add(paperId);
      return { ...s, selected };
    });
  }, []);

  const confirm = useCallback(async () => {
    if (state.step !== "preview" || state.selected.size === 0) return;
    const ids = state.preview.matched.map((m) => m.paper.id).filter((id) => state.selected.has(id));
    setError(null);
    setState({ step: "working", message: "Tracking papers…" });
    try {
      const result = await trackPapers(ids, accessToken);
      const n = result.tracked.length;
      let message = n === 1 ? "Now tracking 1 more paper." : `Now tracking ${n} more papers.`;
      if (result.over_limit > 0) {
        message += ` ${result.over_limit} did not fit: you can track up to ${result.max} papers.`;
      }
      setState({ step: "done", message });
      onTracked();
    } catch (e) {
      setState(state);
      setError(errorText(e));
    }
  }, [accessToken, onTracked, state]);

  const reset = useCallback(() => {
    setError(null);
    setState({ step: "idle" });
    if (inputRef.current) inputRef.current.value = "";
  }, []);

  return (
    <section
      aria-labelledby={`${hintId}-heading`}
      className="mt-6 mb-2 rounded-lg border border-[var(--border)] bg-[var(--bg-card)] p-5"
    >
      <h2 id={`${hintId}-heading`} className="m-0 font-sans text-sm font-semibold text-[var(--ink)]">
        Track papers from a .bib file
      </h2>

      {(state.step === "idle" || state.step === "done") && (
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          data-testid="bib-dropzone"
          className={`mt-3 rounded-md border-2 border-dashed px-4 py-6 text-center transition-colors ${
            dragging ? "border-[var(--accent)] bg-[var(--accent)]/5" : "border-[var(--line2)]"
          }`}
        >
          {state.step === "done" && (
            <p role="status" className="m-0 mb-2 text-sm font-medium text-[var(--ink)]">{state.message}</p>
          )}
          <p id={hintId} className="m-0 text-sm text-[var(--muted)]">
            Drop a BibTeX export from Zotero, Mendeley or JabRef here, or{" "}
            <button
              type="button"
              onClick={() => inputRef.current?.click()}
              className="font-medium text-[var(--accent)] underline bg-transparent border-none p-0 cursor-pointer"
            >
              choose a file
            </button>
            . We find the papers that are on Econ Newsfeed and you pick which to track. Abstracts,
            notes and file paths are removed in your browser before the titles, authors, years and
            links are matched; the file is not kept.
          </p>
          <input
            ref={inputRef}
            type="file"
            accept=".bib,.bibtex,.txt,application/x-bibtex,text/x-bibtex"
            aria-label="BibTeX file"
            aria-describedby={hintId}
            className="sr-only"
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) void readFile(file);
            }}
          />
        </div>
      )}

      {state.step === "working" && (
        <p role="status" className="mt-3 mb-0 text-sm text-[var(--muted)]">{state.message}</p>
      )}

      {state.step === "preview" && (
        <PreviewList state={state} onToggle={toggle} onConfirm={confirm} onCancel={reset} setState={setState} />
      )}

      {error && <p role="alert" className="mt-3 mb-0 text-sm text-red-600">{error}</p>}
    </section>
  );
}

function PreviewList({
  state,
  onToggle,
  onConfirm,
  onCancel,
  setState,
}: {
  state: Extract<State, { step: "preview" }>;
  onToggle: (paperId: number) => void;
  onConfirm: () => void;
  onCancel: () => void;
  setState: (s: State) => void;
}) {
  const { preview, selected, fileName } = state;
  const selectable = preview.matched.filter((m) => !m.tracked);
  const room = Math.max(0, preview.max - preview.tracked_count);
  const notFound = preview.unmatched.filter((u) => u.checked);
  const notChecked = preview.unmatched.filter((u) => !u.checked);
  return (
    <div className="mt-3">
      <p role="status" className="m-0 text-sm text-[var(--ink)]">
        {preview.matched.length === 0
          ? `None of the ${preview.entries} entries in ${fileName} are on Econ Newsfeed yet.`
          : `Found ${preview.matched.length} of ${preview.entries} entries in ${fileName} on Econ Newsfeed.`}
      </p>
      {selectable.length > 0 && (
        <p className="mt-1 mb-0 text-xs text-[var(--muted)]">
          Working papers and papers under revision are ticked; published papers have nothing left to track.{" "}
          <button
            type="button"
            className="text-[var(--accent)] bg-transparent border-none p-0 cursor-pointer"
            onClick={() => setState({ ...state, selected: new Set(selectable.map((m) => m.paper.id)) })}
          >
            Select all
          </button>
          {" · "}
          <button
            type="button"
            className="text-[var(--accent)] bg-transparent border-none p-0 cursor-pointer"
            onClick={() => setState({ ...state, selected: new Set() })}
          >
            Select none
          </button>
        </p>
      )}

      {preview.matched.length > 0 && (
        <ul className="mt-3 mb-0 list-none p-0 max-h-[420px] overflow-y-auto border-t border-[var(--line)]">
          {preview.matched.map((m) => {
            const pill = m.paper.status ? statusPillConfig[m.paper.status] : null;
            const inputId = `bib-match-${m.paper.id}`;
            return (
              <li key={m.paper.id} className="py-2.5 border-b border-[var(--line)] flex items-start gap-3">
                <input
                  id={inputId}
                  type="checkbox"
                  className="mt-1 h-4 w-4 accent-[var(--accent)]"
                  checked={m.tracked || selected.has(m.paper.id)}
                  disabled={m.tracked}
                  onChange={() => onToggle(m.paper.id)}
                />
                <label htmlFor={inputId} className="flex-1 min-w-0 cursor-pointer">
                  <span className="block text-sm font-medium text-[var(--ink)] leading-snug">{m.paper.title}</span>
                  <span className="mt-1 flex items-center gap-2 flex-wrap text-xs text-[var(--muted)]">
                    {pill && (
                      <span
                        className="text-[10px] font-bold tracking-[0.1em] uppercase rounded-sm px-2 py-[2px]"
                        style={{ color: pill.text, background: pill.bg, border: `1px solid ${pill.border}` }}
                      >
                        {pill.label}
                      </span>
                    )}
                    {m.paper.authors.length > 0 && (
                      <span>{m.paper.authors.map((a) => a.last_name).join(", ")}</span>
                    )}
                    {m.match === "similar_title" && <span className="italic">similar title</span>}
                    {m.review && <span className="italic">same title, no authors in the file to confirm</span>}
                    {m.tracked && <span className="font-semibold">already tracking</span>}
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      )}

      {notChecked.length > 0 && (
        <p className="mt-3 mb-0 text-xs text-[var(--muted)]">
          {notChecked.length === 1 ? "1 entry was" : `${notChecked.length} entries were`} not checked:
          one import looks up a limited number of titles. Import them again in a smaller file.
        </p>
      )}

      {notFound.length > 0 && (
        <details className="mt-3">
          <summary className="text-xs text-[var(--muted)] cursor-pointer">
            Not on Econ Newsfeed ({notFound.length})
          </summary>
          <ul className="mt-2 mb-0 pl-5 text-xs text-[var(--muted)] space-y-1 max-h-[240px] overflow-y-auto">
            {notFound.map((u, i) => (
              <li key={`${u.key}-${i}`}>{u.title}{u.year ? ` (${u.year})` : ""}</li>
            ))}
          </ul>
        </details>
      )}

      {selected.size > room && (
        <p className="mt-3 mb-0 text-xs text-[var(--muted)]">
          You can track {room} more {room === 1 ? "paper" : "papers"} (up to {preview.max}); the rest will be left out.
        </p>
      )}

      <div className="mt-4 flex items-center gap-3">
        <button
          type="button"
          onClick={onConfirm}
          disabled={selected.size === 0}
          className="text-xs font-semibold px-[13px] py-[7px] rounded-sm cursor-pointer border bg-[var(--accent)] text-white border-[var(--accent)] disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {selected.size === 1 ? "Track 1 paper" : `Track ${selected.size} papers`}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="text-xs font-medium text-[var(--muted)] bg-transparent border-none cursor-pointer hover:text-[var(--ink)]"
        >
          Cancel
        </button>
      </div>
    </div>
  );
}
