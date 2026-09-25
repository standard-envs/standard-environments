import { describe, expect, it } from "vitest";

import type { Identity, Role } from "@/contracts";

import { VISITOR, capabilitiesFor } from "./identity";

/**
 * `capabilitiesFor` is the single translation between "who you are" and "what
 * the host will let a module do" (SPEC §6.2). Every write in the app is gated
 * on its output, so the whole matrix is worth pinning rather than the one row
 * a feature happened to need.
 */

function identity(role: Role, canReview: boolean): Identity {
  return { userId: `usr_${role}`, displayName: role, role, canReview };
}

describe("capabilitiesFor", () => {
  it.each([
    // role          canReview  canWrite  canReview(out)  isAdmin  isOwner
    ["contributor", false, true, false, false, false],
    ["contributor", true, true, true, false, false],
    ["lab", false, false, false, false, false],
    ["lab", true, false, true, false, false],
    ["dev", false, true, true, true, false],
    ["dev", true, true, true, true, false],
    ["admin", false, true, true, true, true],
    ["admin", true, true, true, true, true],
  ] as const)(
    "%s with canReview=%s -> write %s / review %s / admin %s / owner %s",
    (role, canReview, expectedWrite, expectedReview, expectedAdmin, expectedOwner) => {
      expect(capabilitiesFor(identity(role, canReview))).toEqual({
        canWrite: expectedWrite,
        canReview: expectedReview,
        isAdmin: expectedAdmin,
        isOwner: expectedOwner,
      });
    },
  );

  /** The point of D2: reviewing is a capability, not a rung on a ladder. */
  it("lets a contributor review without becoming an admin", () => {
    const caps = capabilitiesFor(identity("contributor", true));
    expect(caps.canReview).toBe(true);
    expect(caps.isAdmin).toBe(false);
  });

  /** Labs consume tasks; they never author them, review flag or not. */
  it("never grants a lab write access", () => {
    expect(capabilitiesFor(identity("lab", true)).canWrite).toBe(false);
  });

  /** Admin is unconditional -- an admin row with a stale flag still reviews. */
  it("grants an admin review regardless of the stored flag", () => {
    expect(capabilitiesFor(identity("admin", false)).canReview).toBe(true);
  });
});

describe("a visitor", () => {
  it("holds no capability at all", () => {
    expect(capabilitiesFor(VISITOR)).toEqual({ canWrite: false, canReview: false, isAdmin: false, isOwner: false });
  });
});
