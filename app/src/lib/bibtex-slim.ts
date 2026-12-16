/**
 * Shrinks a BibTeX file before it is sent for matching: only the fields the
 * import reads (title, author, year, date, doi, url) are kept, so abstracts,
 * file paths, notes and keywords never leave the browser, and a large library
 * fits the API's 1 MB request limit. The server parses what is left
 * (backend/bibtex.py); this only drops fields, it does not interpret them.
 *
 * Exporters (Zotero, Better BibTeX, JabRef, Google Scholar) start each field
 * on its own line; a file that does not is sent as it is.
 */
const KEEP_FIELDS = new Set(["title", "author", "year", "date", "doi", "url"]);

/** End of a field value starting at `pos` (a {...}, "..." or bare value, with # joins). */
function valueEnd(text: string, pos: number): number {
  let i = pos;
  for (;;) {
    while (i < text.length && /\s/.test(text[i])) i++;
    if (text[i] === "{") {
      let depth = 0;
      for (; i < text.length; i++) {
        const ch = text[i];
        if (ch === "\\") {
          i++;
          continue;
        }
        if (ch === "{") depth++;
        else if (ch === "}" && --depth === 0) {
          i++;
          break;
        }
      }
    } else if (text[i] === '"') {
      let depth = 0;
      for (i++; i < text.length; i++) {
        const ch = text[i];
        if (ch === "\\") {
          i++;
          continue;
        }
        if (ch === "{") depth++;
        else if (ch === "}") depth--;
        else if (ch === '"' && depth === 0) {
          i++;
          break;
        }
      }
    } else {
      while (i < text.length && !/[\s,#})]/.test(text[i])) i++;
    }
    let j = i;
    while (j < text.length && /\s/.test(text[j])) j++;
    if (text[j] !== "#") return i;
    i = j + 1;
  }
}

export function slimBibtex(text: string): string {
  const field = /(^|\n)([ \t]*)([A-Za-z][\w\-:.+]*)[ \t]*=[ \t]*/g;
  let out = "";
  let copied = 0;
  let match: RegExpExecArray | null;
  while ((match = field.exec(text)) !== null) {
    const name = match[3].toLowerCase();
    const start = match.index + match[1].length;
    const end = valueEnd(text, field.lastIndex);
    field.lastIndex = Math.max(end, field.lastIndex);
    if (KEEP_FIELDS.has(name)) continue;
    // Drop the field and the comma after it.
    let stop = end;
    while (stop < text.length && /[ \t]/.test(text[stop])) stop++;
    if (text[stop] === ",") stop++;
    out += text.slice(copied, start);
    copied = stop;
  }
  return out + text.slice(copied);
}
