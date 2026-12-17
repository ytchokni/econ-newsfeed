import { render, screen, within } from "@testing-library/react";
import ContactPage from "../contact/page";
import PrivacyPage from "../privacy/page";
import SiteFooter from "@/components/SiteFooter";
import { genericRemovalMailto } from "@/lib/removal";
import { getContactEmail } from "@/lib/site-info";

const ORIGINAL_ENV = process.env;

beforeEach(() => {
  process.env = { ...ORIGINAL_ENV };
  delete process.env.CONTACT_EMAIL;
  delete process.env.SITE_URL;
});

afterAll(() => {
  process.env = ORIGINAL_ENV;
});

describe("site info", () => {
  it("reads a valid CONTACT_EMAIL and ignores junk", () => {
    expect(getContactEmail()).toBeNull();
    process.env.CONTACT_EMAIL = " owner@example.test ";
    expect(getContactEmail()).toBe("owner@example.test");
    process.env.CONTACT_EMAIL = "not an email";
    expect(getContactEmail()).toBeNull();
  });
});

describe("removal mailto link", () => {
  it("is null without a contact address", () => {
    expect(genericRemovalMailto(null)).toBeNull();
  });

  it("encodes spaces as %20 and asks for the profile link", () => {
    const href = genericRemovalMailto("o@example.test")!;
    expect(href.startsWith("mailto:o@example.test?subject=")).toBe(true);
    expect(href).not.toContain("+");
    const params = new URLSearchParams(href.split("?")[1]);
    expect(params.get("subject")).toBe("Removal request: Econ Newsfeed");
    expect(params.get("body")).toContain("Profile link on Econ Newsfeed");
  });
});

describe("contact page (Impressum)", () => {
  it("shows the owner and the configured address, with no placeholder text", () => {
    process.env.CONTACT_EMAIL = "owner@example.test";
    render(<ContactPage />);
    expect(screen.getByRole("heading", { name: /Impressum \(Angaben gemäß § 5 DDG\)/ })).toBeInTheDocument();
    expect(screen.getAllByText(/Yogam Tchokni/).length).toBeGreaterThan(0);
    expect(screen.getByText("Germany")).toBeInTheDocument();
    // Unset address lines are left out, not shown as placeholders.
    expect(document.body.textContent).not.toMatch(/TO BE COMPLETED|address as above|null/);
    expect(screen.getByRole("link", { name: "owner@example.test" })).toHaveAttribute(
      "href",
      "mailto:owner@example.test",
    );
    expect(screen.getByRole("link", { name: "Request removal by email" }).getAttribute("href")).toMatch(
      /^mailto:owner@example\.test\?subject=Removal%20request/,
    );
    expect(screen.getAllByText(/EconNewsfeedBot/).length).toBeGreaterThan(0);
    const researchers = document.getElementById("researchers")!;
    expect(researchers.textContent).toMatch(/link at the bottom of every page/);
    expect(researchers.textContent).not.toMatch(/researcher page/);
  });

  it("leaves the email lines out when CONTACT_EMAIL is not set, with no placeholder", () => {
    render(<ContactPage />);
    const text = document.body.textContent || "";
    expect(text).not.toMatch(/CONTACT_EMAIL|TO BE COMPLETED|not configured|Email:/);
    expect(screen.queryByRole("link", { name: "Request removal by email" })).toBeNull();
    expect(screen.getAllByText(/EconNewsfeedBot/).length).toBeGreaterThan(0);
  });
});

describe("privacy page", () => {
  it("covers processing, processors, legal bases, retention and rights", () => {
    process.env.CONTACT_EMAIL = "owner@example.test";
    render(<PrivacyPage />);
    const text = document.body.textContent || "";
    for (const expected of [
      "Art. 6(1)(f)",
      "Art. 6(1)(b)",
      "Art. 21",
      "Art. 77",
      "Hetzner",
      "GoatCounter",
      "Resend",
      "Google AI Studio",
      "OpenAlex",
      "Crossref",
      "Email sign-in",
      "one-way hash",
      "How long we keep data",
      "The controller under the GDPR is Yogam Tchokni, Germany.",
    ]) {
      expect(text).toContain(expected);
    }
    expect(text).not.toMatch(/TO BE COMPLETED|\[|null/);
    // The site moved off Vercel (Dec 2026); visitor counting is self-hosted.
    expect(text).not.toContain("Vercel");
    expect(text).not.toMatch(/Google Analytics|no analytics/i);
    const statistics = document.getElementById("statistics")!;
    expect(statistics.textContent).toMatch(/No cookies/);
    expect(statistics.textContent).toMatch(/Global Privacy Control/);
    // What GoatCounter 2.7.0 keeps beyond the counts (see docker-compose.prod.yml).
    expect(statistics.textContent).toMatch(/no record of individual page views/);
    expect(statistics.textContent).toMatch(/USA, Russia and China also the\s+region/);
    expect(statistics.textContent).toMatch(/8 hours after\s+your last page view/);
    expect(statistics.textContent).toMatch(/restarted in the meantime/);
    expect(statistics.textContent).toMatch(/bots[\s\S]*user agent[\s\S]*30\s+days/);
    const researchers = document.getElementById("researchers")!;
    // Removal is offered in the footer, not on each researcher page.
    expect(researchers.textContent).toMatch(/link at the bottom of any page/);
    expect(researchers.textContent).not.toMatch(/researcher page/);
    expect(within(researchers).getByRole("link", { name: "Request removal by email" })).toHaveAttribute(
      "href",
      expect.stringMatching(/^mailto:owner@example\.test/),
    );
  });

  it("without CONTACT_EMAIL, drops the email lines and sends removal requests to /contact", () => {
    render(<PrivacyPage />);
    const text = document.body.textContent || "";
    expect(text).not.toMatch(/CONTACT_EMAIL|TO BE COMPLETED|not configured|Email:|\[|null/);
    expect(text).toContain("The controller under the GDPR is Yogam Tchokni, Germany. See also the Impressum.");
    const researchers = document.getElementById("researchers")!;
    expect(within(researchers).getByRole("link", { name: "Request removal" })).toHaveAttribute(
      "href", "/contact#researchers",
    );
    expect(screen.getByRole("link", { name: "contact page" })).toHaveAttribute("href", "/contact");
  });
});

describe("site footer", () => {
  it("links the legal pages and the removal request", () => {
    process.env.CONTACT_EMAIL = "owner@example.test";
    render(<SiteFooter />);
    const nav = screen.getByRole("navigation", { name: "Footer" });
    expect(within(nav).getByRole("link", { name: "About" })).toHaveAttribute("href", "/about");
    expect(within(nav).getByRole("link", { name: /Contact & Impressum/ })).toHaveAttribute("href", "/contact");
    expect(within(nav).getByRole("link", { name: "Privacy" })).toHaveAttribute("href", "/privacy");
    const removal = within(nav).getByRole("link", { name: "Researchers: request removal" });
    expect(removal.getAttribute("href")).toMatch(/^mailto:owner@example\.test\?subject=Removal%20request/);
    // A real link, last in the footer, reachable by keyboard.
    expect(removal.tagName).toBe("A");
    expect(removal).not.toHaveAttribute("tabindex");
    const links = within(nav).getAllByRole("link");
    expect(links[links.length - 1]).toBe(removal);
  });

  it("falls back to the privacy section without an address", () => {
    render(<SiteFooter />);
    expect(screen.getByRole("link", { name: /request removal/ })).toHaveAttribute("href", "/privacy#researchers");
  });
});
