// Removal-request mailto for the site footer and the contact and privacy pages.
// Researcher pages carry no removal link of their own: the footer has one on
// every page.

function mailto(email: string, subject: string, body: string): string {
  // encodeURIComponent, not URLSearchParams: mail clients expect %20, not "+".
  return `mailto:${email}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
}

/** Removal mailto for the footer, privacy and contact pages, or null without an address. */
export function genericRemovalMailto(contactEmail: string | null): string | null {
  if (!contactEmail) return null;
  return mailto(
    contactEmail,
    "Removal request: Econ Newsfeed",
    [
      "Please remove me from Econ Newsfeed and stop crawling my website.",
      "",
      "Name:",
      "Profile link on Econ Newsfeed (if known):",
      "My website:",
    ].join("\n"),
  );
}
