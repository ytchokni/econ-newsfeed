import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import TrackedPapersPage from "../page";
import { useAuth } from "@/lib/auth";
import { untrackPaper, useCapabilities, useNotificationPrefs, useTrackedPaperDetails } from "@/lib/api";
import type { TrackedPaper } from "@/lib/types";

const mockOpenLoginModal = jest.fn();
jest.mock("@/lib/auth", () => ({
  useAuth: jest.fn(),
  useLoginModal: () => ({ openLoginModal: mockOpenLoginModal }),
}));
jest.mock("@/lib/api", () => ({
  trackedPapersSwrKey: (userId: string | null) => (userId ? ["/api/me/tracked-papers", userId] : null),
  untrackPaper: jest.fn(),
  previewBibImport: jest.fn(),
  trackPapers: jest.fn(),
  useCapabilities: jest.fn(),
  useNotificationPrefs: jest.fn(),
  useTrackedPaperDetails: jest.fn(),
  useFollowing: () => ({ data: undefined }),
  useAllAuthors: () => ({ data: undefined }),
}));

const rr: TrackedPaper = {
  id: 7,
  title: "Firms and Workers",
  status: "revise_and_resubmit",
  venue: "Journal of Political Economy",
  year: "2026",
  doi: null,
  authors: [{ id: 2, first_name: "Ana", last_name: "Lee" }],
};
const wp: TrackedPaper = { ...rr, id: 8, title: "Trade and Space", status: "working_paper", venue: "NBER WP" };

const mutateDetails = jest.fn();

beforeEach(() => {
  jest.resetAllMocks();
  (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: true, isLoading: false, userId: "user:1" });
  (useCapabilities as jest.Mock).mockReturnValue({ data: { weekly_digest_available: true } });
  (useNotificationPrefs as jest.Mock).mockReturnValue({ data: { digest_enabled: true, last_digest_sent: null } });
  (useTrackedPaperDetails as jest.Mock).mockReturnValue({ data: { items: [rr, wp], max: 500 }, mutate: mutateDetails });
});

it("lists each tracked paper with its current status only", () => {
  render(<TrackedPapersPage />);
  expect(screen.getByRole("heading", { name: "Tracked papers" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Firms and Workers" })).toHaveAttribute("href", "/papers/7");
  expect(screen.getByText("Revise & Resubmit")).toBeInTheDocument();
  expect(screen.getByText("Journal of Political Economy")).toBeInTheDocument();
  // A working paper's series is not a journal: no "at NBER WP".
  expect(screen.getByText("Working Paper")).toBeInTheDocument();
  expect(screen.queryByText("NBER WP")).not.toBeInTheDocument();
  // No timeline: no arrows between statuses, no dates.
  expect(document.body.textContent).not.toMatch(/→|Discovered|ago/);
  expect(screen.getByText("2 papers")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Track papers from a .bib file" })).toBeInTheDocument();
});

it("untracks a paper", async () => {
  (untrackPaper as jest.Mock).mockResolvedValue(undefined);
  render(<TrackedPapersPage />);
  await userEvent.setup().click(screen.getByRole("button", { name: "Untrack Firms and Workers" }));
  expect(untrackPaper).toHaveBeenCalledWith(7);
  expect(mutateDetails).toHaveBeenCalledWith({ items: [wp], max: 500 }, false);
  await waitFor(() => expect(mutateDetails).toHaveBeenCalledWith());
});

it("points to the digest setting when the digest is off", () => {
  (useNotificationPrefs as jest.Mock).mockReturnValue({ data: { digest_enabled: false, last_digest_sent: null } });
  render(<TrackedPapersPage />);
  expect(screen.getByRole("link", { name: "Turn on the weekly digest" })).toHaveAttribute("href", "/settings");
});

it("explains how to track when the list is empty", () => {
  (useTrackedPaperDetails as jest.Mock).mockReturnValue({ data: { items: [], max: 500 }, mutate: mutateDetails });
  render(<TrackedPapersPage />);
  expect(screen.getByText("You're not tracking any papers yet.")).toBeInTheDocument();
});

it("asks a signed-out visitor to sign in", async () => {
  (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: false, isLoading: false, userId: null });
  (useTrackedPaperDetails as jest.Mock).mockReturnValue({ data: undefined, mutate: mutateDetails });
  render(<TrackedPapersPage />);
  await userEvent.setup().click(screen.getByRole("button", { name: "Sign in" }));
  expect(mockOpenLoginModal).toHaveBeenCalled();
});
