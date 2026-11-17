import { describe, expect, it } from "vitest";
import { pageLabel } from "./page-label";

describe("pageLabel", () => {
  it("keeps the pathname and a view, and drops every other part of the URL", () => {
    expect(pageLabel("https://ge.test/benchmarks/custom/abc?view=leaderboard&sort=reward&token=secret#top"))
      .toEqual({ page: "/benchmarks/custom/abc", view: "leaderboard" });
  });

  it("reads a section as the view, and the view first when both are there", () => {
    expect(pageLabel("https://ge.test/settings?section=plugins")).toEqual({ page: "/settings", view: "plugins" });
    expect(pageLabel("https://ge.test/settings?section=plugins&view=runs")).toEqual({ page: "/settings", view: "runs" });
  });

  it("has no view when the query names none, or names one the registry refuses", () => {
    expect(pageLabel("https://ge.test/runs")).toEqual({ page: "/runs", view: null });
    expect(pageLabel("https://ge.test/runs?view=Two%20Words")).toEqual({ page: "/runs", view: null });
    expect(pageLabel("https://ge.test/runs?view=")).toEqual({ page: "/runs", view: null });
    expect(pageLabel("https://ge.test/runs?view=runs%0A")).toEqual({ page: "/runs", view: null });
  });

  it.each([null, undefined, "", "not a url", "/runs"])("has no label for %j, which is no absolute URL", (url) => {
    expect(pageLabel(url)).toBeNull();
  });
});
