import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import SuggestedResearchers from "../SuggestedResearchers";
import { useAuth } from "@/lib/auth";
import { followResearcher, useFollowing, useSuggestedResearchers, useTrackedPapers } from "@/lib/api";
import type { SuggestedResearcher } from "@/lib/types";

jest.mock("@/lib/auth", () => ({
  useAuth: jest.fn(),
  useLoginModal: () => ({ openLoginModal: jest.fn() }),
}));
jest.mock("@/lib/api", () => ({
  followingSwrKey: (userId: string | null) => (userId ? ["/api/me/following", userId] : null),
  followResearcher: jest.fn(),
  unfollowResearcher: jest.fn(),
  useFollowing: jest.fn(),
  useSuggestedResearchers: jest.fn(),
  useTrackedPapers: jest.fn(),
}));

function suggestion(id: number, overrides: Partial<SuggestedResearcher> = {}): SuggestedResearcher {
  return {
    id,
    first_name: "Cara",
    last_name: `Diaz${id}`,
    affiliation: "University of Zurich",
    reason: "Co-author of Ana Lee and Bo Kim · 5 joint papers",
    coauthors: [{ id: 1, name: "Ana Lee" }, { id: 2, name: "Bo Kim" }],
    coauthor_count: 2,
    joint_papers: 5,
    tracked_papers: 0,
    ...overrides,
  };
}

const signedIn = { isAuthenticated: true, isLoading: false, userId: "user:1" };

beforeEach(() => {
  jest.resetAllMocks();
  (useAuth as jest.Mock).mockReturnValue(signedIn);
  (useFollowing as jest.Mock).mockReturnValue({ data: { researcher_ids: [1, 2] } });
  (useTrackedPapers as jest.Mock).mockReturnValue({ data: { paper_ids: [], max: 500 } });
  (useSuggestedResearchers as jest.Mock).mockReturnValue({
    data: { items: [suggestion(10)] }, error: undefined, isLoading: false,
  });
});

it("is hidden when signed out and fetches nothing", () => {
  (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: false, isLoading: false, userId: null });
  (useFollowing as jest.Mock).mockReturnValue({ data: undefined });
  (useTrackedPapers as jest.Mock).mockReturnValue({ data: undefined });
  const { container } = render(<SuggestedResearchers />);
  expect(container).toBeEmptyDOMElement();
  expect(useSuggestedResearchers).toHaveBeenCalledWith(null);
});

it("asks a user who follows no one and tracks nothing to follow someone, without fetching", () => {
  (useFollowing as jest.Mock).mockReturnValue({ data: { researcher_ids: [] } });
  render(<SuggestedResearchers />);
  expect(screen.getByText(/follow a researcher or track a paper to see suggestions/i)).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Suggested for you" })).not.toBeInTheDocument();
  expect(useSuggestedResearchers).toHaveBeenCalledWith(null);
});

it("waits for both lists before saying the user follows no one", () => {
  (useFollowing as jest.Mock).mockReturnValue({ data: { researcher_ids: [] } });
  (useTrackedPapers as jest.Mock).mockReturnValue({ data: undefined });
  const { container } = render(<SuggestedResearchers />);
  expect(container).toBeEmptyDOMElement();
});

it("suggests authors of tracked papers to a user who follows no one", () => {
  (useFollowing as jest.Mock).mockReturnValue({ data: { researcher_ids: [] } });
  (useTrackedPapers as jest.Mock).mockReturnValue({ data: { paper_ids: [7], max: 500 } });
  (useSuggestedResearchers as jest.Mock).mockReturnValue({
    data: { items: [suggestion(16, { reason: "Author of a paper you track", coauthors: [], coauthor_count: 0, joint_papers: 0, tracked_papers: 1 })] },
    error: undefined, isLoading: false,
  });
  render(<SuggestedResearchers />);
  expect(useSuggestedResearchers).toHaveBeenCalledWith("user:1");
  expect(screen.getByRole("heading", { name: "Suggested for you" })).toBeInTheDocument();
  expect(screen.getByText("Authors of the papers you track.")).toBeInTheDocument();
  expect(screen.getByText("Author of a paper you track")).toBeInTheDocument();
});

it("lists suggestions with the reason line and a Follow button", async () => {
  (followResearcher as jest.Mock).mockResolvedValue(undefined);
  render(<SuggestedResearchers />);
  expect(useSuggestedResearchers).toHaveBeenCalledWith("user:1");
  expect(screen.getByRole("heading", { name: "Suggested for you" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Diaz10, Cara" })).toHaveAttribute("href", "/researchers/10");
  expect(screen.getByText("University of Zurich")).toBeInTheDocument();
  expect(screen.getByText("Co-author of Ana Lee and Bo Kim · 5 joint papers")).toBeInTheDocument();
  // Names and counts only: no dates (#393).
  expect(document.body.textContent).not.toMatch(/\b(19|20)\d\d\b|ago|Discovered/);

  await userEvent.click(screen.getByRole("button", { name: "Follow" }));
  expect(followResearcher).toHaveBeenCalledWith(10);
});

it("says so when there are no suggestions", () => {
  (useSuggestedResearchers as jest.Mock).mockReturnValue({ data: { items: [] }, error: undefined, isLoading: false });
  render(<SuggestedResearchers />);
  expect(screen.getByText(/no suggestions yet/i)).toBeInTheDocument();
});

it("shows six suggestions, then the rest on request", async () => {
  const items = Array.from({ length: 9 }, (_, i) => suggestion(20 + i));
  (useSuggestedResearchers as jest.Mock).mockReturnValue({ data: { items }, error: undefined, isLoading: false });
  render(<SuggestedResearchers />);
  expect(screen.getAllByRole("listitem")).toHaveLength(6);
  await userEvent.click(screen.getByRole("button", { name: "Show 3 more" }));
  expect(screen.getAllByRole("listitem")).toHaveLength(9);
});

it("stays out of the way when the suggestions fail to load", () => {
  (useSuggestedResearchers as jest.Mock).mockReturnValue({ data: undefined, error: new Error("500"), isLoading: false });
  const { container } = render(<SuggestedResearchers />);
  expect(container).toBeEmptyDOMElement();
});
