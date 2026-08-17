/**
 * Layout config: the runtime half of the composition contract.
 *
 * A layout is data. It arrives from the server (SPEC §7 — the `projects`
 * service owns "module layout config", the ~10% of the world object that
 * survives) and is validated here before anything renders. Nothing about a
 * surface is compiled in.
 */

import { z } from "zod";

import type { AnyModuleManifest, LayoutConfig } from "./types";

export const moduleInstanceSchema = z.object({
  instanceId: z.string().min(1),
  moduleId: z.string().min(1),
  title: z.string().optional(),
  config: z.unknown().default({}),
});

export const slotSchema = z.object({
  presentation: z.enum(["stack", "tabs"]).default("stack"),
  instances: z.array(moduleInstanceSchema).min(1),
});

export const layoutConfigSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
  slots: z.record(z.string(), slotSchema),
});

export type ValidationProblem = {
  readonly slot: string;
  readonly instanceId: string;
  readonly moduleId: string;
  readonly kind: "unknown-module" | "invalid-config";
  readonly message: string;
};

/**
 * Whole-layout validation, independent of rendering.
 *
 * The host re-checks each instance as it renders, but a layout editor (and
 * CI, and the server on save) needs to know a config is bad *before* anyone
 * opens the page. Two clean failure modes and no third: either the module id
 * is unknown, or the instance config does not satisfy that module's schema.
 */
export function validateLayout(
  layout: LayoutConfig,
  registry: Readonly<Record<string, AnyModuleManifest>>,
): readonly ValidationProblem[] {
  const problems: ValidationProblem[] = [];

  for (const [slot, slotConfig] of Object.entries(layout.slots)) {
    for (const instance of slotConfig.instances) {
      const manifest = registry[instance.moduleId];
      if (!manifest) {
        problems.push({
          slot,
          instanceId: instance.instanceId,
          moduleId: instance.moduleId,
          kind: "unknown-module",
          message: `No module registered with id "${instance.moduleId}".`,
        });
        continue;
      }
      const parsed = manifest.configSchema.safeParse(instance.config);
      if (!parsed.success) {
        problems.push({
          slot,
          instanceId: instance.instanceId,
          moduleId: instance.moduleId,
          kind: "invalid-config",
          message: parsed.error.issues
            .map((i) => `${i.path.join(".") || "(root)"}: ${i.message}`)
            .join("; "),
        });
      }
    }
  }

  return problems;
}
