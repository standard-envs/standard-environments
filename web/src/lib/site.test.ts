import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

import { LANDING_ORIGIN } from "./site";

/**
 * The landing origin the app links to is the one the landing site's wrangler.jsonc names as SITE_ORIGIN.
 * Review note (rejected in part): the path stays cwd-relative, as the other web tests read it, because
 * import.meta.url failed under this vitest setup ("The URL must be of scheme file"). The match is anchored
 * to a line start, so a commented-out line cannot satisfy it.
 */
it("names the same landing origin as the landing site's wrangler.jsonc SITE_ORIGIN", () => {
  const match = /^\s*"SITE_ORIGIN"\s*:\s*"([^"]+)"/m.exec(readFileSync("../landing/wrangler.jsonc", "utf8"));
  expect(match?.[1]).toBe(LANDING_ORIGIN);
});
