import { ImageResponse } from "next/og";

import { BrandMark } from "@/components/brand-mark";
import { SITE_DESCRIPTION, SITE_NAME } from "@/lib/site";

export const alt = `${SITE_NAME}: ${SITE_DESCRIPTION}`;
export const size = { width: 1200, height: 630 };
export const contentType = "image/png";

/** The link-preview card: the header's mark above the product name and summary. */
export default function OpenGraphImage() {
  return new ImageResponse(
    (
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          width: "100%",
          height: "100%",
          padding: "0 96px",
          background: "radial-gradient(circle at 16% 30%, rgba(86, 201, 251, 0.2), transparent 48%), #191f23",
          color: "#ecf5fa",
        }}
      >
        <BrandMark size={128} />
        <div style={{ marginTop: 56, fontSize: 88, letterSpacing: "-0.03em", lineHeight: 1 }}>{SITE_NAME}</div>
        <div style={{ marginTop: 26, fontSize: 38, color: "#c2d0d9" }}>{SITE_DESCRIPTION}</div>
      </div>
    ),
    size,
  );
}
