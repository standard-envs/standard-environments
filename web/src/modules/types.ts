/**
 * THE MODULE CONTRACT (SPEC §6.3)
 * ═══════════════════════════════════════════════════════════════════════════
 *
 * A module is a pure, lazily-loaded React component that receives:
 *
 *   • `data`         — exactly the resources it declared, nothing wider
 *   • `actions`      — exactly the writes it declared, no-oped when read-only
 *   • `config`       — its own zod-validated instance config
 *   • `capabilities` — so it can hide affordances, not just have them fail
 *
 * and nothing else. It has no ambient context, no router, no query client,
 * and no API client. Given the same props it renders the same thing, in a
 * page, in a test, or in Storybook.
 *
 * Why this shape (the autopsy that produced it): rl-studio's annotation views
 * shared a `TaskDetailContext` with 75 fields, and 87 of 93 views bypassed it
 * to call the API directly anyway. The context was too wide to be a contract
 * and too narrow to be sufficient, so every view grew its own private data
 * path — which is how 93 views diverged into 401k lines that could never be
 * refactored together. The fix is not a better context. It is removing the
 * ambient channel entirely so that "this module needs X" has exactly one
 * expression: a line in its manifest.
 *
 * The rule that keeps it honest: if a module needs something it does not have,
 * that is a bug in this file, not a reason to import something. Widen the
 * contract in the open, where the cost is visible and reviewable.
 */

import type { ComponentType } from "react";
import type { z } from "zod";
import type {
  AgentVerdict,
  AtifTrajectory,
  AuthoringDocument,
  CliListing,
  Credential,
  CredentialOption,
  CredentialDraft,
  SavedTailnet,
  TailnetChange,
  CredentialPatch,
  CredentialUsage,
  CriteriaSet,
  EndpointCreated,
  EndpointDraft,
  EndpointPatch,
  ModelEndpoint,
  ForkComparison,
  GateResult,
  GradeReport,
  StudioLoadRequest,
  StudioLoadStatus,
  Task,
  TaskTrials,
  Transcript,
  TrialSummary,
  VerifierArtifacts,
} from "@/contracts";

/* ─────────────────────────────────────────────────────────────────────────
   1. Resources — what a module may ask for
   ───────────────────────────────────────────────────────────────────────── */

/**
 * The complete universe of data a module can request.
 *
 * This is a *type-level* registry, never a runtime object: nothing ever
 * constructs a value of type `ResourceMap`. A module names the keys it needs
 * and the host hands it a projection containing only those keys, so there is
 * no object to reach past. Adding a key here is a deliberate contract change.
 */
export interface ResourceMap {
  task: Task;
  authoringDocument: AuthoringDocument;
  criteria: CriteriaSet;
  transcript: Transcript;
  grade: GradeReport;
  trials: readonly TrialSummary[];

  /* ── the diagnostics surfaces (SPEC §8.4d, §8.4e, §8.4i) ──────────────
     Five keys rather than one `diagnostics` blob, because they have
     genuinely different scopes and a module should declare which it needs.
     `trajectory` and `verifier` are about ONE trial; `validityGate` and
     `validityGate` and `taskTrials` are about the exact task version across trials, which is exactly the
     input a per-trajectory grader does not get (§8.4d "Build note"). A
     module asking for one must not silently receive the other. */

  /** One trial's ATIF document, as written. Derivation lives in `lib/atif`. */
  trajectory: AtifTrajectory;
  /** One trial's `reward.json` + `reward-details.json`. */
  verifier: VerifierArtifacts;
  /** The server's authoritative validity-gate row for this exact task version. */
  validityGate: GateResult | null;
  /** Every graded trial of a task, across agents. The cross-model spread. */
  taskTrials: TaskTrials;

  /** The caller's own stored credentials (SPEC §5.3c, §8.4j — the vault).
   *  Metadata only: `Credential` has no secret field and the server has no
   *  endpoint that would populate one, so a module cannot render a token even
   *  by mistake. */
  credentials: readonly Credential[];
  /** Server-authored provider and credential-kind options. */
  credentialOptions: readonly CredentialOption[];
  /** The last Check usage answers the server stored, one per live credential. */
  credentialUsage: readonly CredentialUsage[];
  /** The native harness roster. The vault declares it because the roster is
   *  what the server uses to advertise which provider/kind pairs satisfy a
   *  harness, so the add form's options follow the server instead of a table
   *  the web app maintains by hand. */
  agentRoster: readonly AgentVerdict[];
  /** The caller's registered self-hosted model servers (ticket 144).
   *  Metadata only, like `credentials`: no token is ever readable back. */
  endpoints: readonly ModelEndpoint[];
  /** Explicit opt-in comparison; never supplied to the default draft editor. */
  forkComparison: ForkComparison;
}

export type ResourceKey = keyof ResourceMap;

/** What a host supplies. Partial: a host provides what its route knows. */
export type ResourceEnvelope = { readonly [K in ResourceKey]?: ResourceMap[K] };

/** What a module receives: its declared keys, all present, all non-optional. */
export type DataFor<K extends ResourceKey> = { readonly [P in K]: ResourceMap[P] };

/* ─────────────────────────────────────────────────────────────────────────
   2. Actions — what a module may do
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Every mutation and every navigation intent a module can express.
 *
 * Navigation is an *intent* (`ui.open*`), not a route: modules never import
 * `next/navigation`, so the same module works inside a page, a drawer, or a
 * split pane without knowing which. The host decides what "open" means.
 *
 * Async writes return a promise so a module can show pending/failed state
 * without owning a mutation library.
 */
export interface ActionMap {
  "task.setInstruction": (instruction: string) => Promise<void>;
  "authoringDocument.setInstruction": (instruction: string) => Promise<void>;
  "task.setTitle": (title: string) => Promise<void>;
  "criteria.setWeight": (criterionId: string, weight: number) => Promise<void>;
  "criteria.setStatement": (criterionId: string, statement: string) => Promise<void>;
  "criteria.remove": (criterionId: string) => Promise<void>;
  "grade.setGroundTruth": (criterionId: string, score: number) => Promise<void>;
  "credentials.add": (draft: CredentialDraft) => Promise<void>;
  "credentials.revoke": (credentialId: string) => Promise<void>;
  "credentials.setDefault": (credentialId: string) => Promise<void>;
  "credentials.update": (credentialId: string, patch: CredentialPatch) => Promise<void>;
  /** One click. `void` is a host that no-oped the write. */
  "credentials.tailnets": (change?: TailnetChange) => Promise<readonly SavedTailnet[] | void>;
  "credentials.checkUsage": () => Promise<readonly CredentialUsage[] | void>;
  /** Queues a fresh listing for this sign-in. `void` is a host that no-oped the write. */
  "credentials.refreshModels": (credentialId: string) => Promise<readonly CliListing[] | void>;
  /** Clears every cached catalog. `void` is a host that no-oped the write. */
  "credentials.refreshCatalog": () => Promise<readonly string[] | void>;
  /** Resolves to the connector bundle (shown once); `undefined` when the
   *  host no-oped the write. */
  "endpoints.create": (draft: EndpointDraft) => Promise<EndpointCreated | undefined>;
  /** Read revoked history only when requested; undefined is a host that omitted the action. */
  "endpoints.listRevoked": () => Promise<readonly ModelEndpoint[] | undefined>;
  /** Returns the revoked endpoint, or undefined when the host no-ops. */
  "endpoints.revoke": (endpointId: string) => Promise<ModelEndpoint | undefined>;
  "endpoints.update": (endpointId: string, patch: EndpointPatch) => Promise<void>;
  "endpoints.refresh": (endpointId: string) => Promise<void>;
  "endpoints.certifyJudge": (endpointId: string, gatewayAlias: string) => Promise<void>;
  "endpoints.declareQuantization": (
    endpointId: string,
    gatewayAlias: string,
    declaredQuantization: string | null,
  ) => Promise<void>;
  "endpoints.setSampling": (
    endpointId: string,
    gatewayAlias: string,
    sampling: Readonly<Record<string, number | string | null>>,
  ) => Promise<void>;
  /** `undefined` is a host that omitted this write (NOOP_SYNC), per
   *  `endpoints.create`; the form treats it as "unavailable here". */
  "endpoints.load": (
    endpointId: string,
    gatewayAlias: string,
    request: StudioLoadRequest,
  ) => Promise<StudioLoadStatus | undefined>;
  "endpoints.unload": (endpointId: string, gatewayAlias: string) => Promise<void>;
  "endpoints.loadProgress": (
    endpointId: string,
    gatewayAlias: string,
  ) => Promise<StudioLoadStatus | undefined>;
  "draft.runGate": () => Promise<void>;
  "task.runGate": () => Promise<void>;
  "ui.openDraft": (draftId: string) => void;
  "ui.openTrial": (trialId: string) => void;
  "ui.openCriterion": (criterionId: string) => void;
  /** Open a guide, and one of its blocks, beside the page. */
  "ui.openGuide": (slug: string, blockId?: string) => void;
}

export type ActionKey = keyof ActionMap;

/** What a host supplies. Anything omitted is treated as unavailable. */
export type ActionEnvelope = { readonly [A in ActionKey]?: ActionMap[A] };

/** What a module receives: its declared writes, all present (possibly no-op). */
export type ActionsFor<A extends ActionKey> = { readonly [P in A]: ActionMap[P] };

/** Placeholder async mutation supplied when a host omits a write or denies capability. */
export const NOOP_ASYNC = async () => {};

/** Placeholder sync intent supplied when a host omits a navigation action. */
export const NOOP_SYNC = () => {};

/** Return whether a projected action is a real handler rather than a host no-op. */
export function hasWiredAction(action: unknown): boolean {
  return typeof action === "function" && action !== NOOP_ASYNC && action !== NOOP_SYNC;
}

/**
 * Which capability each action requires. `null` = always permitted.
 *
 * This lives with the action, not with the module, because the answer is a
 * property of the operation: capturing a ground-truth grade requires
 * `can_review` no matter which module offers the button. Putting it on the
 * module would let two modules disagree about the same write, which is
 * exactly the drift that made rl-studio's per-view permission checks
 * unauditable. The `Record` is exhaustive, so adding an action to `ActionMap`
 * without deciding who may call it is a type error.
 */
export const ACTION_CAPABILITY: Readonly<
  Record<ActionKey, keyof ModuleCapabilities | null>
> = {
  "task.setInstruction": "canWrite",
  "authoringDocument.setInstruction": "canWrite",
  "task.setTitle": "canWrite",
  "criteria.setWeight": "canWrite",
  "criteria.setStatement": "canWrite",
  "criteria.remove": "canWrite",
  "grade.setGroundTruth": "canReview",
  /**
   * Credentials are ungated here **on purpose**, and the reason is worth
   * stating because `null` otherwise reads as an oversight.
   *
   * `canWrite` answers "may this viewer edit the task in front of them",
   * which is a question about the task's owner. A credential has no owner but
   * the caller: the server scopes every credential operation to the
   * authenticated principal and refuses even an admin reaching for someone
   * else's, so role is not the boundary — identity is. Gating on `canWrite`
   * would make a `lab` user unable to store their own key while changing
   * nothing about what anyone can reach, which is a worse UI and the same
   * security.
   */
  "credentials.add": null,
  "credentials.revoke": null,
  "credentials.setDefault": null,
  "credentials.update": null,
  "credentials.tailnets": null,
  "credentials.checkUsage": null,
  "credentials.refreshModels": null,
  // The catalog clear is platform-wide and the server requires Admin.
  "credentials.refreshCatalog": "isAdmin",
  // Same reasoning as credentials: an endpoint has no owner but the caller.
  "endpoints.create": null,
  "endpoints.listRevoked": null,
  "endpoints.revoke": null,
  "endpoints.update": null,
  "endpoints.refresh": null,
  "endpoints.certifyJudge": null,
  "endpoints.declareQuantization": null,
  "endpoints.setSampling": null,
  "endpoints.load": null,
  "endpoints.unload": null,
  "endpoints.loadProgress": null,
  "draft.runGate": "canWrite",
  "task.runGate": "canWrite",
  "ui.openDraft": null,
  "ui.openTrial": null,
  "ui.openCriterion": null,
  "ui.openGuide": null,
};

/* ─────────────────────────────────────────────────────────────────────────
   3. Capabilities
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Capability gating is enforced twice, on purpose:
 *
 *   1. The host replaces every write callback with a no-op when `canWrite` is
 *      false. A module cannot mutate even if it tries — this is the security
 *      property, and it does not depend on module authors behaving.
 *   2. The module reads these flags to render read-only affordances. This is
 *      the UX property: a disabled button beats a button that silently does
 *      nothing.
 */
export interface ModuleCapabilities {
  readonly canWrite: boolean;
  readonly canReview: boolean;
  readonly isAdmin: boolean;
  /** Only the owner spends the owner's keys, sends People invitations or changes roles. */
  readonly isOwner: boolean;
}

/* ─────────────────────────────────────────────────────────────────────────
   4. Props
   ───────────────────────────────────────────────────────────────────────── */

export interface ModuleProps<
  TConfig,
  K extends ResourceKey = never,
  A extends ActionKey = never,
> {
  /** Stable per layout instance. Use for DOM ids and per-instance UI state. */
  readonly instanceId: string;
  readonly config: TConfig;
  readonly data: DataFor<K>;
  readonly actions: ActionsFor<A>;
  readonly capabilities: ModuleCapabilities;
}

/** A module component, as the host sees it after generics are applied. */
export type ModuleComponent<
  TConfig,
  K extends ResourceKey = never,
  A extends ActionKey = never,
> = ComponentType<ModuleProps<TConfig, K, A>>;

/* ─────────────────────────────────────────────────────────────────────────
   5. Manifest
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Everything the host knows about a module before loading a byte of it.
 *
 * `load` is a dynamic import, so a module's code — and its heavy deps, the
 * Monaco/plotly long tail SPEC §6.1 warns about — enters the bundle only when
 * a layout actually places it. This is the same manifest shape third-party
 * modules will publish against (SPEC §6.3.3), which is why `requires` and
 * `writes` are data rather than something inferred from the component.
 */
export interface ModuleManifest<
  TConfig = unknown,
  K extends ResourceKey = ResourceKey,
  A extends ActionKey = ActionKey,
> {
  readonly id: string;
  readonly name: string;
  readonly description: string;
  readonly version: string;
  /** Validates per-instance config from the layout. Must accept `{}`. */
  readonly configSchema: z.ZodType<TConfig>;
  /** Data requirements. A host missing any of these renders an error card. */
  readonly requires: readonly K[];
  /** Write surface. The host strips exactly these for read-only viewers. */
  readonly writes: readonly A[];
  readonly load: () => Promise<{ default: ModuleComponent<TConfig, K, A> }>;
}

/**
 * Identity helper that preserves literal inference for `requires`/`writes`,
 * so a module's props type is derived from its manifest rather than restated.
 */
export function defineModule<
  TConfig,
  const K extends ResourceKey,
  const A extends ActionKey,
>(manifest: ModuleManifest<TConfig, K, A>): ModuleManifest<TConfig, K, A> {
  return manifest;
}

/* ── erasure ──────────────────────────────────────────────────────────────
   The registry holds manifests of differing shapes and the host renders them
   through one code path, so the generics have to be erased somewhere. That
   somewhere is here, once, in the open. */

/** A module's props as the host sees them after projection, before the
 *  component's own generics narrow them again. */
export interface ErasedModuleProps {
  readonly instanceId: string;
  readonly config: unknown;
  readonly data: Readonly<Record<string, unknown>>;
  readonly actions: Readonly<Record<string, unknown>>;
  readonly capabilities: ModuleCapabilities;
}

export interface AnyModuleManifest {
  readonly id: string;
  readonly name: string;
  readonly description: string;
  readonly version: string;
  readonly configSchema: z.ZodType<unknown>;
  readonly requires: readonly ResourceKey[];
  readonly writes: readonly ActionKey[];
  readonly load: () => Promise<{ default: ComponentType<ErasedModuleProps> }>;
}

/**
 * Erase a manifest's generics for storage in the registry.
 *
 * This is the one unsound step in the system, and it is deliberate rather
 * than incidental: React component props are contravariant, so a component
 * declaring `data: DataFor<"task">` genuinely cannot accept the erased
 * `Record<string, unknown>` the host holds. Type-level soundness would
 * require the host to know every module's shape — which is the static
 * registry we are specifically trying not to build.
 *
 * The invariant is re-established at runtime instead, in `ModuleHost`, before
 * a component ever renders: config is parsed through `configSchema`, and data
 * is projected against `requires` with a missing key producing an error card.
 * A module whose declarations are wrong fails loudly and locally.
 */
export function erase(
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  manifest: ModuleManifest<any, any, any>,
): AnyModuleManifest {
  return manifest as unknown as AnyModuleManifest;
}

/* ─────────────────────────────────────────────────────────────────────────
   6. Layout config — composition over bespoke views (SPEC §6.3.4)
   ───────────────────────────────────────────────────────────────────────── */

/**
 * A surface is a layout: named slots, each holding module instances with
 * per-instance config. What used to be a bespoke 26k-line view is a JSON
 * object over shared modules. Schemas live in `layout.ts` (they need runtime
 * zod, and this file is deliberately type-only apart from `defineModule`).
 */
export interface ModuleInstanceConfig {
  readonly instanceId: string;
  readonly moduleId: string;
  /** Overrides the manifest name in tab/section headers. */
  readonly title?: string;
  /** Validated against the module's `configSchema` at render time. */
  readonly config: unknown;
}

export interface SlotConfig {
  readonly presentation: "stack" | "tabs";
  readonly instances: readonly ModuleInstanceConfig[];
}

export interface LayoutConfig {
  readonly id: string;
  readonly name: string;
  readonly slots: Readonly<Record<string, SlotConfig>>;
}
