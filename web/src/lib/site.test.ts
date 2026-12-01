import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

import { LANDING_ORIGIN } from "./site";

/** The landing origin the app links to is the one the landing site's wrangler.jsonc names as SITE_ORIGIN. */
it("names the same landing origin as the landing site's wrangler.jsonc SITE_ORIGIN", () => {
  const match = /"SITE_ORIGIN"\s*:\s*"([^"]+)"/.exec(readFileSync("../landing/wrangler.jsonc", "utf8"));
  expect(match?.[1]).toBe(LANDING_ORIGIN);
});
