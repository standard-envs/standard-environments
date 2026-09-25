import { describe, expect, it } from "vitest";

import type { ModuleCapabilities } from "@/modules/types";

import { PRESETS } from "./identity-store";
import { NAV, visibleNav } from "./nav";

const ALL_CAPS: ModuleCapabilities = {
  canWrite: true,
  canReview: true,
  isAdmin: true,
  isOwner: true,
};

describe("NAV", () => {
  it("shows the agent catalog to every identity", () => {
    for (const identity of Object.values(PRESETS)) {
      expect(
        visibleNav(identity, {
          canWrite: false,
          canReview: false,
          isAdmin: false,
          isOwner: false,
        }),
      ).toContainEqual(
        expect.objectContaining({
          href: "/agents",
          label: "Agents & harnesses",
        }),
      );
    }
  });

  /**
   * The bench moved inside the benchmark (principal ruling, 2026-08-26): it
   * is the Results tab of `/benchmarks/[id]`, not a destination of its own.
   * A stale nav entry would be the one thing that keeps saying otherwise, and
   * `/bench` now only redirects.
   */
  it("has no top-level Bench entry", () => {
    expect(NAV.map((item) => item.href)).not.toContain("/bench");
    expect(NAV.map((item) => item.label)).not.toContain("Bench");
  });

  it("still routes to the benchmark hierarchy that absorbed it", () => {
    expect(NAV.map((item) => item.href)).toContain("/benchmarks");
  });

  it("hides it from every identity, not just the default one", () => {
    for (const identity of Object.values(PRESETS)) {
      expect(
        visibleNav(identity, ALL_CAPS).map((item) => item.href),
      ).not.toContain("/bench");
    }
  });

  /**
   * "Get rid of results and put runs" (principal item 4, ticket 139). A run
   * outlives the workbench that launched it, so it needs a destination that
   * is not inside that workbench.
   */
  it("routes to Runs", () => {
    expect(NAV.map((item) => item.href)).toContain("/runs");
    expect(NAV.map((item) => item.label)).toContain("Runs");
  });

  it("shows Runs to every identity, not only the ones that can write", () => {
    for (const identity of Object.values(PRESETS)) {
      expect(
        visibleNav(identity, {
          canWrite: false,
          canReview: false,
          isAdmin: false,
          isOwner: false,
        }).map((item) => item.href),
      ).toContain("/runs");
    }
  });
});
