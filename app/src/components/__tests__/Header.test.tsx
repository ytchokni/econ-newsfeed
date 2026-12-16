import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderToString } from "react-dom/server";
import Header from "../Header";
import { AuthProvider } from "@/lib/auth";

jest.mock("@/lib/api", () => ({ ...jest.requireActual("@/lib/api"), useCapabilities: () => ({ data: undefined }) }));

describe("Header", () => {
  it("renders the site title", () => {
    render(<Header />);
    expect(screen.getByText("Econ Newsfeed")).toBeInTheDocument();
  });

  it("renders navigation links", () => {
    render(<Header />);
    expect(screen.getByRole("link", { name: /^Feed$/i })).toHaveAttribute(
      "href",
      "/"
    );
    expect(
      screen.getByRole("link", { name: /^Researchers$/i })
    ).toHaveAttribute("href", "/researchers");
  });

  it("links the logo to the plain homepage", () => {
    render(<Header />);
    const logo = screen.getByRole("link", { name: "Econ Newsfeed home" });
    expect(logo).toHaveAttribute("href", "/");
    expect(logo).toHaveTextContent("Econ Newsfeed");
  });

  it("leaves the date out of server HTML so hydration cannot mismatch", () => {
    const html = renderToString(<Header />);
    expect(html).not.toMatch(/Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday/);
  });

  it("shows today's date on the client, hidden on narrow screens", () => {
    render(<Header />);
    const today = new Date().toLocaleDateString("en-US", { weekday: "long" });
    const date = screen.getByText(new RegExp(today));
    expect(date).toHaveClass("hidden", "sm:inline");
  });

  it("offers one Sign in button that opens the sign-in modal when signed out", async () => {
    render(<AuthProvider><Header /></AuthProvider>);
    expect(screen.queryByRole("button", { name: /subscribe/i })).not.toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Sign in" }));
    expect(screen.getByRole("dialog", { name: "Sign in or sign up" })).toBeInTheDocument();
  });

  it("closes the sign-in modal on Escape", async () => {
    const user = userEvent.setup();
    render(<AuthProvider><Header /></AuthProvider>);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
