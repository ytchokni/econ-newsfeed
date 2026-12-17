/**
 * The site shows each paper only as it is now (#393): no copy may promise
 * or reveal when an item appeared: homepage header, metadata or share image.
 */
import { readFileSync } from "fs";
import { join } from "path";
import { render, screen } from "@testing-library/react";
import { SITE_DESCRIPTION } from "@/lib/seo";

jest.mock("next-auth/react", () => ({
  useSession: () => ({ data: null, status: "unauthenticated" }),
  signIn: jest.fn(),
  signOut: jest.fn(),
}));
jest.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const TIMING = /the day (it|they) appears?|\bappeared\b|\bdiscovered\b/i;

describe("no copy about when an item appeared", () => {
  it("the header tagline does not say when work appears", async () => {
    const { default: Header } = await import("@/components/Header");
    render(<Header />);
    const tagline = screen.getByText(/Stay up to date with new work from economists/);
    expect(tagline.textContent).toBe("Stay up to date with new work from economists.");
  });

  it("the site description does not say when work appears", () => {
    expect(SITE_DESCRIPTION).not.toMatch(TIMING);
  });

  it("the share image draws its text from the site description", async () => {
    const { shareImageText } = await import("@/lib/share-image");
    const { OG_IMAGE_PATH } = await import("@/lib/seo");
    const text = shareImageText();
    expect(text.description).toBe(SITE_DESCRIPTION);
    expect(Object.values(text).join(" ")).not.toMatch(TIMING);
    expect(OG_IMAGE_PATH).toBe("/share-image");
  });

  it("no page or component source carries the old phrase", () => {
    for (const file of ["components/Header.tsx", "lib/seo.ts", "app/layout.tsx", "app/page.tsx", "app/share-image/route.tsx", "lib/share-image.ts"]) {
      const src = readFileSync(join(__dirname, "..", file), "utf8");
      expect([file, TIMING.test(src)]).toEqual([file, false]);
    }
  });
});
