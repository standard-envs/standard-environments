import { describe, expect, it } from "vitest";

import { homeHref, navHref } from "./nav";
import { VISITOR } from "./identity";
import { PRESETS } from "./identity-store";

describe("visitor routing", () => {
  it("sends a visitor to sign-in for every path isPublicPath does not open", () => {
    expect(navHref(VISITOR, "/benchmarks")).toBe("/benchmarks");
    expect(navHref(VISITOR, "/tasks")).toBe("/auth/sign-in?returnTo=%2Ftasks");
    expect(navHref(VISITOR, "/benchmarks-admin")).toBe("/auth/sign-in?returnTo=%2Fbenchmarks-admin");
  });

  it("leaves a member's links alone and homes each identity where it may land", () => {
    expect(navHref(PRESETS.dev, "/tasks")).toBe("/tasks");
    expect(homeHref(VISITOR)).toBe("/benchmarks");
    expect(homeHref(PRESETS.contributor)).toBe("/tasks");
  });
});
