import { describe, expect, it } from "vitest";

import { prettyBenchmarkName } from "./benchmark-name";

describe("prettyBenchmarkName", () => {
  it("reads a publication's slug as words", () => {
    expect(prettyBenchmarkName({ name: "apex-agents/apex-agents", org: "mercor" })).toBe("Apex Agents");
  });

  it("keeps a benchmark's own spelling", () => {
    expect(prettyBenchmarkName({ name: "gair/lite", org: "GAIR" })).toBe("AgencyBench");
  });
});
