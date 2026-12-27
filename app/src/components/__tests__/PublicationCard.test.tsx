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
      // The API leaves out the names already in the byline.
      { display_name: "Ana Third", openalex_author_id: "A333" },
    ],
  };

  it("keeps the links and buttons under a card at least 24px tall and wide", () => {
    render(<PublicationCard publication={{ ...publication, abstract: "Text.", doi: "10.1/x" }} />);
    expect(screen.getByText("DOI").closest("a")).toHaveClass("min-h-6", "min-w-6");
    expect(screen.getByRole("button", { name: "Abstract" })).toHaveClass("min-h-6");
    expect(screen.getByRole("button", { name: "Track" })).toHaveClass("min-h-6");
  });

  it("renders DOI link when doi is present", () => {
    render(<PublicationCard publication={pubWithDoi} />);
    const doiLink = screen.getByText("DOI").closest("a");
    expect(doiLink).toHaveAttribute("href", "https://doi.org/10.1257/aer.20181234");
    expect(doiLink).toHaveAttribute("target", "_blank");
  });

  it("does not render DOI link when doi is null", () => {
    render(<PublicationCard publication={publication} />);
    expect(screen.queryByText("DOI")).not.toBeInTheDocument();
  });

  it("lists authors only OpenAlex names after the byline, without a link", () => {
    render(<PublicationCard publication={pubWithDoi} />);
    expect(screen.getByText("Ana Third").closest("a")).toBeNull();
    expect(screen.getByText("Ana Third").closest("p")).toHaveTextContent(/^Max Steinhardt · Jane Doe · Ana Third$/);
  });

  it("has no second author list", () => {
    render(<PublicationCard publication={pubWithDoi} />);
    expect(screen.queryByText(/All authors:/)).not.toBeInTheDocument();
  });
});
