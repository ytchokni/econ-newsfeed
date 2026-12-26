import { render, screen } from "@testing-library/react";
import PaperDetailContent from "../[id]/PaperDetailContent";
import type { PublicationDetail } from "@/lib/types";

// Mock next/navigation
const mockBack = jest.fn();
jest.mock("next/navigation", () => ({
  useRouter: () => ({ back: mockBack }),
}));

// Mock the usePublication hook
const basePublication: PublicationDetail = {
  id: 1,
  title: "Trade and Wages: Evidence from Germany",
  authors: [
    { id: 10, first_name: "Max", last_name: "Steinhardt", affiliation: "FU Berlin" },
    { id: 11, first_name: "Jane", last_name: "Doe", affiliation: null },
  ],
  year: "2024",
  venue: "Journal of Labor Economics",
  source_url: "https://example.com/pub",
  status: "published",
  abstract: "This paper studies the effects of immigration on wages.",
  draft_url: "https://ssrn.com/abstract=1",
  draft_url_status: "valid",
  draft_available: true,
  doi: "10.1257/aer.20181234",
  coauthors: [
    { display_name: "Max Steinhardt", openalex_author_id: "A111" },
    { display_name: "Jane Doe", openalex_author_id: "A222" },
  ],
  links: [
    { url: "https://ssrn.com/abstract=1", link_type: "ssrn" },
  ],
  openalex_id: "W12345",
};

let mockPublication = basePublication;

beforeEach(() => {
  mockPublication = { ...basePublication };
});

// The Track button has its own tests (components/__tests__/TrackButton.test.tsx).
jest.mock("@/components/TrackButton", () => ({
  __esModule: true,
  default: ({ paperId }: { paperId: number }) => <button>Track {paperId}</button>,
}));

jest.mock("@/lib/api", () => ({
  usePublication: () => ({
    data: mockPublication,
    error: undefined,
    isLoading: false,
  }),
  useFollowing: () => ({ data: undefined }),
  useAllAuthors: () => ({ data: undefined }),
}));

describe("PaperDetailContent", () => {
  it("renders the paper title", () => {
    render(<PaperDetailContent id={1} />);
    expect(screen.getByText("Trade and Wages: Evidence from Germany")).toBeInTheDocument();
  });

  it("renders the abstract", () => {
    render(<PaperDetailContent id={1} />);
    expect(screen.getByText(/effects of immigration on wages/)).toBeInTheDocument();
  });

  it("renders author links", () => {
    render(<PaperDetailContent id={1} />);
    const links = screen.getAllByRole("link");
    const authorLinks = links.filter(l => l.getAttribute("href")?.startsWith("/researchers/"));
    expect(authorLinks.length).toBeGreaterThanOrEqual(2);
  });

  it("renders status pill", () => {
    render(<PaperDetailContent id={1} />);
    expect(screen.getByText("Published")).toBeInTheDocument();
  });

  it("renders DOI link", () => {
    render(<PaperDetailContent id={1} />);
    const doiLink = screen.getByText("DOI").closest("a");
    expect(doiLink).toHaveAttribute("href", "https://doi.org/10.1257/aer.20181234");
  });

  it("provides a public source link alongside existing paper links", () => {
    render(<PaperDetailContent id={1} />);
    const sourceLink = screen.getByRole("link", { name: "Source page" });
    expect(sourceLink).toHaveAttribute("href", "https://example.com/pub");
    expect(sourceLink).toHaveAttribute("target", "_blank");
    expect(sourceLink).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getByRole("link", { name: "DOI" })).toBeInTheDocument();
    // The draft is the SSRN link: one address, shown once.
    expect(screen.queryByRole("link", { name: "DRAFT" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "SSRN" })).toBeInTheDocument();
  });

  it("provides the source page when no direct paper links are available", () => {
    mockPublication = { ...basePublication, doi: null, draft_url: null, draft_available: false, links: [] };
    render(<PaperDetailContent id={1} />);
    expect(screen.getByRole("link", { name: "Source page" })).toHaveAttribute("href", "https://example.com/pub");
  });

  it.each([null, "javascript:alert(1)", "data:text/html,test", "ftp://example.com/pub", "/relative", "https://"])(
    "does not link to a missing, unsafe or malformed source (%p)",
    (source_url) => {
      mockPublication = { ...basePublication, source_url };
      render(<PaperDetailContent id={1} />);
      expect(screen.queryByRole("link", { name: "Source page" })).not.toBeInTheDocument();
    }
  );

  it("shows the current status and no history of the paper", () => {
    // Even if an older API answer still carried history, the page shows none.
    mockPublication = {
      ...basePublication,
      feed_events: [{ id: 5, event_type: "status_change", old_status: "working_paper", new_status: "published", created_at: "2026-03-20T12:00:00Z" }],
      discovered_at: "2026-03-15T14:30:00Z",
      event_date: "2026-03-20",
    } as PublicationDetail;
    const { container } = render(<PaperDetailContent id={1} />);
    expect(container.querySelector("time")).toBeNull();
    expect(container.innerHTML).not.toMatch(/2026|20 Mar/);
    expect(screen.getByText("Published")).toBeInTheDocument();
    expect(screen.queryByText(/History/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Discovered/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Status changed/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Working Paper/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/2026/)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Source for this update" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Source page" })).toHaveAttribute("href", "https://example.com/pub");
  });

  it("renders back link", () => {
    render(<PaperDetailContent id={1} />);
    expect(screen.getByText(/Back/)).toBeInTheDocument();
  });
});
