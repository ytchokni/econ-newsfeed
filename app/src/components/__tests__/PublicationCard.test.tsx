import { render, screen } from "@testing-library/react";
import PublicationCard from "../PublicationCard";
import type { Publication } from "@/lib/types";

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
}));

const publication: Publication = {
  id: 1,
  title: "Immigration and Wages: Evidence from Germany",
  authors: [
    { id: 1, first_name: "Max", last_name: "Steinhardt", affiliation: null },
    { id: 2, first_name: "Jane", last_name: "Doe", affiliation: null },
  ],
  year: "2024",
  venue: "Journal of Labor Economics",
  source_url: "https://example.com/paper",
  discovered_at: "2026-03-15T14:30:00Z",
  status: null,
  abstract: null,
  draft_url: null,
  draft_url_status: "unchecked",
  draft_available: false,
  doi: null,
  coauthors: [],
  links: [],
};

describe("PublicationCard", () => {
  it("renders the publication title", () => {
    render(<PublicationCard publication={publication} />);
    expect(
      screen.getByText("Immigration and Wages: Evidence from Germany")
    ).toBeInTheDocument();
  });

  it("renders author names", () => {
    render(<PublicationCard publication={publication} />);
    expect(screen.getByText(/Max Steinhardt/)).toBeInTheDocument();
    expect(screen.getByText(/Jane Doe/)).toBeInTheDocument();
  });

  it("renders venue and year", () => {
    render(<PublicationCard publication={publication} />);
    expect(screen.getByText(/Journal of Labor Economics/)).toBeInTheDocument();
    expect(screen.getByText(/2024/)).toBeInTheDocument();
  });

  it("links author names to researcher pages", () => {
    render(<PublicationCard publication={publication} />);
    const links = screen.getAllByRole("link");
    const authorLinks = links.filter((l) =>
      l.getAttribute("href")?.startsWith("/researchers/")
    );
    expect(authorLinks).toHaveLength(2);
    expect(authorLinks[0]).toHaveAttribute("href", "/researchers/1");
    expect(authorLinks[1]).toHaveAttribute("href", "/researchers/2");
  });
});

describe("PublicationCard navigation", () => {
  it("has a link to the paper detail page", () => {
    render(<PublicationCard publication={publication} />);
    const links = screen.getAllByRole("link");
    const paperLinks = links.filter((l) =>
      l.getAttribute("href") === "/papers/1"
    );
    expect(paperLinks).toHaveLength(1);
  });

  it("has separate author links that don't point to the paper", () => {
    render(<PublicationCard publication={publication} />);
    const authorLink = screen.getByText(/Max Steinhardt/).closest("a");
    expect(authorLink).toHaveAttribute("href", "/researchers/1");
  });
});

describe("PublicationCard OpenAlex fields", () => {
  const pubWithDoi: Publication = {
    ...publication,
    doi: "10.1257/aer.20181234",
    coauthors: [
      { display_name: "Max Steinhardt", openalex_author_id: "A111" },
      { display_name: "Jane Doe", openalex_author_id: "A222" },
    ],
  };

  it("renders DOI link when doi is present", () => {
    render(<PublicationCard publication={pubWithDoi} />);
    const doiLink = screen.getByRole("link", { name: "DOI" });
    expect(doiLink).toHaveAttribute("href", "https://doi.org/10.1257/aer.20181234");
    expect(doiLink).toHaveAttribute("target", "_blank");
  });

  it("does not render DOI link when doi is null", () => {
    render(<PublicationCard publication={publication} />);
    expect(screen.queryByRole("link", { name: "DOI" })).not.toBeInTheDocument();
  });

  it("hides OpenAlex co-authors already in the author list", () => {
    render(<PublicationCard publication={pubWithDoi} />);
    expect(screen.queryByText(/Also by:/)).not.toBeInTheDocument();
  });

  it("lists only OpenAlex co-authors missing from the author list", () => {
    render(
      <PublicationCard
        publication={{
          ...pubWithDoi,
          coauthors: [
            ...pubWithDoi.coauthors,
            { display_name: "Ana Müller", openalex_author_id: "A333" },
          ],
        }}
      />
    );
    expect(screen.getByText(/Also by:/)).toBeInTheDocument();
    expect(screen.getByText(/Ana Müller/)).toBeInTheDocument();
    expect(screen.queryByText(/Jane Doe, /)).not.toBeInTheDocument();
  });

  it("does not render co-authors section when empty", () => {
    render(<PublicationCard publication={publication} />);
    expect(screen.queryByText(/Also by:/)).not.toBeInTheDocument();
  });
});

describe("PublicationCard links and names", () => {
  it("puts draft, DOI and extracted links in one deduplicated row", () => {
    render(
      <PublicationCard
        publication={{
          ...publication,
          draft_available: true,
          draft_url: "https://example.com/draft.pdf",
          doi: "10.1/abc",
          links: [
            { url: "https://doi.org/10.1/abc", link_type: "doi" },
            { url: "https://drive.google.com/file/d/1", link_type: "drive" },
            { url: "https://drive.google.com/file/d/2", link_type: "drive" },
            { url: "https://www.nber.org/papers/w1", link_type: "nber" },
          ],
        }}
      />
    );
    const labels = screen
      .getAllByRole("link")
      .filter((a) => a.getAttribute("target") === "_blank")
      .map((a) => a.textContent);
    expect(labels).toEqual(["Draft", "DOI", "PDF", "PDF 2", "NBER"]);
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      /^Immigration and Wages: Evidence from Germany$/
    );
  });

  it("drops a surname repeated inside the first name", () => {
    render(
      <PublicationCard
        publication={{
          ...publication,
          authors: [{ id: 3, first_name: "Markus Goldstein", last_name: "Goldstein", affiliation: null }],
        }}
      />
    );
    expect(screen.getByRole("link", { name: "Markus Goldstein" })).toBeInTheDocument();
  });
});
