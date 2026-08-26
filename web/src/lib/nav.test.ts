import { describe, expect, it } from "vitest";

import type { ModuleCapabilities } from "@/modules/types";

import { PRESETS } from "./identity-store";
import { NAV, visibleNav } from "./nav";

const ALL_CAPS: ModuleCapabilities = {
  canWrite: true,
  canReview: true,
  isAdmin: true,
};

describe("NAV", () => {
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
});
