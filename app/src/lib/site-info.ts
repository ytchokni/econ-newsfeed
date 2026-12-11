// Site owner details for the Impressum, privacy page and removal links.
// Server-only: reads env vars at request/build time.

/**
 * Site owner details. The postal address is left out until the owner adds it
 * (§ 5 DDG expects one); unset lines are omitted, never shown as placeholders.
 */
export const SITE_OWNER: {
  name: string;
  street: string | null;
  city: string | null;
  country: string;
} = {
  name: "Yogam Tchokni",
  street: null,
  city: null,
  country: "Germany",
};

/** The owner's postal address lines that are set (street, city, country). */
export function ownerAddressLines(): string[] {
  return [SITE_OWNER.street, SITE_OWNER.city, SITE_OWNER.country].filter(
    (line): line is string => Boolean(line),
  );
}

export const PRIVACY_LAST_UPDATED = "2026-11-27";

/** Public contact address from CONTACT_EMAIL, or null if not configured. */
export function getContactEmail(): string | null {
  const value = (process.env.CONTACT_EMAIL || "").trim();
  return /^[^\s@<>"]+@[^\s@<>"]+\.[^\s@<>"]+$/.test(value) ? value : null;
}
