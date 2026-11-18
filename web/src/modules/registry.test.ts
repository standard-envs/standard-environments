import { describe, expect, it } from "vitest";

import { MODULE_COMPONENTS, MODULE_REGISTRY, getModule, listModules } from "./registry";
import { ACTION_CAPABILITY } from "./types";
import type { ActionKey, ResourceKey } from "./types";

/**
 * Contract tests for the registry itself.
 *
 * Third-party modules will register through this same shape (SPEC §6.3.3), so
 * the invariants a module author has to satisfy are worth asserting once here
 * rather than discovering one crash at a time.
 */

/**
 * `ResourceMap` is type-level only -- nothing constructs one -- so the runtime
 * key list has to be restated. `satisfies` makes that restatement exhaustive:
 * adding a resource to `ResourceMap` without adding it here is a type error in
 * this file, which is the cheapest possible reminder.
 */
const RESOURCE_KEYS = {
  task: true,
  authoringDocument: true,
  criteria: true,
  transcript: true,
  grade: true,
  trials: true,
  trajectory: true,
  verifier: true,
  validityGate: true,
  taskTrials: true,
  credentials: true,
  credentialOptions: true,
  credentialUsage: true,
  agentRoster: true,
  endpoints: true,
  forkComparison: true,
} satisfies Record<ResourceKey, true>;

const isResourceKey = (key: string): key is ResourceKey => key in RESOURCE_KEYS;
const isActionKey = (key: string): key is ActionKey => key in ACTION_CAPABILITY;

describe("registry shape", () => {
  it("registers at least the four first-party modules", () => {
    expect(listModules().length).toBeGreaterThanOrEqual(4);
  });

  it("keys every manifest by its own id", () => {
    for (const [key, manifest] of Object.entries(MODULE_REGISTRY)) {
      expect(manifest.id).toBe(key);
    }
  });

  it("has no duplicate ids -- a collision would silently drop a module", () => {
    const ids = listModules().map((m) => m.id);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("pairs every manifest with exactly one lazy component", () => {
    expect(Object.keys(MODULE_COMPONENTS).sort()).toEqual(
      Object.keys(MODULE_REGISTRY).sort(),
    );
  });

  it("is frozen, so nothing can register a module at runtime", () => {
    expect(Object.isFrozen(MODULE_REGISTRY)).toBe(true);
    expect(Object.isFrozen(MODULE_COMPONENTS)).toBe(true);
  });

  it("resolves by id and returns undefined for anything else", () => {
    expect(getModule("transcript-viewer")?.id).toBe("transcript-viewer");
    expect(getModule("nope")).toBeUndefined();
  });
});

describe("manifest contract", () => {
  const modules = listModules();

  it.each(modules.map((m) => [m.id, m] as const))(
    "%s accepts an empty instance config",
    (_id, manifest) => {
      // Documented in ModuleManifest: "Must accept `{}`." A layout that places
      // a module without config must render, not show an error card.
      const parsed = manifest.configSchema.safeParse({});
      expect(parsed.success).toBe(true);
    },
  );

  it.each(modules.map((m) => [m.id, m] as const))(
    "%s declares only real resources and real writes",
    (_id, manifest) => {
      for (const key of manifest.requires) expect(isResourceKey(key)).toBe(true);
      for (const key of manifest.writes) expect(isActionKey(key)).toBe(true);
    },
  );

  it.each(modules.map((m) => [m.id, m] as const))(
    "%s carries the metadata a picker needs",
    (_id, manifest) => {
      expect(manifest.name).not.toBe("");
      expect(manifest.description).not.toBe("");
      expect(manifest.version).toMatch(/^\d+\.\d+\.\d+$/);
    },
  );

  it("declares no duplicate requires or writes", () => {
    for (const manifest of modules) {
      expect(new Set(manifest.requires).size).toBe(manifest.requires.length);
      expect(new Set(manifest.writes).size).toBe(manifest.writes.length);
    }
  });

  it("loads every module's component behind its thunk", async () => {
    for (const manifest of modules) {
      const loaded = await manifest.load();
      expect(typeof loaded.default).toBe("function");
    }
  });

  /** Read-only by construction is a claim the manifest makes; check it holds. */
  it("keeps the transcript viewer write-free", () => {
    expect(getModule("transcript-viewer")?.writes).toEqual([]);
  });
});

describe("action capabilities", () => {
  it("assigns a capability decision to every action in the contract", () => {
    // `ACTION_CAPABILITY` is an exhaustive Record at the type level; this is
    // the runtime half -- no key may be left undefined by a bad merge.
    for (const [action, capability] of Object.entries(ACTION_CAPABILITY)) {
      expect(action).not.toBe("");
      expect(capability === null || typeof capability === "string").toBe(true);
    }
  });

  /**
   * Credential writes are the one ungated mutation, and the exception is
   * listed rather than pattern-matched so that adding a second one is a
   * deliberate edit to this file. Loosening the rule to "mutations may be
   * null" would make the assertion vacuous, which is how a genuinely
   * unprotected write ships.
   */
  const SELF_SCOPED: readonly ActionKey[] = [
    "credentials.add",
    "credentials.revoke",
    "credentials.setDefault",
    "credentials.update",
    "credentials.checkUsage",
    "credentials.refreshModels",
    "endpoints.create",
    "endpoints.revoke",
    "endpoints.update",
    "endpoints.refresh",
    "endpoints.certifyJudge",
    "endpoints.declareQuantization",
    "endpoints.setSampling",
    "endpoints.load",
    "endpoints.unload",
    "endpoints.loadProgress",
  ];

  it("leaves navigation intents ungated and gates every mutation the host can gate", () => {
    for (const [action, capability] of Object.entries(ACTION_CAPABILITY)) {
      if (action.startsWith("ui.")) expect(capability).toBeNull();
      else if (SELF_SCOPED.includes(action as ActionKey)) expect(capability).toBeNull();
      else expect(capability).not.toBeNull();
    }
  });

  it("gates credential writes on identity at the server, not on a role here", () => {
    // A `lab` user has no `canWrite`, and must still be able to store their
    // own key. The server scopes every credential operation to the
    // authenticated principal and refuses even an admin reaching for someone
    // else's, so the boundary is identity rather than role.
    for (const action of SELF_SCOPED) expect(ACTION_CAPABILITY[action]).toBeNull();
  });

  it("requires can_review -- not can_write -- for ground truth", () => {
    expect(ACTION_CAPABILITY["grade.setGroundTruth"]).toBe("canReview");
  });
});
