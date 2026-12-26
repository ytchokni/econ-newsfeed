import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SWRConfig } from "swr";
import PublicationCard from "../PublicationCard";
import AuthorList from "../AuthorList";
import { useAuth } from "@/lib/auth";
import { bestMatches, namesText, shownIndexes } from "@/lib/author-list";
import type { Author, Publication } from "@/lib/types";

jest.mock("@/lib/auth", () => ({
  useAuth: jest.fn(),
  useLoginModal: () => ({ openLoginModal: jest.fn() }),
}));

const makeAuthors = (n: number): Author[] =>
  Array.from({ length: n }, (_, i) => ({
    id: i + 1, first_name: "Ann", last_name: `Name${i + 1}`, affiliation: null,
  }));

const paper = (over: Partial<Publication> = {}): Publication => ({
  id: 53042, title: "A large collaboration", authors: makeAuthors(920), year: "2026", venue: "Nature",
  source_url: null, status: "published", abstract: null, draft_url: null, draft_url_status: "unchecked",
  draft_available: false, doi: null, coauthors: [], links: [], ...over,
});

const show = (ui: React.ReactElement) =>
  render(<SWRConfig value={{ provider: () => new Map() }}>{ui}</SWRConfig>);
const authorNames = () =>
  screen.getAllByRole("link").filter((l) => l.getAttribute("href")?.startsWith("/researchers/"))
    .map((l) => l.textContent);
const respond = (body: unknown) => ({ ok: true, status: 200, json: async () => body });

beforeEach(() => {
  (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: false, userId: null });
  global.fetch = jest.fn().mockResolvedValue(respond({}));
});

describe("which names are shown", () => {
  it("shows lists of up to ten in full", () => {
    expect(shownIndexes(10, 10, [])).toHaveLength(10);
    expect(shownIndexes(11, 11, [])).toEqual([0, 1, 2, 3, 4]);
    expect(shownIndexes(11, 11, [8, 2])).toEqual([0, 1, 2, 3, 4, 8]);
  });

  it("shows a single name left over instead of 'and 1 more'", () => {
    expect(shownIndexes(11, 11, [5, 6, 7, 8, 9])).toHaveLength(11);
    expect(shownIndexes(11, 11, [5, 6, 7, 8])).toHaveLength(9);
    // The API sent only part of the list: there is no last name to show.
    expect(shownIndexes(11, 60, [5, 6, 7, 8, 9])).toHaveLength(10);
  });

  it("ranks names by how many search words they match, three at most", () => {
    const names = ["Felix Adler", "Ann Roe", "Felix Bauer", "Félix Rusche", "Felix Cole"];
    expect(bestMatches(names, ["felix", "rusche"])).toEqual([3, 0, 2]);
    expect(bestMatches(names, undefined)).toEqual([]);
  });

  it("shortens plain text the same way", () => {
    expect(namesText(["Doe", "Roe"])).toBe("Doe, Roe");
    expect(namesText(makeAuthors(11).map((a) => a.last_name)))
      .toBe("Name1, Name2, Name3, Name4, Name5 and 6 more");
  });
});

describe("author list on a card", () => {
  it("leaves an ordinary paper as it was, without a button", () => {
    show(<PublicationCard publication={paper({ authors: makeAuthors(10) })} />);
    expect(authorNames()).toHaveLength(10);
    expect(screen.queryByRole("button", { name: /more authors/ })).toBeNull();
    expect(global.fetch).not.toHaveBeenCalled();
  });

  it("opens and closes from the keyboard, moving focus to the first new name and back", async () => {
    const user = userEvent.setup();
    show(<PublicationCard publication={paper({ authors: makeAuthors(30) })} />);
    expect(authorNames()).toEqual(["Ann Name1", "Ann Name2", "Ann Name3", "Ann Name4", "Ann Name5"]);
    const more = screen.getByRole("button", { name: "and 25 more authors" });
    expect(more).toHaveAttribute("aria-expanded", "false");

    more.focus();
    await user.keyboard("{Enter}");
    expect(authorNames()).toHaveLength(30);
    expect(screen.getByRole("link", { name: "Ann Name6" })).toHaveFocus();

    const fewer = screen.getByRole("button", { name: "show fewer authors" });
    expect(fewer).toHaveAttribute("aria-expanded", "true");
    fewer.focus();
    await user.keyboard(" ");
    expect(authorNames()).toHaveLength(5);
    expect(screen.getByRole("button", { name: "and 25 more authors" })).toHaveFocus();
  });

  it("keeps the page's researcher visible, in bold", () => {
    show(<PublicationCard publication={paper()} primaryAuthorId={685} />);
    expect(authorNames()).toHaveLength(6);
    const me = screen.getByRole("link", { name: "Ann Name685" });
    expect(me).toHaveClass("font-semibold");
    expect(me.closest("p")).toHaveTextContent("Ann Name5 · … · Ann Name685 and 914 more");
  });

  it("keeps an author who matches the search visible and marked", () => {
    show(<PublicationCard publication={paper()} highlight={["name700"]} />);
    expect(within(screen.getByRole("link", { name: "Ann Name700" })).getByText("Name700").tagName).toBe("MARK");
  });

  it("keeps an author the visitor follows visible", async () => {
    (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: true, userId: "u1" });
    (global.fetch as jest.Mock).mockImplementation(async (url: string) =>
      respond(String(url).includes("following") ? { researcher_ids: [500] } : { paper_ids: [], max: 500 }));
    show(<PublicationCard publication={paper()} />);
    expect(await screen.findByRole("link", { name: "Ann Name500" })).toBeInTheDocument();
  });

  it("cuts the OpenAlex names too", async () => {
    const user = userEvent.setup();
    const coauthors = makeAuthors(12).map((a) => ({ display_name: `Co ${a.last_name}`, openalex_author_id: null }));
    show(<PublicationCard publication={paper({ authors: makeAuthors(2), coauthors })} />);
    expect(screen.queryByText("Co Name6")).toBeNull();
    await user.click(screen.getByRole("button", { name: "and 9 more authors" }));
    expect(screen.getByText("Co Name4")).toHaveFocus();
    expect(screen.getByText("Co Name12")).toBeInTheDocument();
  });
});

describe("a list the API sent in part", () => {
  const part = [...makeAuthors(10), { id: 45, first_name: "Felix", last_name: "Rusche", affiliation: null }];
  const list = <AuthorList paperId={53042} authors={part} total={60} primaryAuthorId={45} />;

  it("loads everyone from the paper when opened", async () => {
    const user = userEvent.setup();
    (global.fetch as jest.Mock).mockResolvedValue(respond(paper({ authors: makeAuthors(60) })));
    show(list);
    expect(authorNames()).toHaveLength(6);
    expect(global.fetch).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "and 54 more authors" }));
    await waitFor(() => expect(authorNames()).toHaveLength(60));
    expect((global.fetch as jest.Mock).mock.calls[0][0]).toContain("/api/publications/53042");
    expect(screen.getByRole("link", { name: "Ann Name6" })).toHaveFocus();
  });

  it("says so when loading fails, and tries again", async () => {
    const user = userEvent.setup();
    (global.fetch as jest.Mock).mockResolvedValue({ ok: false, status: 500, statusText: "x", json: async () => ({}) });
    show(list);
    await user.click(screen.getByRole("button", { name: "and 54 more authors" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("could not load them");
    expect(authorNames()).toHaveLength(6);
    (global.fetch as jest.Mock).mockResolvedValue(respond(paper({ authors: makeAuthors(60) })));
    await user.click(screen.getByRole("button", { name: "and 54 more authors" }));
    await waitFor(() => expect(authorNames()).toHaveLength(60));
  });
});
