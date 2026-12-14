import { describe, expect, it } from "vitest";

import { computeFeatureLabel } from "./compute-feature-label";

describe("computeFeatureLabel", () => {
  it("maps transfer metering features to display labels", () => {
    expect(computeFeatureLabel("task_pull")).toBe("Task pulls");
    expect(computeFeatureLabel("harness_pull")).toBe("Harness pulls");
    expect(computeFeatureLabel("mcp_pull")).toBe("MCP pulls");
    expect(computeFeatureLabel("artifact_download")).toBe("Artifact downloads");
    expect(computeFeatureLabel("vm_transfer")).toBe("VM transfer");
  });

  it("retains existing compute feature labels and unknown ids", () => {
    expect(computeFeatureLabel("harbor_run")).toBe("Harbor run");
    expect(computeFeatureLabel("future_feature")).toBe("future_feature");
  });
});
