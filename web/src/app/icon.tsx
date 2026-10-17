import { ImageResponse } from "next/og";

import { BrandMark } from "@/components/brand-mark";

export const size = { width: 64, height: 64 };
export const contentType = "image/png";

/** The browser-tab icon; favicon.ico is a raster of the same mark for clients that ask for it by name. */
export default function Icon() {
  return new ImageResponse(<BrandMark size={size.width} />, size);
}
