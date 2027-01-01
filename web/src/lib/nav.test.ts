import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import type { Identity } from "@/contracts";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { capabilitiesFor } from "@/lib/identity";
import { CORE_NAV, NAV, composeNav, visibleNav } from "@/lib/nav";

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

  it("omits Hub from CORE_NAV once /tasks is the default landing while keeping hidden Review", /** Verify Hub is gone from top-level NAV and hidden /review stays for RouteStub. */ () => {
    expect(CORE_NAV.some(/** Match a Hub nav row. */ (item) => item.href === "/tasks" || item.label === "Hub")).toBe(false);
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

  it("keeps unique core nav hrefs and composes private nav entries without changing public NAV", /** Verify core href uniqueness, private nav visibility gating, and public absence. */ () => {
    const coreHrefs = CORE_NAV.map(/** Read core nav href. */ (item) => item.href);
    expect(new Set(coreHrefs).size).toBe(coreHrefs.length);
    expect(NAV.slice(0, CORE_NAV.length)).toEqual(CORE_NAV);
    expect(NAV.some(/** Check private route absence. */ (item) => item.href === "/private-probe")).toBe(false);

    const composed = composeNav([
      {
        href: "/private-probe",
        label: "Private probe",
        visible: /** Show the private route to owners only. */ (_identity, capabilities) => capabilities.isOwner,
      },
    ]);
    const duplicate = {...CORE_NAV[0]!, label: "Conflicting link"};
    expect(composeNav([duplicate])).toEqual(CORE_NAV);
    expect(composeNav([composed.at(-1)!, composed.at(-1)!])).toEqual(composed);
    const restricted = composed.at(-1)!;
    const unrestricted = {...restricted, visible: /** Available to every viewer. */ () => true};
    for (const entries of [[unrestricted, restricted], [restricted, unrestricted]]) {
      const links = composeNav(entries).filter(/** Select the conflicting extension route. */ item => item.href === restricted.href);
      expect(links).toHaveLength(1);
      expect(links[0]!.visible(identities[3]!, capabilitiesFor(identities[3]!))).toBe(false);
      expect(links[0]!.visible(identities[0]!, capabilitiesFor(identities[0]!))).toBe(true);
    }
    const ownerNav = visibleNav(identities[0]!, capabilitiesFor(identities[0]!), composed).map(/** Read owner nav hrefs. */ (item) => item.href);
    const labNav = visibleNav(identities[3]!, capabilitiesFor(identities[3]!), composed).map(/** Read lab nav hrefs. */ (item) => item.href);
    expect(ownerNav).toContain("/private-probe");
    expect(labNav).not.toContain("/private-probe");
  });
});
