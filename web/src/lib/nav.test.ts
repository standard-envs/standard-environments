import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import type { Identity } from "@/contracts";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { capabilitiesFor } from "@/lib/identity";
import { NAV, visibleNav } from "@/lib/nav";

const identities: readonly Identity[] = [
  { userId: "admin", displayName: "Admin", role: "admin", canReview: false },
  { userId: "dev", displayName: "Dev", role: "dev", canReview: false },
  { userId: "contributor", displayName: "Contributor", role: "contributor", canReview: true },
  { userId: "lab", displayName: "Lab", role: "lab", canReview: false },
];

describe("NAV", /** Group the Registry removal and MCP navigation checks on the nav. */ () => {
  it("removes the site-wide Runs route and navigation for all identities", () => {
    expect(existsSync(resolve(process.cwd(), "src/app/(app)/runs/page.tsx"))).toBe(false);
    expect(NAV.some((item) => item.href === "/runs")).toBe(false);
    expect(DOCS_TARGETS.map((target) => target.key)).not.toContain("runs");
    expect(DOCS_TARGETS.map((target) => target.href)).not.toContain("/runs");
  });

  it("has no Registry page, nav row or docs help", /** The retired Registry page is gone and unreachable from the nav, the palette and docs help (#1791). */ () => {
    expect(existsSync(resolve(process.cwd(), "src/app/(app)/registry"))).toBe(false);
    expect(NAV.map(/** Read each nav row's route. */ (item) => item.href)).not.toContain("/registry");
    expect(DOCS_TARGETS.map(/** Read each docs target's route. */ (target) => target.href)).not.toContain("/registry");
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

  it("places MCP right after Harnesses in NAV for all identities", /** Verify MCP sits immediately after Harnesses in the navigation bar. */ () => {
    const hrefs = NAV.map(/** Read each nav row's route. */ (item) => item.href);
    const harnessesIndex = hrefs.indexOf("/harnesses");
    expect(harnessesIndex).toBeGreaterThanOrEqual(0);
    expect(NAV[harnessesIndex + 1]).toMatchObject({ href: "/mcp", label: "MCP" });
    for (const identity of identities) {
      const shown = visibleNav(identity, capabilitiesFor(identity)).map(/** Read each shown route. */ (item) => item.href);
      expect(shown).toContain("/mcp");
    }
  });
});
