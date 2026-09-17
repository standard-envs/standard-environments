import { describe, expect, it } from "vitest";

import { STAGE_TONE, stageTone } from "./stage-tone";

describe("stage tone ladder", () => {
  it("tiers the five sandbox stages from waiting to working", () => {
    expect([
      STAGE_TONE.placing,
      STAGE_TONE.acquiring_capacity,
      STAGE_TONE.booting,
      STAGE_TONE.running,
      STAGE_TONE.grading,
    ]).toEqual(["neutral", "warn", "warn", "accent", "model"]);
  });

  it("falls back to the status tone when a run carries no stage", () => {
    expect(stageTone(null, "ok")).toBe("ok");
    expect(stageTone(undefined, "err")).toBe("err");
    expect(stageTone("acquiring_capacity", "ok")).toBe("warn");
  });

  it("tones the two submit pre-flight stages neutral (427, 422)", () => {
    expect(stageTone("checking_images", "ok")).toBe("neutral");
    expect(stageTone("publishing", "ok")).toBe("neutral");
  });
});
