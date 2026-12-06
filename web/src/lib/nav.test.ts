import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import type { Identity } from "@/contracts";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { capabilitiesFor } from "@/lib/identity";
import { NAV, mayOpenRuns, visibleNav } from "@/lib/nav";

const identities: readonly Identity[] = [
  { userId: "admin", displayName: "Admin", role: "admin", canReview: false },
  { userId: "dev", displayName: "Dev", role: "dev", canReview: false },
  { userId: "contributor", displayName: "Contributor", role: "contributor", canReview: true },
  { userId: "lab", displayName: "Lab", role: "lab", canReview: false },
];

describe("NAV", /** Group the Registry removal checks on the nav. */ () => {
  it("has no Registry page, nav row or docs help", /** The retired Registry page is gone and unreachable from the nav, the palette and docs help (#1791). */ () => {
    expect(existsSync(resolve(process.cwd(), "src/app/(app)/registry"))).toBe(false);
    expect(NAV.map(/** Read each nav row's route. */ (item) => item.href)).not.toContain("/registry");
    expect(DOCS_TARGETS.map(/** Read each docs target's route. */ (target) => target.href)).not.toContain("/registry");
  });

  it("shows the Runs row to admins and devs only, as mayOpenRuns says", /** The all-runs list is for admins (STA-450), so the nav row and the route share one answer. */ () => {
    const runs = NAV.find(/** Find the Runs row RouteStub reads. */ (item) => item.href === "/runs");
    const shown = identities.filter(/** Keep the identities the nav row is shown to. */ (identity) => runs?.visible(identity, capabilitiesFor(identity)));
    expect(shown.map(/** Read each identity's role. */ (identity) => identity.role)).toEqual(["admin", "dev"]);
    for (const identity of identities) {
      expect(mayOpenRuns(identity, capabilitiesFor(identity))).toBe(shown.includes(identity));
    }
  });

  it("hides Review from every identity and keeps the row", /** RouteStub refuses /review from this row, so deleting it would open the page (#2475). */ () => {
    const review = NAV.find(/** Find the Review row RouteStub reads. */ (item) => item.href === "/review");
    expect(review).toBeDefined();
    for (const identity of identities) {
      const capabilities = capabilitiesFor(identity);
      expect(review?.visible(identity, capabilities)).toBe(false);
      expect(visibleNav(identity, capabilities).map(/** Read each shown route. */ (item) => item.href)).not.toContain("/review");
    }
  });
});
