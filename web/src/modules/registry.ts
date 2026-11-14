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

import { credentialVaultManifest } from "./credential-vault/manifest";
import { criteriaListManifest } from "./criteria-list/manifest";
import { failureModesManifest } from "./failure-modes/manifest";
import { forkComparisonManifest } from "./fork-comparison/manifest";
import { gradePanelManifest } from "./grade-panel/manifest";
import { hintLadderManifest } from "./hint-ladder/manifest";
import { instructionEditorManifest } from "./instruction-editor/manifest";
import { selfHostedServersManifest } from "./self-hosted-servers/manifest";
import { trajectoryViewerManifest } from "./trajectory-viewer/manifest";
import { transcriptViewerManifest } from "./transcript-viewer/manifest";
import { verifierPanelManifest } from "./verifier-panel/manifest";
import { erase, type AnyModuleManifest, type ErasedModuleProps } from "./types";

const MODULES: readonly AnyModuleManifest[] = [
  instructionEditorManifest,
  criteriaListManifest,
  transcriptViewerManifest,
  gradePanelManifest,
  // The diagnostics modules (SPEC §8.4d, §8.4e, §8.4i). Added alongside the
  // originals rather than replacing them: `transcript-viewer` renders the
  // `Transcript` contract and `trajectory-viewer` renders raw ATIF, so every
  // existing layout keeps working unchanged.
  trajectoryViewerManifest,
  verifierPanelManifest,
  failureModesManifest,
  hintLadderManifest,
  // The credential vault (SPEC §5.3c, §8.4j). A settings surface built out of
  // the same registry as the workbench, which is what stops "user settings"
  // becoming the one page with its own bespoke rendering path.
  credentialVaultManifest,
  selfHostedServersManifest,
  forkComparisonManifest,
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

/**
 * Every manifest in registration order, a duplicate id included.
 * The Registry page was its one app caller (#1791); it stays because the contract tests need this
 * list to catch a duplicate id, which `MODULE_REGISTRY` silently collapses.
 */
export function listModules(): readonly AnyModuleManifest[] {
  return MODULES;
}
