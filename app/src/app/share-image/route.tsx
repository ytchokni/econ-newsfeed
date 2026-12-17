import { ImageResponse } from "next/og";
import { SHARE_IMAGE_SIZE, shareImageText } from "@/lib/share-image";

// The Open Graph / Twitter share image (OG_IMAGE_PATH), drawn from the same
// SITE_NAME and SITE_DESCRIPTION as the page metadata, so the image can never
// say something the site no longer does. Rendered once at build time.
// A route handler (not app/opengraph-image.tsx) so every page keeps the
// explicit openGraph/twitter images that lib/seo.ts sets.
export const dynamic = "force-static";

const CREAM = "#F9F6F0";
const GREEN = "#2E6B48";
const INK = "#1C1C1A";
const BODY = "#3A3936";

export function GET() {
  const { kicker, title, description } = shareImageText();
  return new ImageResponse(
    (
      <div
        style={{
          width: "100%",
          height: "100%",
          display: "flex",
          flexDirection: "column",
          background: CREAM,
          padding: "72px 80px 72px 80px",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 22 }}>
          <div style={{ width: 20, height: 20, borderRadius: 10, background: GREEN }} />
          <div style={{ fontSize: 32, letterSpacing: 2, color: BODY }}>{kicker}</div>
        </div>
        <div style={{ display: "flex", flexDirection: "column", marginTop: 110 }}>
          <div style={{ fontSize: 96, color: INK, letterSpacing: -1, lineHeight: 1 }}>{title}</div>
          <div style={{ fontSize: 38, color: BODY, lineHeight: 1.4, marginTop: 28, maxWidth: 900 }}>
            {description}
          </div>
        </div>
        <div style={{ display: "flex", flexGrow: 1 }} />
        <div style={{ height: 8, borderRadius: 4, background: GREEN }} />
      </div>
    ),
    { ...SHARE_IMAGE_SIZE, headers: { "Cache-Control": "public, max-age=86400" } },
  );
}
