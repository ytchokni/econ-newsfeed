import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import DigestSignupPrompt, { DIGEST_PROMPT_DISMISSED_KEY } from "../DigestSignupPrompt";
import { updateNotificationPrefs, useCapabilities, useNotificationPrefs } from "@/lib/api";
import { useAuth } from "@/lib/auth";

jest.mock("@/lib/api", () => ({
  useCapabilities: jest.fn(),
  useNotificationPrefs: jest.fn(),
  updateNotificationPrefs: jest.fn(),
}));
jest.mock("@/lib/auth", () => ({ useAuth: jest.fn() }));

const mockCapabilities = useCapabilities as jest.Mock;
const mockPrefs = useNotificationPrefs as jest.Mock;
const mockUpdate = updateNotificationPrefs as jest.Mock;
const mockAuth = useAuth as jest.Mock;
const mutate = jest.fn();

function setup({
  pending = true,
  available = true,
  signedIn = true,
}: { pending?: boolean; available?: boolean; signedIn?: boolean } = {}) {
  mockAuth.mockReturnValue({
    isAuthenticated: signedIn,
    accessToken: signedIn ? "tok" : null,
  });
  mockCapabilities.mockImplementation((enabled: boolean) => ({
    data: enabled ? { weekly_digest_available: available } : undefined,
    error: undefined,
  }));
  mockPrefs.mockImplementation((token: string | null) => ({
    data: token
      ? { digest_enabled: false, digest_choice_pending: pending, last_digest_sent: null }
      : undefined,
    mutate,
  }));
  render(<DigestSignupPrompt />);
}

beforeEach(() => {
  jest.clearAllMocks();
  window.sessionStorage.clear();
  mockUpdate.mockResolvedValue(undefined);
});

it("asks a new account with the box unchecked", () => {
  setup();
  expect(screen.getByRole("dialog", { name: "Welcome to Econ Newsfeed" })).toBeInTheDocument();
  expect(
    screen.getByRole("checkbox", {
      name: "Send me the weekly digest of new papers from researchers I follow",
    }),
  ).not.toBeChecked();
});

it("stores yes when the box is ticked", async () => {
  const user = userEvent.setup();
  setup();
  await user.click(screen.getByRole("checkbox"));
  await user.click(screen.getByRole("button", { name: "Continue" }));
  expect(mockUpdate).toHaveBeenCalledWith({ digest_enabled: true }, "tok");
  // The settings page reads the same SWR entry.
  expect(mutate).toHaveBeenCalledWith(
    expect.objectContaining({ digest_enabled: true, digest_choice_pending: false }),
    false,
  );
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

it("stores no when the box is left unchecked", async () => {
  const user = userEvent.setup();
  setup();
  await user.click(screen.getByRole("button", { name: "Continue" }));
  expect(mockUpdate).toHaveBeenCalledWith({ digest_enabled: false }, "tok");
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

it("keeps the question open after a failed save, and Not now still closes it", async () => {
  const user = userEvent.setup();
  mockUpdate.mockRejectedValueOnce(new Error("503"));
  setup();
  await user.click(screen.getByRole("button", { name: "Continue" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not save your choice");
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  expect(mutate).not.toHaveBeenCalled();

  // A failed save never traps the user: they can put the question off.
  await user.click(screen.getByRole("button", { name: "Not now" }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(window.sessionStorage.getItem(DIGEST_PROMPT_DISMISSED_KEY)).toBe("1");
});

it.each([
  ["Not now", async (user: ReturnType<typeof userEvent.setup>) =>
    user.click(screen.getByRole("button", { name: "Not now" }))],
  ["the close button", async (user: ReturnType<typeof userEvent.setup>) =>
    user.click(screen.getByRole("button", { name: "Close" }))],
  ["Escape", async (user: ReturnType<typeof userEvent.setup>) => user.keyboard("{Escape}")],
])("%s puts the question off for this session without answering it", async (_label, act) => {
  const user = userEvent.setup();
  setup();
  await act(user);
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(mockUpdate).not.toHaveBeenCalled(); // still pending on the server
  expect(mutate).not.toHaveBeenCalled();
  expect(window.sessionStorage.getItem(DIGEST_PROMPT_DISMISSED_KEY)).toBe("1");
});

it("stays closed for the rest of the browser session once put off", () => {
  window.sessionStorage.setItem(DIGEST_PROMPT_DISMISSED_KEY, "1");
  setup();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

it("moves focus into the dialog and keeps it there", async () => {
  const user = userEvent.setup();
  setup();
  const checkbox = screen.getByRole("checkbox");
  expect(checkbox).toHaveFocus();
  const close = screen.getByRole("button", { name: "Close" });
  const notNow = screen.getByRole("button", { name: "Not now" });
  // Shift+Tab from the first control wraps to the last, Tab from the last to the first.
  close.focus();
  await user.tab({ shift: true });
  expect(notNow).toHaveFocus();
  await user.tab();
  expect(close).toHaveFocus();
});

it("does not ask accounts that already chose", () => {
  setup({ pending: false });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

it("does not ask while digest delivery is unavailable", () => {
  setup({ available: false });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(mockPrefs).toHaveBeenCalledWith(null);
});

it("does nothing for visitors who are not signed in", () => {
  setup({ signedIn: false });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(mockPrefs).toHaveBeenCalledWith(null);
  expect(mockCapabilities).toHaveBeenCalledWith(false);
});
