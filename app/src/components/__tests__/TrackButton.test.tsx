import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SWRConfig } from "swr";
import TrackButton, { PENDING_TRACK_KEY } from "../TrackButton";
import { useAuth } from "@/lib/auth";
import type { PublicationStatus } from "@/lib/types";

const mockOpenLoginModal = jest.fn();
jest.mock("@/lib/auth", () => ({
  useAuth: jest.fn(),
  useLoginModal: () => ({ openLoginModal: mockOpenLoginModal }),
}));

const TOKEN = "test-token";

function signedIn() {
  (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: true, isLoading: false, accessToken: TOKEN });
}

function signedOut() {
  (useAuth as jest.Mock).mockReturnValue({ isAuthenticated: false, isLoading: false, accessToken: null });
}

function mockApi(tracked: number[], writeStatus = 204) {
  (global.fetch as jest.Mock).mockImplementation((url: string, init?: RequestInit) => {
    if (init?.method === "POST" || init?.method === "DELETE") {
      if (writeStatus === 204 && init.method === "POST") tracked = [5, ...tracked.filter((id) => id !== 5)];
      if (writeStatus === 204 && init.method === "DELETE") tracked = tracked.filter((id) => id !== 5);
      return Promise.resolve({ ok: writeStatus < 300, status: writeStatus, statusText: "", json: async () => ({}) });
    }
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ paper_ids: tracked, max: 500 }) });
  });
}

function writes() {
  return (global.fetch as jest.Mock).mock.calls
    .filter(([, init]: [string, RequestInit | undefined]) => init?.method)
    .map(([url, init]: [string, RequestInit]) => ({
      url,
      method: init.method,
      auth: (init.headers as Record<string, string>).Authorization,
    }));
}

function renderButton(status: PublicationStatus | null = "working_paper") {
  return render(
    <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false, dedupingInterval: 0 }}>
      <TrackButton paperId={5} status={status} />
    </SWRConfig>,
  );
}

beforeEach(() => {
  jest.resetAllMocks();
  global.fetch = jest.fn();
  sessionStorage.clear();
});

it("asks a signed-out visitor to sign in and remembers the paper", async () => {
  signedOut();
  mockApi([]);
  renderButton();
  await userEvent.setup().click(screen.getByRole("button", { name: "Track" }));
  expect(mockOpenLoginModal).toHaveBeenCalledTimes(1);
  expect(JSON.parse(sessionStorage.getItem(PENDING_TRACK_KEY)!).paperId).toBe(5);
  expect(writes()).toEqual([]);
});

it("tracks and untracks a paper for a signed-in user", async () => {
  signedIn();
  mockApi([]);
  renderButton();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Track" }));
  expect(await screen.findByRole("button", { name: "Tracking" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Tracking" }));
  await screen.findByRole("button", { name: "Track" });
  expect(writes()).toEqual([
    { url: "/api/users/tracked-papers/5", method: "POST", auth: `Bearer ${TOKEN}` },
    { url: "/api/users/tracked-papers/5", method: "DELETE", auth: `Bearer ${TOKEN}` },
  ]);
});

it("finishes a Track click after signing in", async () => {
  sessionStorage.setItem(PENDING_TRACK_KEY, JSON.stringify({ paperId: 5, at: Date.now() }));
  signedIn();
  mockApi([]);
  renderButton();
  await waitFor(() => expect(writes()).toEqual([
    { url: "/api/users/tracked-papers/5", method: "POST", auth: `Bearer ${TOKEN}` },
  ]));
  expect(sessionStorage.getItem(PENDING_TRACK_KEY)).toBeNull();
  expect(await screen.findByRole("button", { name: "Tracking" })).toBeInTheDocument();
});

it("forgets a stale or different pending click", async () => {
  sessionStorage.setItem(PENDING_TRACK_KEY, JSON.stringify({ paperId: 5, at: Date.now() - 60 * 60 * 1000 }));
  signedIn();
  mockApi([]);
  renderButton();
  await screen.findByRole("button", { name: "Track" });
  await waitFor(() => expect(sessionStorage.getItem(PENDING_TRACK_KEY)).toBeNull());
  expect(writes()).toEqual([]);
});

it("hides Track on a published paper unless it is already tracked", async () => {
  signedIn();
  mockApi([]);
  const { unmount } = renderButton("published");
  await waitFor(() => expect(global.fetch).toHaveBeenCalled());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  unmount();

  mockApi([5]);
  renderButton("published");
  expect(await screen.findByRole("button", { name: "Tracking" })).toBeInTheDocument();
});

it("says so when the account tracks the most papers it can", async () => {
  signedIn();
  mockApi([], 409);
  renderButton();
  await userEvent.setup().click(await screen.findByRole("button", { name: "Track" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("You can track up to 500 papers");
  expect(await screen.findByRole("button", { name: "Track" })).toBeInTheDocument();
});
