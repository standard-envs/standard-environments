import { existsSync, readFileSync } from "node:fs";
import { expect, it } from "vitest";

import { LANDING_ORIGIN, TERMS_URL } from "./site";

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

/** The draft handoff falls back to the same landing origin, with no second copy of the literal. */
it("falls back to the landing origin in the draft route, not a second literal", () => {
  const route = readFileSync("src/app/blog/draft-access/route.ts", "utf8");
  expect(route).toContain("?? LANDING_ORIGIN");
  expect(route).not.toContain(LANDING_ORIGIN);
});

/** The sign-in terms link goes to the terms page the landing site builds from this file, so a moved or removed page fails here. */
it("points the sign-in terms link at the landing site's terms page", () => {
  expect(existsSync("../landing/src/pages/terms.astro")).toBe(true);
  expect(TERMS_URL).toBe(`${LANDING_ORIGIN}/terms/`);
});
