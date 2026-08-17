/**
 * The module registry.
 *
 * Only *manifests* are statically imported — an id, a name, a zod schema, and
 * a `load` thunk. Module implementations are behind `manifest.load()`, so
 * listing every module costs nothing and rendering one costs exactly one
 * chunk. This is the inversion of rl-studio's
 * `annotation-views/registry.ts`, which statically imported all 93 views into
 * a single bundle and made the registry itself the monolith.
 *
 * Third-party modules will register through the same shape (SPEC §6.3.3):
 * the only thing first-party about these entries is that their `load` thunk
 * happens to resolve to a local file.
 */

import { lazy, type ComponentType } from "react";

import { criteriaListManifest } from "./criteria-list/manifest";
import { gradePanelManifest } from "./grade-panel/manifest";
import { instructionEditorManifest } from "./instruction-editor/manifest";
import { transcriptViewerManifest } from "./transcript-viewer/manifest";
import { erase, type AnyModuleManifest, type ErasedModuleProps } from "./types";

const MODULES: readonly AnyModuleManifest[] = [
  instructionEditorManifest,
  criteriaListManifest,
  transcriptViewerManifest,
  gradePanelManifest,
].map(erase);

export const MODULE_REGISTRY: Readonly<Record<string, AnyModuleManifest>> =
  Object.freeze(
    Object.fromEntries(MODULES.map((m) => [m.id, m])) as Record<
      string,
      AnyModuleManifest
    >,
  );

/**
 * One `lazy()` wrapper per registered module, created at module scope.
 *
 * `lazy()` does not call the loader — React does, on first render — so
 * building this eagerly costs nothing and keeps every module's code out of
 * the initial bundle. Creating them here rather than inside the host also
 * means no component is ever constructed during render, which would silently
 * reset module state on every parent update.
 */
export const MODULE_COMPONENTS: Readonly<
  Record<string, ComponentType<ErasedModuleProps>>
> = Object.freeze(
  Object.fromEntries(MODULES.map((m) => [m.id, lazy(m.load)])) as Record<
    string,
    ComponentType<ErasedModuleProps>
  >,
);

export function getModule(id: string): AnyModuleManifest | undefined {
  return MODULE_REGISTRY[id];
}

export function listModules(): readonly AnyModuleManifest[] {
  return MODULES;
}
