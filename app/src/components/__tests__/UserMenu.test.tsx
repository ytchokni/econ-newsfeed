import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { signOut } from "next-auth/react";
import UserMenu from "../UserMenu";

jest.mock("@/lib/auth", () => ({
  useAuth: () => ({ user: { name: "Jane Doe", email: "jane@example.test", image: null } }),
}));

beforeEach(() => (signOut as jest.Mock).mockReset());

function setup() {
  const user = userEvent.setup();
  render(<><UserMenu /><button>Elsewhere</button></>);
  const button = screen.getByRole("button", { name: "Account menu for Jane Doe" });
  return { user, button };
}

it("opens with the keyboard on the first item and closes on Escape, back on the button", async () => {
  const { user, button } = setup();
  expect(button).toHaveAttribute("aria-haspopup", "menu");
  expect(button).toHaveAttribute("aria-expanded", "false");

  button.focus();
  await user.keyboard("{Enter}");
  expect(button).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("menu", { name: "Account" })).toBeInTheDocument();
  expect(screen.getByRole("menuitem", { name: "Settings" })).toHaveFocus();

  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("menuitem", { name: "Tracked papers" })).toHaveFocus();
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("menuitem", { name: "Sign out" })).toHaveFocus();
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("menuitem", { name: "Settings" })).toHaveFocus();
  await user.keyboard("{End}");
  expect(screen.getByRole("menuitem", { name: "Sign out" })).toHaveFocus();

  await user.keyboard("{Escape}");
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  expect(button).toHaveFocus();
});

it("opens on the last item with ArrowUp", async () => {
  const { user, button } = setup();
  button.focus();
  await user.keyboard("{ArrowUp}");
  expect(screen.getByRole("menuitem", { name: "Sign out" })).toHaveFocus();
});

it("closes on a click or tap outside", async () => {
  const { user, button } = setup();
  await user.click(button);
  expect(screen.getByRole("menu")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Elsewhere" }));
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
});

it("links to Settings and signs out", async () => {
  const { user, button } = setup();
  await user.click(button);
  expect(screen.getByRole("menuitem", { name: "Settings" })).toHaveAttribute("href", "/settings");
  expect(screen.getByRole("menuitem", { name: "Tracked papers" })).toHaveAttribute("href", "/tracked");
  expect(screen.getByText("jane@example.test")).toBeInTheDocument();
  await user.click(screen.getByRole("menuitem", { name: "Sign out" }));
  expect(signOut).toHaveBeenCalled();
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
});
