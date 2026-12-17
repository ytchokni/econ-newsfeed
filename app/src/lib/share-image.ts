import { SITE_DESCRIPTION, SITE_NAME } from "./seo";

/** Size of the share image at OG_IMAGE_PATH (matches seo.ts's ogImages). */
export const SHARE_IMAGE_SIZE = { width: 1200, height: 630 };

/** Text on the share image: the site's own name and description, nothing else. */
export function shareImageText(): { kicker: string; title: string; description: string } {
  return { kicker: "ECONNEWSFEED.ORG", title: SITE_NAME, description: SITE_DESCRIPTION };
}
