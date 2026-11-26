import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";

import {
  LISTING_DEADLINE_MS,
  cardRow,
  cardRowKey,
  carryHarnessVersions,
  harnessVersionRefusalIndex,
  harnessVersionsFor,
  stalledIfOverdue,
  resolvedHarnessVersion,
  rowCredentials,
  withListingWait,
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

describe("rowCredentials", () => {
  it("names each card's sign-in or own API key, never a gateway card with no key (#1784)", () => {
    const picks = [
      target("goose", { gateway: "litellm", credentialId: "key-b", credentialSource: "byo_api_key" }),
      target("goose", { harnessVersion: "1.2.0", credentialId: "key-c" }),
      target("goose", { gateway: "litellm" }),
      target("codex", { credentialId: "sign-in-a", credentialSource: "byo_oauth" }),
    ];
    expect(rowCredentials(picks, "goose")).toBe("key-b");
    expect(rowCredentials(picks, "goose@1.2.0")).toBe("key-c");
    expect(rowCredentials(picks, "codex")).toBe("sign-in-a");
  });
});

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

describe("harnessVersionRefusalIndex", () => {
  it("uses the attempted comparison group when two cards share the same release", () => {
    const targets = [
      target("codex"),
      target("claude-code"),
      target("codex", { harnessVersion: "0.156.1", providerModelId: "openai/gpt-5.5" }),
    ];
    const detail = { harness: "codex", version: "0.156.1" };
    expect(harnessVersionRefusalIndex({ ...detail, comparisonRun: 2 }, roster, targets)).toBe(2);
    expect(harnessVersionRefusalIndex({ ...detail, comparisonRun: 1 }, roster, targets)).toBe(0);
    expect(harnessVersionRefusalIndex({ ...detail, comparisonRun: 4 }, roster, targets, 2)).toBe(2);
    expect(harnessVersionRefusalIndex({ ...detail, comparisonRun: 2 }, roster, targets, 2)).toBe(0);
  });
});

describe("siblingDuplicateRefusal", () => {
  it("refuses a blank arm beside an explicit pin in either order when no live release exists", () => {
    const empty = { ...codex, harnessVersions: { versions: [], newestVersion: null, syncedAt: null } };
    const blank = target("codex");
    const pinned = target("codex", { harnessVersion: "0.155.0" });
    expect(siblingDuplicateRefusal([empty], [blank, pinned])).toMatch(/choose a cataloged release/i);
    expect(siblingDuplicateRefusal([empty], [pinned, blank])).toMatch(/choose a cataloged release/i);
  });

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

  it("requires explicit pins on both comparison cards when the live list is empty", () => {
    const empty = {
      name: "codex",
      harnessVersions: { versions: [], newestVersion: null, syncedAt: null },
    } as unknown as AgentRosterEntry;
    expect(
      siblingDuplicateRefusal([empty], [target("codex"), target("codex", { providerModelId: "x/y" })]),
    ).toMatch(/choose a cataloged release/i);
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

  it("keeps a recorded pick absent from the live suggestions (code review, PR 499)", () => {
    const aged = target("codex", { harnessVersion: "0.140.0" });
    expect(harnessVersionsFor(roster, [aged])).toEqual({ codex: "0.140.0" });
    expect(resolvedHarnessVersion(roster, aged)).toBe("0.140.0");
  });

  it("preserves an explicit pin when the versionable harness has no live releases", () => {
    const empty = {
      ...roster[0]!,
      harnessVersions: { versions: [], newestVersion: null, syncedAt: null },
    };
    const recorded = target("codex", { harnessVersion: "0.140.0" });
    expect(harnessVersionsFor([empty], [recorded])).toEqual({ codex: "0.140.0" });
  });

  it("leaves an untouched card unpinned when the versionable harness has no live releases", () => {
    const empty = { ...codex, harnessVersions: { versions: [], newestVersion: null, syncedAt: null } };
    expect(harnessVersionsFor([empty], [target("codex")])).toEqual({});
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

describe("cardRowKey and cardRow", () => {
  const listedAt = (listedVersion: string | undefined, choices: string[]) =>
    ({
      name: "codex",
      ...(listedVersion ? { listedVersion } : {}),
      modelCatalog: { state: "credential_derived", choices },
    }) as unknown as AgentRosterEntry;

  it("keys a picked release apart from the default read", () => {
    expect(cardRowKey({ harness: "codex" })).toBe("codex");
    expect(cardRowKey({ harness: "codex", harnessVersion: "0.158.0" })).toBe("codex@0.158.0");
  });

  it("gives each card the row read at its own release, never a sibling's (AE2)", () => {
    const newest = listedAt(undefined, ["gpt-6.1-sol"]);
    const older = listedAt("0.158.0", ["gpt-5.4"]);
    const rows = [newest, older];

    expect(cardRow(rows, { harness: "codex" })).toBe(newest);
    expect(cardRow(rows, { harness: "codex", harnessVersion: "0.158.0" })).toBe(older);
    // Still loading: no row, so the card waits instead of showing the newest list.
    expect(cardRow([newest], { harness: "codex", harnessVersion: "0.158.0" })).toBeUndefined();
  });
});

describe("withListingWait and stalledIfOverdue", () => {
  const listing = {
    name: "codex",
    modelCatalog: { state: "credential_derived", choices: [], freshness: "unavailable", reason: "listing" },
  } as unknown as AgentRosterEntry;
  const listed = {
    name: "codex",
    modelCatalog: { state: "credential_derived", choices: ["openai/gpt-6.1-sol"], freshness: "fresh" },
  } as unknown as AgentRosterEntry;

  it("keeps a listing row's wait from the first read that saw it", () => {
    const first = withListingWait(listing, undefined, 1_000);
    const later = withListingWait(listing, first, 61_000);

    expect(first.listingWait).toEqual({ since: 1_000, stalled: false });
    expect(later.listingWait).toEqual({ since: 1_000, stalled: false });
  });

  it("marks an overdue wait stalled for a failed read, and leaves others alone", () => {
    const first = withListingWait(listing, undefined, 1_000);

    expect(stalledIfOverdue(first, 1_000 + LISTING_DEADLINE_MS)?.listingWait).toEqual({
      since: 1_000,
      stalled: true,
    });
    expect(stalledIfOverdue(first, 2_000)).toBeUndefined();
    expect(stalledIfOverdue(listed, 1_000 + LISTING_DEADLINE_MS)).toBeUndefined();
  });

  it("marks the wait stalled once a read lands past the deadline", () => {
    const first = withListingWait(listing, undefined, 1_000);
    const late = withListingWait(listing, first, 1_000 + LISTING_DEADLINE_MS);

    expect(late.listingWait).toEqual({ since: 1_000, stalled: true });
  });

  it("drops the wait once the list arrives, so the next wait starts afresh", () => {
    const first = withListingWait(listing, undefined, 1_000);
    const done = withListingWait(listed, first, 9_000);

    expect(done).not.toHaveProperty("listingWait");
    expect(withListingWait(listing, done, 20_000).listingWait?.since).toBe(20_000);
  });

  it("waits on a credential choice's list as well as the row's own", () => {
    const choiceListing = {
      ...listed,
      credentialChoices: [{ credentialId: "c", kind: "api_key", source: "byo_api_key", label: "k", preferred: false, modelCatalog: listing.modelCatalog }],
    } as unknown as AgentRosterEntry;

    expect(withListingWait(choiceListing, undefined, 5).listingWait?.stalled).toBe(false);
  });
});
