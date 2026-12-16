// Marks the words of a feed search in titles and names, the way the backend
// matched them (backend/database/feed_search.py): a word of the text starts
// with a query word, ignoring case and accents; words shorter than three
// letters and numbers must match a whole word; stopwords are not marked when
// the query has other words. Approximate by design: it only decides what to
// underline, never what is listed.

// InnoDB's default FULLTEXT stopwords, which the backend drops.
const STOPWORDS = new Set(
  ("a about an are as at be by com de en for from how i in is it la of on or " +
    "that the this to was what when where who will with und www").split(" "),
);

const WORD = /[\p{L}\p{N}_]+/gu;
const WORD_CHAR = /[\p{L}\p{N}_]/u;
const MAX_TERMS = 8;

function fold(text: string): string {
  return text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
}

/** The query's words as the highlighter looks for them (folded, deduplicated). */
export function searchTerms(query: string | undefined | null): string[] {
  if (!query) return [];
  const words = [...new Set(fold(query.normalize("NFC")).match(WORD) ?? [])].slice(0, MAX_TERMS * 3);
  const meaningful = words.filter((w) => !STOPWORDS.has(w));
  return meaningful.length > 0 ? meaningful : words;
}

export interface TextPart {
  text: string;
  match: boolean;
}

/**
 * Split ``text`` into matched and unmatched parts. Folding is done one
 * character at a time so offsets stay those of the original text.
 */
export function highlightParts(text: string, terms: string[]): TextPart[] {
  if (!text || terms.length === 0) return [{ text, match: false }];
  const chars = Array.from(text.normalize("NFC"));
  const folded: string[] = chars.map(fold);
  // Start offset (in chars) of each folded code unit.
  const owner: number[] = [];
  folded.forEach((f, i) => {
    for (let k = 0; k < f.length; k++) owner.push(i);
  });
  const haystack = folded.join("");

  const marked = new Array<boolean>(chars.length).fill(false);
  for (const term of terms) {
    const whole = term.length < 3 || /^\d+$/.test(term);
    let from = 0;
    for (;;) {
      const at = haystack.indexOf(term, from);
      if (at < 0) break;
      from = at + 1;
      const end = at + term.length;
      if (at > 0 && WORD_CHAR.test(haystack[at - 1])) continue;
      if (whole && end < haystack.length && WORD_CHAR.test(haystack[end])) continue;
      // Extend to the end of the word, so "wage" marks all of "wages".
      let stop = end;
      while (stop < haystack.length && WORD_CHAR.test(haystack[stop])) stop++;
      for (let k = at; k < stop; k++) marked[owner[k]] = true;
    }
  }

  const parts: TextPart[] = [];
  chars.forEach((ch, i) => {
    const last = parts[parts.length - 1];
    if (last && last.match === marked[i]) last.text += ch;
    else parts.push({ text: ch, match: marked[i] });
  });
  return parts;
}
