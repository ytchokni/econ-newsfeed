import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { signIn, signOut } from "next-auth/react";
import { AuthProvider, useLoginModal } from "../auth";
import { useCapabilities } from "../api";
import * as api from "../api";

jest.mock("../api", () => ({
  ...jest.requireActual("../api"),
  useCapabilities: jest.fn(),
  requestEmailLoginCode: jest.fn(),
}));
function Trigger() {
  const { openLoginModal } = useLoginModal();
  return <button onClick={openLoginModal}>Log in</button>;
}

beforeEach(() => {
  (signIn as jest.Mock).mockReset();
  (signOut as jest.Mock).mockReset();
});

async function openModal(capabilities: Record<string, boolean> | undefined) {
  (useCapabilities as jest.Mock).mockReturnValue({ data: capabilities });
  const user = userEvent.setup();
  render(<AuthProvider><Trigger /></AuthProvider>);
  await user.click(screen.getByRole("button", { name: "Log in" }));
  return user;
}

it.each([undefined, false, true])("only promises a digest when delivery is available (%s)", async (available) => {
  window.history.replaceState({}, "", "/?feed=following");
  const user = await openModal(available === undefined ? undefined : { weekly_digest_available: available });
  expect(screen.getByText(/see their updates in your Following feed/)).toBeInTheDocument();
  if (available) expect(screen.getByText(/weekly email digest/)).toBeInTheDocument();
  else expect(screen.queryByText(/weekly email digest/)).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Continue with Google" }));
  expect(signIn).toHaveBeenCalledWith("google", {
    callbackUrl: "http://localhost/?feed=following",
    remember: "false",
  });
});

it.each([undefined, false, true])("offers email-code login only when the backend can send codes (%s)", async (available) => {
  await openModal(
    available === undefined ? undefined : { weekly_digest_available: false, email_login_available: available },
  );
  expect(screen.getByRole("button", { name: "Continue with Google" })).toBeInTheDocument();
  if (available) {
    expect(screen.getByLabelText("Email address")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Continue with email" })).toBeInTheDocument();
    expect(screen.getByText("or")).toBeInTheDocument();
  } else {
    expect(screen.queryByLabelText("Email address")).not.toBeInTheDocument();
    expect(screen.queryByText("or")).not.toBeInTheDocument();
  }
});

it("puts Google below the email sign-up, after an 'or' divider", async () => {
  await openModal({ weekly_digest_available: false, email_login_available: true });
  const email = screen.getByRole("button", { name: "Continue with email" });
  const divider = screen.getByText("or");
  const google = screen.getByRole("button", { name: "Continue with Google" });
  const follows = (a: Element, b: Element) =>
    Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  expect(follows(email, divider)).toBe(true);
  expect(follows(divider, google)).toBe(true);
  expect(screen.getByRole("heading", { name: "Sign in or sign up" })).toBeInTheDocument();
});

it("leaves Remember me unticked and sends the choice with Google sign-in", async () => {
  const user = await openModal({ weekly_digest_available: false, email_login_available: true });
  const box = screen.getByRole("checkbox", { name: "Remember me" });
  expect(box).not.toBeChecked();
  expect(box).toHaveAccessibleDescription(/30 days/);

  await user.click(box);
  expect(box).toBeChecked();
  await user.click(screen.getByRole("button", { name: "Continue with Google" }));
  expect(signIn).toHaveBeenLastCalledWith("google", expect.objectContaining({ remember: "true" }));

  await user.click(box);
  await user.click(screen.getByRole("button", { name: "Continue with Google" }));
  expect(signIn).toHaveBeenLastCalledWith("google", expect.objectContaining({ remember: "false" }));
});

it("passes Remember me to the email-code form", async () => {
  (api.requestEmailLoginCode as jest.Mock).mockResolvedValue({ expires_in: 600, resend_after: 60 });
  (signIn as jest.Mock).mockResolvedValue({ ok: true, error: null, status: 200, url: "/" });
  const user = await openModal({ weekly_digest_available: false, email_login_available: true });
  await user.click(screen.getByRole("checkbox", { name: "Remember me" }));
  await user.type(screen.getByLabelText("Email address"), "a@example.com");
  await user.click(screen.getByRole("button", { name: "Continue with email" }));
  await user.type(await screen.findByLabelText("Sign-in code"), "123456");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(signIn).toHaveBeenCalledWith("email-code", expect.objectContaining({ remember: "true" }));
});

it("signs the page out when the backend refuses its session", async () => {
  (useCapabilities as jest.Mock).mockReturnValue({ data: undefined });
  (signOut as jest.Mock).mockResolvedValue(undefined);
  render(<AuthProvider><Trigger /></AuthProvider>);
  global.fetch = jest.fn(async () => ({ ok: false, status: 401, statusText: "Unauthorized" })) as unknown as typeof fetch;
  await expect(api.followResearcher(1, "stale-token")).rejects.toThrow("UNAUTHORIZED");
  expect(signOut).toHaveBeenCalledWith({ redirect: false });
});
