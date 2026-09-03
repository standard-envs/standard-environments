import { describe, expect, it } from "vitest";

import { STAGE_TONE, stageTone } from "./stage-tone";

describe("stage tone ladder", () => {
  it("tiers the four sandbox stages from waiting to working", () => {
    expect([
      STAGE_TONE.placing,
      STAGE_TONE.scheduled,
      STAGE_TONE.running,
      STAGE_TONE.grading,
    ]).toEqual(["neutral", "warn", "accent", "model"]);
  });

  it("falls back to the status tone when a run carries no stage", () => {
    expect(stageTone(null, "ok")).toBe("ok");
    expect(stageTone(undefined, "err")).toBe("err");
    expect(stageTone("scheduled", "ok")).toBe("warn");
  });
});
