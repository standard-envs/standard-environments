import { describe, expect, it } from "vitest";

import { prettyBenchmarkName } from "./benchmark-name";

describe("prettyBenchmarkName", () => {
  it("reads a publication's slug as words", () => {
    expect(prettyBenchmarkName({ name: "apex-agents/apex-agents", org: "mercor" })).toBe("Apex Agents");
    expect(prettyBenchmarkName({ name: "terminal-bench-2/terminal-bench-2", org: "terminal-bench-2" })).toBe("Terminal Bench 2");
    expect(prettyBenchmarkName({ name: "terminal-bench-2-1/terminal-bench-2-1", org: "terminal-bench-2-1" })).toBe("Terminal Bench 2 1");
  });

  it("keeps a benchmark's own spelling", () => {
    expect(prettyBenchmarkName({ name: "gair/lite", org: "GAIR" })).toBe("AgencyBench");
    expect(prettyBenchmarkName({ name: "gair/agencybench", org: "gair" })).toBe("AgencyBench");
  });

  it("retitles terminal-bench-4 in place to Terminal Bench 4.1", () => {
    expect(
      prettyBenchmarkName({ name: "terminal-bench-4/terminal-bench-4", org: "terminal-bench-4" }),
    ).toBe("Terminal Bench 4.1");
    expect(
      prettyBenchmarkName({ name: "terminal-bench-4", org: "TERMINAL-BENCH-4" }),
    ).toBe("Terminal Bench 4.1");
  });
});
