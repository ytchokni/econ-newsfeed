import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import SettingsPage from "../page";
import { signOut } from "next-auth/react";
import { useCapabilities, useNotificationPrefs, updateNotificationPrefs, signOutEverywhere } from "@/lib/api";

jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn() }) }));
jest.mock("@/lib/auth", () => ({ useAuth: () => ({
  user: { name: "Jane", email: "jane@example.test" }, isAuthenticated: true, isLoading: false, accessToken: "test-token"
}) }));
jest.mock("@/lib/api", () => ({
  useCapabilities: jest.fn(), useNotificationPrefs: jest.fn(), updateNotificationPrefs: jest.fn(), signOutEverywhere: jest.fn(),
}));
const prefs = { digest_enabled: true, last_digest_sent: null };
const mutate = jest.fn();
beforeEach(() => {
  jest.resetAllMocks();
  (useNotificationPrefs as jest.Mock).mockReturnValue({ data: prefs, mutate });
});

it.each([
  { data: undefined },
  { data: { weekly_digest_available: false } },
  { data: { weekly_digest_available: true }, error: new Error("offline") },
])("disables delivery when capability is unavailable or unknown", (capability) => {
  (useCapabilities as jest.Mock).mockReturnValue(capability);
  render(<SettingsPage />);
  expect(screen.getByRole("switch", { name: "Weekly digest" })).toBeDisabled();
  expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "true");
  expect(screen.getByText(/temporarily unavailable/)).toBeInTheDocument();
  expect(updateNotificationPrefs).not.toHaveBeenCalled();
});

it("reports a failed preference save and restores the prior preference", async () => {
  (useCapabilities as jest.Mock).mockReturnValue({ data: { weekly_digest_available: true } });
  (updateNotificationPrefs as jest.Mock).mockRejectedValue(new Error("provider unavailable"));
  const user = userEvent.setup();
  render(<SettingsPage />);
  await user.click(screen.getByRole("switch"));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Could not save"));
  expect(mutate).toHaveBeenLastCalledWith(prefs, false);
});

it("signs out of all devices, then this one", async () => {
  (useCapabilities as jest.Mock).mockReturnValue({ data: { weekly_digest_available: true } });
  (signOutEverywhere as jest.Mock).mockResolvedValue(undefined);
  const user = userEvent.setup();
  render(<SettingsPage />);
  await user.click(screen.getByRole("button", { name: "Sign out of all devices" }));
  expect(signOutEverywhere).toHaveBeenCalledWith("test-token");
  await waitFor(() => expect(signOut).toHaveBeenCalledWith({ callbackUrl: "/" }));
});

it("stays signed in and says so when signing out everywhere fails", async () => {
  (useCapabilities as jest.Mock).mockReturnValue({ data: { weekly_digest_available: true } });
  (signOutEverywhere as jest.Mock).mockRejectedValue(new Error("API error: 503"));
  const user = userEvent.setup();
  render(<SettingsPage />);
  await user.click(screen.getByRole("button", { name: "Sign out of all devices" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Could not sign out your other devices"));
  expect(signOut).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Sign out of all devices" })).toBeEnabled();
});
