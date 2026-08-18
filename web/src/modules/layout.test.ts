import { describe, expect, it } from "vitest";
import { z } from "zod";

import { LAYOUTS, trialReviewLayout, workbenchLayout } from "@/data/layouts";

import { layoutConfigSchema, moduleInstanceSchema, slotSchema, validateLayout } from "./layout";
import { MODULE_REGISTRY } from "./registry";
import type { AnyModuleManifest, LayoutConfig } from "./types";

/**
 * Layouts are data, which means a surface can break without a single line of
 * code changing. `validateLayout` is what a layout editor, the server on save,
 * and CI all use to find that out before a user does -- so the two layouts we
 * actually ship are validated here against the real registry.
 */

function manifest(over: Partial<AnyModuleManifest> = {}): AnyModuleManifest {
  return {
    id: "stub",
    name: "Stub",
    description: "",
    version: "1.0.0",
    configSchema: z.object({ mode: z.enum(["a", "b"]) }),
    requires: [],
    writes: [],
    load: async () => ({ default: () => null }),
    ...over,
  };
}

const layout = (slots: LayoutConfig["slots"]): LayoutConfig => ({
  id: "test",
  name: "Test",
  slots,
});

describe("the layouts we ship", () => {
  it.each(Object.keys(LAYOUTS))("%s validates against the real registry", (id) => {
    expect(validateLayout(LAYOUTS[id], MODULE_REGISTRY)).toEqual([]);
  });

  it("indexes every layout by its own id", () => {
    for (const [key, value] of Object.entries(LAYOUTS)) {
      expect(value.id).toBe(key);
    }
  });

  /** The two surfaces are the same modules arranged differently (SPEC §6.3.4). */
  it("builds both surfaces out of registered modules only", () => {
    const used = [workbenchLayout, trialReviewLayout]
      .flatMap((l) => Object.values(l.slots))
      .flatMap((slot) => slot.instances)
      .map((i) => i.moduleId);
    expect(new Set(used).size).toBeGreaterThan(1);
    for (const id of used) expect(MODULE_REGISTRY[id]).toBeDefined();
  });

  it("gives every instance in a layout a unique instanceId", () => {
    for (const config of Object.values(LAYOUTS)) {
      const ids = Object.values(config.slots).flatMap((s) =>
        s.instances.map((i) => i.instanceId),
      );
      expect(new Set(ids).size).toBe(ids.length);
    }
  });
});

describe("validateLayout", () => {
  const registry = { stub: manifest() };

  it("reports an unknown module id with the slot it came from", () => {
    const problems = validateLayout(
      layout({
        main: { presentation: "stack", instances: [{ instanceId: "i1", moduleId: "ghost", config: {} }] },
      }),
      registry,
    );

    expect(problems).toEqual([
      {
        slot: "main",
        instanceId: "i1",
        moduleId: "ghost",
        kind: "unknown-module",
        message: 'No module registered with id "ghost".',
      },
    ]);
  });

  it("reports an invalid config with the offending field path", () => {
    const problems = validateLayout(
      layout({
        main: {
          presentation: "stack",
          instances: [{ instanceId: "i1", moduleId: "stub", config: { mode: "c" } }],
        },
      }),
      registry,
    );

    expect(problems).toHaveLength(1);
    expect(problems[0].kind).toBe("invalid-config");
    expect(problems[0].message).toContain("mode");
  });

  it("labels a root-level schema failure rather than printing an empty path", () => {
    const problems = validateLayout(
      layout({
        main: {
          presentation: "stack",
          instances: [{ instanceId: "i1", moduleId: "stub", config: "not an object" }],
        },
      }),
      registry,
    );
    expect(problems[0].message).toContain("(root)");
  });

  it("reports every problem, across every slot, rather than the first", () => {
    const problems = validateLayout(
      layout({
        left: {
          presentation: "stack",
          instances: [
            { instanceId: "a", moduleId: "ghost", config: {} },
            { instanceId: "b", moduleId: "stub", config: { mode: "c" } },
          ],
        },
        right: {
          presentation: "tabs",
          instances: [{ instanceId: "c", moduleId: "also-ghost", config: {} }],
        },
      }),
      registry,
    );

    expect(problems.map((p) => p.instanceId)).toEqual(["a", "b", "c"]);
    expect(problems.map((p) => p.kind)).toEqual([
      "unknown-module",
      "invalid-config",
      "unknown-module",
    ]);
  });

  it("does not check the config of a module it could not resolve", () => {
    const problems = validateLayout(
      layout({
        main: {
          presentation: "stack",
          instances: [{ instanceId: "a", moduleId: "ghost", config: { mode: "c" } }],
        },
      }),
      registry,
    );
    expect(problems).toHaveLength(1);
    expect(problems[0].kind).toBe("unknown-module");
  });

  it("passes a layout with no slots at all", () => {
    expect(validateLayout(layout({}), registry)).toEqual([]);
  });
});

describe("layout schemas", () => {
  it("defaults presentation to stack and config to an empty object", () => {
    const parsed = slotSchema.parse({
      instances: [{ instanceId: "i", moduleId: "m" }],
    });
    expect(parsed.presentation).toBe("stack");
    expect(parsed.instances[0].config).toEqual({});
  });

  it("rejects a slot with no instances", () => {
    expect(slotSchema.safeParse({ instances: [] }).success).toBe(false);
  });

  it("rejects empty ids, which would break React keys and DOM ids", () => {
    expect(moduleInstanceSchema.safeParse({ instanceId: "", moduleId: "m" }).success).toBe(
      false,
    );
    expect(moduleInstanceSchema.safeParse({ instanceId: "i", moduleId: "" }).success).toBe(
      false,
    );
  });

  it("accepts the layouts we ship, so server-sent layouts share their shape", () => {
    for (const config of Object.values(LAYOUTS)) {
      expect(layoutConfigSchema.safeParse(config).success).toBe(true);
    }
  });

  it("rejects a layout missing a name", () => {
    expect(layoutConfigSchema.safeParse({ id: "x", slots: {} }).success).toBe(false);
  });
});
