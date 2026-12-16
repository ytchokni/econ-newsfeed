import { highlightParts, searchTerms } from "@/lib/highlight";

const marked = (text: string, query: string) =>
  highlightParts(text, searchTerms(query)).filter((p) => p.match).map((p) => p.text);

describe("searchTerms", () => {
  it("folds case and accents and drops stopwords beside other words", () => {
    expect(searchTerms("The Effect of MÜLLER")).toEqual(["effect", "muller"]);
    expect(searchTerms("the")).toEqual(["the"]);
    expect(searchTerms("difference-in-differences")).toEqual(["difference", "differences"]);
    expect(searchTerms("")).toEqual([]);
    expect(searchTerms("***")).toEqual([]);
  });
});

describe("highlightParts", () => {
  it("marks whole words that start with a query word", () => {
    expect(marked("Minimum wages and employment", "wage")).toEqual(["wages"]);
    expect(marked("Sewage treatment", "wage")).toEqual([]);
  });

  it("ignores accents in either direction and keeps the text as written", () => {
    expect(marked("Jörg Müller and Muller", "muller")).toEqual(["Müller", "Muller"]);
    expect(marked("Jose and José", "josé")).toEqual(["Jose", "José"]);
  });

  it("needs whole words for short words and numbers", () => {
    expect(marked("AI adoption, not AIDS", "AI")).toEqual(["AI"]);
    expect(marked("A 100% gain, not 1000", "100")).toEqual(["100"]);
  });

  it("keeps all text, in order", () => {
    const parts = highlightParts("Trade and wages", searchTerms("trade wages"));
    expect(parts.map((p) => p.text).join("")).toBe("Trade and wages");
    expect(parts).toEqual([
      { text: "Trade", match: true },
      { text: " and ", match: false },
      { text: "wages", match: true },
    ]);
  });

  it("treats regex syntax in queries as text", () => {
    expect(marked("a (b) c", "(b")).toEqual(["b"]);
    expect(() => highlightParts("x", searchTerms(".*["))).not.toThrow();
  });
});
