import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";

import {
  carryHarnessVersions,
  harnessVersionsFor,
  resolvedHarnessVersion,
  siblingRunGroups,
  siblingDuplicateRefusal,
  withHarnessVersion,
} from "./harness-versions";

const codex = {
  name: "codex",
  harnessVersions: {
    versions: ["0.156.1", "0.155.0"],
    newestVersion: "0.156.1",
    syncedAt: "2026-09-23T20:00:00Z",
  },
} as unknown as AgentRosterEntry;
const claude = { name: "claude-code" } as unknown as AgentRosterEntry;
const roster = [codex, claude];

const target = (harness: string, extra: Partial<RunTargetSelection> = {}) =>
  ({ harness, providerModelId: "openai/gpt-5.4-mini", ...extra }) as RunTargetSelection;

describe("siblingRunGroups", () => {
  it("keeps a selection with each harness once as one group", () => {
    const targets = [target("codex"), target("claude-code")];
    expect(siblingRunGroups(targets)).toEqual([targets]);
  });

  it("splits repeated harnesses into one group per occurrence", () => {
    const a = target("codex", { harnessVersion: "0.156.1" });
    const b = target("claude-code");
    const c = target("codex", { harnessVersion: "0.155.0" });
    expect(siblingRunGroups([a, b, c])).toEqual([[a, b], [c]]);
  });
});

describe("resolvedHarnessVersion", () => {
  it("reads an empty pick as the roster's newest", () => {
    expect(resolvedHarnessVersion(roster, target("codex"))).toBe("0.156.1");
    expect(
      resolvedHarnessVersion(roster, target("codex", { harnessVersion: "0.155.0" })),
    ).toBe("0.155.0");
    expect(resolvedHarnessVersion(roster, target("claude-code"))).toBeUndefined();
  });
});

describe("siblingDuplicateRefusal", () => {
  it("refuses a blank pick beside an explicit pick of the same newest release", () => {
    const refusal = siblingDuplicateRefusal(roster, [
      target("codex"),
      target("codex", { harnessVersion: "0.156.1" }),
    ]);
    expect(refusal).toMatch(/codex 0\.156\.1/);
  });

  it("accepts two different releases of one harness", () => {
    expect(
      siblingDuplicateRefusal(roster, [
        target("codex"),
        target("codex", { harnessVersion: "0.155.0" }),
      ]),
    ).toBeNull();
  });

  it("refuses a repeated harness that cannot pick a version", () => {
    expect(
      siblingDuplicateRefusal(roster, [target("claude-code"), target("claude-code")]),
    ).toMatch(/claude-code/);
  });

  it("refuses versions that run the same releases on different models (code review 834a36f00)", () => {
    expect(
      siblingDuplicateRefusal(roster, [
        target("codex"),
        target("codex", { providerModelId: "openai/gpt-5.4" }),
      ]),
    ).toBe("Compared versions 1 and 2 run the same releases (codex 0.156.1); pick a different version.");
  });

  it("refuses more versions than one comparison holds (code review 834a36f00)", () => {
    const five = {
      ...codex,
      harnessVersions: { ...codex.harnessVersions!, versions: ["5", "4", "3", "2", "1"] },
    } as AgentRosterEntry;
    const cards = ["5", "4", "3", "2", "1"].map((harnessVersion) =>
      target("codex", { harnessVersion }),
    );
    expect(siblingDuplicateRefusal([five], cards)).toBe(
      "Compare at most 4 versions at once.",
    );
    expect(siblingDuplicateRefusal([five], cards.slice(0, 4))).toBeNull();
  });

  it("treats an empty release list as unpickable (Codex, PR 491)", () => {
    const empty = {
      name: "codex",
      harnessVersions: { versions: [], newestVersion: null, syncedAt: null },
    } as unknown as AgentRosterEntry;
    expect(
      siblingDuplicateRefusal([empty], [target("codex"), target("codex", { providerModelId: "x/y" })]),
    ).toMatch(/cannot pick a version/);
  });
});

describe("harnessVersionsFor", () => {
  it("maps a pick, and nothing for a harness the roster cannot version", () => {
    expect(
      harnessVersionsFor(roster, [
        target("codex", { harnessVersion: "0.155.0" }),
        target("claude-code"),
      ]),
    ).toEqual({ codex: "0.155.0" });
  });

  it("pins the release an untouched card shows, so a catalog sync cannot swap it (Codex, PR 584)", () => {
    expect(harnessVersionsFor(roster, [target("codex")])).toEqual({ codex: "0.156.1" });
    const noNewest = {
      name: "codex",
      harnessVersions: { versions: ["0.156.1"], newestVersion: null, syncedAt: null },
    } as unknown as AgentRosterEntry;
    expect(harnessVersionsFor([noNewest], [target("codex")])).toEqual({ codex: "0.156.1" });
  });

  it("drops a pick the roster cannot version at all (Codex, PR 491 r4)", () => {
    expect(harnessVersionsFor([claude], [target("codex", { harnessVersion: "0.155.0" })])).toEqual({});
    const unversioned = { name: "codex" } as unknown as AgentRosterEntry;
    const pick = target("codex", { harnessVersion: "0.155.0" });
    expect(harnessVersionsFor([unversioned], [pick])).toEqual({});
    expect(resolvedHarnessVersion([unversioned], pick)).toBeUndefined();
  });

  it("keeps a pick that aged out of the roster window (code review, PR 499)", () => {
    const aged = target("codex", { harnessVersion: "0.140.0" });
    expect(harnessVersionsFor(roster, [aged])).toEqual({ codex: "0.140.0" });
    expect(resolvedHarnessVersion(roster, aged)).toBe("0.140.0");
  });
});

describe("carryHarnessVersions", () => {
  it("never carries across a removal, which shifts the cards (Codex, PR 491)", () => {
    const previous = [
      target("codex", { harnessVersion: "0.155.0" }),
      target("codex"),
    ];
    expect(carryHarnessVersions(previous, [target("codex")])[0]?.harnessVersion).toBe(
      undefined,
    );
  });

  it("keeps a card's pick when another control rebuilds the targets", () => {
    const previous = [target("codex", { harnessVersion: "0.155.0" })];
    const rebuilt = [target("codex", { providerModelId: "openai/gpt-5.5" })];
    expect(carryHarnessVersions(previous, rebuilt)[0]?.harnessVersion).toBe(
      "0.155.0",
    );
  });

  it("does not carry a pick onto a different harness", () => {
    const previous = [target("codex", { harnessVersion: "0.155.0" })];
    expect(
      carryHarnessVersions(previous, [target("claude-code")])[0]?.harnessVersion,
    ).toBeUndefined();
  });
});

describe("withHarnessVersion", () => {
  it("sets, replaces and clears a card's release without touching the rest", () => {
    const card = target("codex", { credentialId: "c1" });
    expect(withHarnessVersion(card, "0.155.0")).toEqual({ ...card, harnessVersion: "0.155.0" });
    expect(withHarnessVersion({ ...card, harnessVersion: "0.155.0" }, undefined)).toEqual(card);
    expect(withHarnessVersion(card, undefined)).not.toHaveProperty("harnessVersion");
  });
});
