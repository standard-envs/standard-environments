// @vitest-environment node
import { expect, it } from "vitest";

import Icon, { size as iconSize } from "@/app/icon";
import OpenGraphImage, { size as previewSize } from "@/app/opengraph-image";

it.each([
  ["tab icon", Icon, iconSize],
  ["link preview", OpenGraphImage, previewSize],
])("draws the %s as a PNG of its declared size", async (_, draw, size) => {
  const response = draw();
  const png = new DataView(await response.arrayBuffer());
  expect(response.headers.get("content-type")).toBe("image/png");
  expect(png.getUint32(0)).toBe(0x89504e47);
  expect({ width: png.getUint32(16), height: png.getUint32(20) }).toEqual(size);
});
