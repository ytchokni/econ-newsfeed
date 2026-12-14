/**
 * The `institution` filter holds several names in one URL parameter, joined
 * by commas. Names can contain commas themselves ("University of California,
 * Berkeley"), so those are written as "\," (and a backslash as "\\"). Lists
 * without escapes, as in older links, read as before. The API splits the same
 * way (backend `split_institution_list`).
 */
export function joinInstitutions(names: string[]): string {
  return names.map((n) => n.replace(/\\/g, "\\\\").replace(/,/g, "\\,")).join(",");
}

export function splitInstitutions(value: string | undefined | null): string[] {
  if (!value) return [];
  const out: string[] = [];
  let current = "";
  for (let i = 0; i < value.length; i++) {
    const ch = value[i];
    if (ch === "\\" && i + 1 < value.length) {
      current += value[i + 1];
      i++;
    } else if (ch === ",") {
      out.push(current);
      current = "";
    } else {
      current += ch;
    }
  }
  out.push(current);
  return out.map((s) => s.trim()).filter((s) => s.length > 0);
}
