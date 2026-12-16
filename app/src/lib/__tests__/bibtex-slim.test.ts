import { slimBibtex } from "@/lib/bibtex-slim";

const ZOTERO = `@article{muller_wages_2024,
	title = {Wages and {Firms}: a = b},
	volume = {12},
	author = {M{\\"u}ller, J{\\"o}rg},
	year = {2024},
	doi = {10.1086/abc},
	abstract = {Line one
with a field-like line:
	title = {not a title} and "quotes" and {nested {braces}}},
	file = {Full Text:/Users/x/Zotero/storage/ABC/paper.pdf:application/pdf},
	url = "https://example.org/" # "paper",
	note = 12,
}
`;

it("keeps title, author, year, date, doi and url and drops the rest", () => {
  const slim = slimBibtex(ZOTERO);
  expect(slim).toContain("title = {Wages and {Firms}: a = b},");
  expect(slim).toContain('author = {M{\\"u}ller, J{\\"o}rg},');
  expect(slim).toContain("year = {2024},");
  expect(slim).toContain("doi = {10.1086/abc},");
  expect(slim).toContain('url = "https://example.org/" # "paper",');
  for (const gone of ["volume", "abstract", "not a title", "Zotero/storage", "note = 12"]) {
    expect(slim).not.toContain(gone);
  }
  expect(slim.startsWith("@article{muller_wages_2024,")).toBe(true);
  expect(slim.trimEnd().endsWith("}")).toBe(true);
});

it("leaves one-line entries and plain text alone", () => {
  const oneLine = "@article{x, title={T}, journal={J}, year=2020}";
  expect(slimBibtex(oneLine)).toBe(oneLine);
  expect(slimBibtex("")).toBe("");
});

it("survives an unterminated value", () => {
  expect(() => slimBibtex("@article{x,\n abstract = {never closed\n title = {T}")).not.toThrow();
});
