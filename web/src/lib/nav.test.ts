import { describe, expect, it } from "vitest";

import { DOCS_TARGETS } from "@/lib/docs-targets";
import { NAV } from "@/lib/nav";

describe("NAV", () => {
  it("has no Registry page in the nav or in docs help", /** The retired Registry page is unreachable from the nav, the palette and docs help (#1791). */ () => {
    expect(NAV.map(/** Read each nav row's route. */ (item) => item.href)).not.toContain("/registry");
    expect(DOCS_TARGETS.map(/** Read each docs target's route. */ (target) => target.href)).not.toContain("/registry");
  });
});
