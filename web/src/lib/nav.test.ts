import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import { DOCS_TARGETS } from "@/lib/docs-targets";
import { NAV } from "@/lib/nav";

describe("NAV", /** Group the Registry removal checks on the nav. */ () => {
  it("has no Registry page, nav row or docs help", /** The retired Registry page is gone and unreachable from the nav, the palette and docs help (#1791). */ () => {
    expect(existsSync(resolve(process.cwd(), "src/app/(app)/registry"))).toBe(false);
    expect(NAV.map(/** Read each nav row's route. */ (item) => item.href)).not.toContain("/registry");
    expect(DOCS_TARGETS.map(/** Read each docs target's route. */ (target) => target.href)).not.toContain("/registry");
  });
});
