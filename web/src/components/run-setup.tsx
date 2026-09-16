"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import type {
  AgentRosterEntry,
  Credential,
  LaunchOptions,
  RunTargetSelection,
} from "@/contracts";
import {
  fetchOpenRouterModelSearch,
  type JudgeSourceCatalog,
  type SandboxProvider,
} from "@/data/client";
import {
  type PlatformRunSubject,
  queryKeys,
  useAgentRoster,
  useJudgeCatalog,
  usePlatformRun,
  useVault,
} from "@/data/hooks";
import {
  judgeConfigurationRefusal,
  judgeRouteRefusal,
  selectPreferredCredential,
  startConfiguredRun,
} from "@/data/run-setup";
import {
  agentOffersAnyByokModel,
  agentOffersGatewayModel,
  agentOffersByokModel,
  agentOffersModel,
  agentOffersSelfHostedModel,
  agentUsesGatewayRoute,
  agentUsesOrderedRoute,
  gatewayModelId,
  nativeRouteLabel,
  harnessOptionLabel,
  modelDiscoveryOptions,
  agentForCredential,
  byokRouteLabel,
  platformRouteLabel,
  type ModelDiscoveryOption,
} from "@/lib/harness-routing";
import { LaunchOptionControls } from "@/components/launch-option-controls";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { carryLaunchOptions, launchOptionRefusal } from "@/lib/launch-options";

const GATE_PROBE_AGENTS = new Set(["nop", "oracle"]);
const NO_TARGET_REFUSAL = "Select at least one harness to start a run.";
const NO_LONGER_OFFERED_REFUSAL = "no longer offered";
const NO_CONFIRMED_DELISTED: ReadonlySet<string> = new Set();
const NO_CHOSEN_TARGETS: readonly RunTargetSelection[] = [];

/** Composite key for a confirmed-delisted target (ticket 169, Codex thread
 *  PRRT_kwDOT8sw5c6fmk6r) -- scoped per harness so ids never collide. */
function delistedTargetKey(harness: string, providerModelId: string): string {
  return `${harness}::${providerModelId}`;
}

function credentialsForProvider(
  credentials: readonly Credential[],
  provider: string | undefined,
): readonly Credential[] {
  return credentials.filter((credential) => credential.provider === provider);
}

function initialTarget(agent: AgentRosterEntry): RunTargetSelection | null {
  if (agent.state !== "available" || GATE_PROBE_AGENTS.has(agent.name)) return null;
  const liveModels = agent.modelCatalog.models;
  const providerModelId = liveModels
    ? agent.modelCatalog.freshness === "fresh"
      ? liveModels.find((model) => model.available)?.providerModelId
      : undefined
    : agent.modelCatalog.choices[0];
  if (liveModels && !providerModelId) return null;
  const gateway =
    agent.modelCatalog.state === "gateway_proven" ? "litellm" : undefined;
  const gatewayRouted = agentUsesGatewayRoute(agent, providerModelId, gateway);
  return {
    harness: agent.name,
    ...(providerModelId ? { providerModelId } : {}),
    ...(gatewayRouted ? { gateway: "litellm" as const } : {}),
    ...(!gatewayRouted && agent.satisfyingCredentialId
      ? { credentialId: agent.satisfyingCredentialId }
      : {}),
    ...(!gatewayRouted && agent.satisfyingCredentialSource
      ? { credentialSource: agent.satisfyingCredentialSource }
      : {}),
  };
}

function targetIsCurrent(
  roster: readonly AgentRosterEntry[],
  target: RunTargetSelection,
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): boolean {
  const rosterAgent = roster.find((candidate) => candidate.name === target.harness);
  if (!rosterAgent || rosterAgent.state !== "available") return false;
  // Validate against the catalog of the credential on the target (PR 379).
  const agent = agentForCredential(
    rosterAgent,
    target.gateway ? undefined : target.credentialId,
  );
  if (
    agentOffersAnyByokModel(agent, target.providerModelId) &&
    !agentOffersGatewayModel(agent, target.providerModelId) &&
    !agentOffersByokModel(agent, target.providerModelId, target.credentialId)
  ) {
    return false;
  }
  const gatewayRouted = agentUsesGatewayRoute(
    agent,
    target.providerModelId,
    target.gateway,
    target.credentialId,
  );
  if (
    gatewayRouted
      ? target.credentialId !== undefined &&
        !agentOffersByokModel(agent, target.providerModelId, target.credentialId)
      : nativeCredentialRefusal(agent, target, vaultCredentials) !== null
  ) {
    return false;
  }
  if (agentOffersSelfHostedModel(agent, target.providerModelId)) return true;
  if (gatewayRouted) {
    return (
      agentOffersByokModel(agent, target.providerModelId, target.credentialId) ||
      agentOffersGatewayModel(agent, target.providerModelId) ||
      gatewayModelId(agent) === target.providerModelId
    );
  }
  const liveModels = agent.modelCatalog.models;
  if (liveModels) {
    // A pick proven fresh at its own source outranks a stale embedded
    // snapshot (PR 236, Greptile P1): only the pick's own freshness gates it.
    const pickIsLiveFresh = target.modelFreshness === "fresh";
    if (
      (agent.modelCatalog.freshness !== "fresh" && !pickIsLiveFresh) ||
      !target.providerModelId
    ) {
      return false;
    }
    // Absent from this snapshot is not proof it doesn't exist (ticket 169
    // §2): only an explicit unavailable match makes a fresh pick stale.
    const model = liveModels.find(
      (candidate) => candidate.providerModelId === target.providerModelId,
    );
    if (model) return model.available;
    // A page-absent pick stays current until a live lookup confirms it
    // delisted (Codex thread PRRT_kwDOT8sw5c6fmk6r).
    return !confirmedDelisted.has(
      delistedTargetKey(target.harness, target.providerModelId),
    );
  }
  return target.providerModelId
    ? agent.modelCatalog.choices.includes(target.providerModelId)
    : agent.modelCatalog.choices.length === 0;
}

/** A native target names a credential whenever the roster has one; the vault
 *  picker may have chosen a non-default row (PR 346), so equality with the
 *  server's preferred id is not required. */
function nativeCredentialRefusal(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  vaultCredentials?: readonly Credential[],
): string | null {
  if (!target.credentialId) {
    return agent.satisfyingCredentialId
      ? "All ordered targets must use one credential."
      : null;
  }
  if (vaultCredentials === undefined) return null;
  const selected = vaultCredentials.find(
    (credential) => credential.id === target.credentialId,
  );
  if (!selected) {
    return "The selected credential is no longer available.";
  }
  if (!selected.usable) {
    return selected.unusableReason ?? "The selected credential is no longer usable.";
  }
  if (
    selected.provider !== agent.credentialProvider ||
    !agent.credentialKinds.includes(selected.kind)
  ) {
    return `The selected credential cannot run ${agent.name}.`;
  }
  if (
    agent.credentialChoices?.length &&
    !agent.credentialChoices.some(
      (choice) => choice.credentialId === target.credentialId,
    )
  ) {
    // Past the roster's cap there is no credential-scoped catalog to validate
    // against (CodeRabbit, PR 379).
    return `The selected credential is not offered for ${agent.name}; mark it default in Settings.`;
  }
  return null;
}

export function selectAvailableTargets(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): readonly RunTargetSelection[] {
  if (chosenTargets.length === 0) {
    let fallback: RunTargetSelection | null = null;
    for (const agent of roster) {
      const target = initialTarget(agent);
      if (!target) continue;
      if (agent.modelCatalog.models) return [target];
      fallback ??= target;
    }
    return fallback ? [fallback] : [];
  }
  const credentials = new Set(
    chosenTargets.map((target) => target.credentialId ?? ""),
  );
  if (credentials.size !== 1) return [];
  if (
    chosenTargets.length > 1 &&
    chosenTargets.some(
      (target) =>
        !agentUsesOrderedRoute(
          roster.find((agent) => agent.name === target.harness),
          target,
        ),
    )
  ) {
    return [];
  }
  return chosenTargets.every((target) =>
    targetIsCurrent(roster, target, confirmedDelisted, vaultCredentials),
  )
    ? chosenTargets
    : [];
}

export function resolveRunTargets(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[] | null,
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): readonly RunTargetSelection[] {
  if (chosenTargets === null || chosenTargets.length === 0) return [];
  return selectAvailableTargets(
    roster,
    chosenTargets,
    confirmedDelisted,
    vaultCredentials,
  );
}

export function resolveRunTargetRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[] | null,
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): string | null {
  if (chosenTargets === null) return null;
  if (chosenTargets.length === 0) return NO_TARGET_REFUSAL;
  return runTargetRefusal(
    roster,
    chosenTargets,
    confirmedDelisted,
    vaultCredentials,
  );
}

/** A repick of the same agent (another credential, the same or a new model)
 *  keeps its options the way `AgentSelector` does; a new agent starts clean. */
export function carryOptionsIntoPick(
  agent: AgentRosterEntry,
  previous: RunTargetSelection | null,
  next: RunTargetSelection,
): RunTargetSelection {
  if (!previous || previous.harness !== next.harness) return next;
  return carryLaunchOptions(agent, previous, next);
}

export function runTargetRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): string | null {
  if (chosenTargets.length === 0) return null;
  if (
    chosenTargets.length > 1 &&
    chosenTargets.some((target) => Object.keys(target.options ?? {}).length > 0)
  ) {
    return "Launch options apply to a single target.";
  }
  const credentials = new Set(
    chosenTargets.map((target) => target.credentialId ?? ""),
  );
  if (credentials.size !== 1) {
    return "All ordered targets must use one credential.";
  }
  if (
    chosenTargets.length > 1 &&
    chosenTargets.some((target) => {
      const agent = roster.find((entry) => entry.name === target.harness);
      return (
        !agentUsesOrderedRoute(agent, target)
      );
    })
  ) {
    return "Ordered multi-harness runs require live server models.";
  }
  const gatewayTargets = chosenTargets.filter((target) =>
    agentUsesGatewayRoute(
      roster.find((entry) => entry.name === target.harness),
      target.providerModelId,
      target.gateway,
      target.credentialId,
    ),
  );
  if (gatewayTargets.length > 0 && gatewayTargets.length !== chosenTargets.length) {
    return "A run cannot mix platform-gateway and BYO credential routes.";
  }
  if (
    gatewayTargets.length > 1 &&
    new Set(gatewayTargets.map((target) => target.providerModelId)).size !== 1
  ) {
    return "Platform-gateway targets must use one exact model.";
  }
  for (const target of chosenTargets) {
    const rosterAgent = roster.find((candidate) => candidate.name === target.harness);
    if (!rosterAgent) return "The selected harness is no longer in the server roster.";
    if (rosterAgent.state !== "available") return rosterAgent.reason ?? "unavailable";
    const agent = agentForCredential(
      rosterAgent,
      target.gateway ? undefined : target.credentialId,
    );
    if (agent.credentialChoiceRequired && !target.gateway && !target.credentialId) {
      return `Choose a credential for ${agent.name}.`;
    }
    if (
      agentOffersAnyByokModel(agent, target.providerModelId) &&
      !agentOffersGatewayModel(agent, target.providerModelId) &&
      !agentOffersByokModel(agent, target.providerModelId, target.credentialId)
    ) {
      return "Select a CheaperInference credential for this model.";
    }
    const gatewayRouted = agentUsesGatewayRoute(
      agent,
      target.providerModelId,
      target.gateway,
      target.credentialId,
    );
    const credentialRefusal = gatewayRouted
      ? target.credentialId !== undefined
        ? agentOffersByokModel(
            agent,
            target.providerModelId,
            target.credentialId,
          )
          ? null
          : "All ordered targets must use one credential."
        : null
      : nativeCredentialRefusal(agent, target, vaultCredentials);
    if (credentialRefusal) {
      return credentialRefusal;
    }
    const optionRefusal = launchOptionRefusal(
      agent,
      target,
      agent.modelCatalog.models?.find(
        (candidate) => candidate.providerModelId === target.providerModelId,
      ),
      gatewayRouted,
    );
    if (optionRefusal) return optionRefusal;
    if (agentOffersSelfHostedModel(agent, target.providerModelId)) continue;
    if (gatewayRouted) continue;
    if (agent.modelCatalog.models) {
      // A pick proven fresh at its own source outranks a stale embedded
      // snapshot (PR 236, Greptile P1): skip the snapshot-wide freshness gate.
      const pickIsLiveFresh = target.modelFreshness === "fresh";
      if (agent.modelCatalog.freshness !== "fresh" && !pickIsLiveFresh) {
        return agent.modelCatalog.reason ?? "unavailable";
      }
      if (
        !pickIsLiveFresh &&
        !agent.modelCatalog.models.some((candidate) => candidate.available)
      ) {
        return (
          agent.modelCatalog.models[0]?.availabilityReason ??
          "No models are currently available for this harness."
        );
      }
      if (!target.providerModelId) return "Pick a model to start the run.";
      const model = agent.modelCatalog.models.find(
        (candidate) => candidate.providerModelId === target.providerModelId,
      );
      if (model) {
        // Only an explicit unavailable match refuses a fresh-catalog pick
        // (ticket 169 §2) -- absence alone is handled below.
        if (!model.available) return model.availabilityReason ?? "unavailable";
      } else if (
        confirmedDelisted.has(
          delistedTargetKey(target.harness, target.providerModelId),
        )
      ) {
        // A live lookup confirmed this id no longer exists upstream (Codex
        // thread PRRT_kwDOT8sw5c6fmk6r) -- page-absence alone stayed silent.
        return NO_LONGER_OFFERED_REFUSAL;
      }
    } else if (!target.providerModelId) {
      if (agent.modelCatalog.choices.length > 0) {
        return "Pick a model to start the run.";
      }
    } else if (!agent.modelCatalog.choices.includes(target.providerModelId)) {
      return "The selected model is no longer in the server roster.";
    }
  }
  return null;
}

/** Confirms an absent pick still exists upstream, one live lookup per id
 *  per roster refresh (Codex thread PRRT_kwDOT8sw5c6fmk6r); never blocks. */
export function useDelistedTargetConfirmation(
  devUserId: string,
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
): ReadonlySet<string> {
  const [confirmedDelisted, setConfirmedDelisted] =
    useState<ReadonlySet<string>>(NO_CONFIRMED_DELISTED);
  const checkedRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    // A roster refresh invalidates prior dedupe: a delisted model can come
    // back, and a fresh one can vanish.
    checkedRef.current = new Set();
  }, [roster]);

  useEffect(() => {
    let cancelled = false;
    for (const target of chosenTargets) {
      if (!target.providerModelId) continue;
      const agent = roster.find((candidate) => candidate.name === target.harness);
      if (!agent || agent.credentialProvider !== "openrouter") continue;
      const liveModels = agent.modelCatalog.models;
      if (!liveModels) continue;
      const present = liveModels.some(
        (candidate) => candidate.providerModelId === target.providerModelId,
      );
      if (present) continue;
      const key = delistedTargetKey(target.harness, target.providerModelId);
      if (checkedRef.current.has(key)) continue;
      checkedRef.current.add(key);
      fetchOpenRouterModelSearch({
        q: target.providerModelId,
        limit: 1,
      })
        .then((result) => {
          if (cancelled) return;
          const stillOffered = result.items.some(
            (item) => item.providerModelId === target.providerModelId,
          );
          // A restored model clears its delisting (PR 236, Greptile P1).
          setConfirmedDelisted((current) => {
            if (current.has(key) === !stillOffered) return current;
            const next = new Set(current);
            if (stillOffered) next.delete(key);
            else next.add(key);
            return next;
          });
        })
        .catch(() => {
          // Network failure proves nothing -- keep the permissive default.
        });
    }
    return () => {
      cancelled = true;
    };
  }, [devUserId, roster, chosenTargets]);

  return confirmedDelisted;
}

export function useRunSetupController(
  subject: PlatformRunSubject,
  devUserId: string,
  initialJobId?: string,
) {
  const [chosenTargets, setChosenTargets] = useState<
    readonly RunTargetSelection[] | null
  >(null);
  const [sandboxProvider, setSandboxProvider] =
    useState<SandboxProvider>("docker");
  const [sandboxDiskGb, setSandboxDiskGb] = useState<number | undefined>();
  const judge = useJudgeSetup(devUserId);
  const {
    judgeSources,
    vaultCredentials,
    judgeBackend,
    judgeModel,
    judgeEffort,
    judgeCredentialId,
    judgeCatalogRefusal,
  } = judge;
  // Undefined until GET /credentials has answered: an unloaded vault must
  // never read as an empty one, which would refuse every native credential.
  // Cached rows survive a later refetch error; only a vault that never
  // answered is no snapshot (Codex, PR 346).
  const credentialSnapshot = vaultCredentials;
  const run = usePlatformRun(subject, devUserId, initialJobId);
  const agents = useAgentRoster(devUserId);
  const roster = useMemo(() => agents.data ?? [], [agents.data]);
  const confirmedDelisted = useDelistedTargetConfirmation(
    devUserId,
    roster,
    chosenTargets ?? NO_CHOSEN_TARGETS,
  );
  const selectedTargets = useMemo(
    () =>
      resolveRunTargets(
        roster,
        chosenTargets,
        confirmedDelisted,
        credentialSnapshot,
      ),
    [chosenTargets, roster, confirmedDelisted, credentialSnapshot],
  );
  const targetRefusal = useMemo(
    () =>
      resolveRunTargetRefusal(
        roster,
        chosenTargets,
        confirmedDelisted,
        credentialSnapshot,
      ) ??
      judgeCatalogRefusal ??
      judgeConfigurationRefusal(
        judgeSources,
        judgeBackend,
        judgeModel,
        judgeEffort,
        judgeCredentialId,
      ) ??
      judgeRouteRefusal(judgeSources, judgeBackend, roster, selectedTargets),
    [
      chosenTargets,
      confirmedDelisted,
      credentialSnapshot,
      selectedTargets,
      judgeBackend,
      judgeCatalogRefusal,
      judgeCredentialId,
      judgeEffort,
      judgeModel,
      judgeSources,
      roster,
    ],
  );
  const pickAgent = useCallback(
    (
      name: string,
      providerModelId?: string,
      gateway?: "litellm",
      credentialId?: string,
    ) => {
      const entry = roster.find((candidate) => candidate.name === name);
      if (!entry) return setChosenTargets([]);
      // A native credential pick scopes the agent to that choice's catalog
      // (PR 379); a gateway pick leaves the agent-level view in place.
      const agent = agentForCredential(
        entry,
        gateway === "litellm" ? undefined : credentialId,
      );
      const gatewayRouted = agentUsesGatewayRoute(
        agent,
        providerModelId,
        gateway,
        credentialId,
      );
      const built: RunTargetSelection = {
          harness: agent.name,
          providerModelId:
            providerModelId &&
            agentOffersModel(agent, providerModelId, gateway, credentialId)
              ? providerModelId
              : undefined,
          ...(gatewayRouted ? { gateway: "litellm" as const } : {}),
          ...(gatewayRouted && credentialId ? { credentialId } : {}),
          ...(gatewayRouted && credentialId
            ? { credentialSource: "byo_api_key" as const }
            : {}),
          ...(!gatewayRouted && gateway !== "litellm" && agent.satisfyingCredentialId
            ? { credentialId: agent.satisfyingCredentialId }
            : {}),
          ...(!gatewayRouted &&
          gateway !== "litellm" &&
          agent.satisfyingCredentialSource
            ? { credentialSource: agent.satisfyingCredentialSource }
            : {}),
      };
      setChosenTargets((current) => [
        carryOptionsIntoPick(agent, (current ?? selectedTargets)[0] ?? null, built),
      ]);
    },
    [roster, selectedTargets],
  );
  const pickModel = useCallback(
    (
      providerModelId: string,
      gateway?: "litellm",
      credentialId?: string,
    ) =>
      setChosenTargets((current) =>
        (current ?? selectedTargets).map((target, index) => {
          if (index !== 0) return target;
          const entry = roster.find(
            (candidate) => candidate.name === target.harness,
          );
          if (!entry) return target;
          const nativePick = gateway === "litellm" ? undefined : credentialId;
          const agent = agentForCredential(
            entry,
            nativePick ?? (gateway === "litellm" ? undefined : target.credentialId),
          );
          const gatewayRouted = agentUsesGatewayRoute(
            agent,
            providerModelId,
            gateway,
            credentialId,
          );
          const nativeCredentialId =
            gateway === "litellm"
              ? undefined
              : (nativePick ?? target.credentialId ?? agent.satisfyingCredentialId);
          const credentialSource =
            gateway === "litellm"
              ? undefined
              : nativePick
                ? agent.satisfyingCredentialSource
                : (target.credentialSource ?? agent.satisfyingCredentialSource);
          return carryLaunchOptions(agent, target, {
            harness: target.harness,
            providerModelId,
            ...(gatewayRouted ? { gateway: "litellm" as const } : {}),
            ...(gatewayRouted && credentialId ? { credentialId } : {}),
            ...(gatewayRouted && credentialId
              ? { credentialSource: "byo_api_key" as const }
              : {}),
            ...(!gatewayRouted && nativeCredentialId
              ? { credentialId: nativeCredentialId }
              : {}),
            ...(!gatewayRouted && credentialSource ? { credentialSource } : {}),
          });
        }),
      ),
    [roster, selectedTargets],
  );
  const pickOptions = useCallback(
    (options: LaunchOptions | undefined) =>
      setChosenTargets((current) =>
        (current ?? selectedTargets).map((target, index) => {
          if (index !== 0) return target;
          const { options: previous, ...rest } = target;
          void previous;
          return options && Object.keys(options).length > 0
            ? { ...rest, options }
            : rest;
        }),
      ),
    [selectedTargets],
  );
  const start = useCallback(() => {
    const request = startConfiguredRun({
      roster,
      selectedTargets,
      judgeSources,
      judgeBackend,
      judgeModel,
      judgeEffort,
      judgeCredentialId,
      judgeCatalogRefusal,
      sandboxProvider,
      sandboxDiskGb,
      start: run.start,
    });
    void request?.catch(() => undefined);
  }, [
    judgeBackend,
    judgeCatalogRefusal,
    judgeCredentialId,
    judgeEffort,
    judgeModel,
    judgeSources,
    roster,
    run.start,
    sandboxDiskGb,
    sandboxProvider,
    selectedTargets,
  ]);

  return {
    run,
    roster,
    ...judge,
    chosenTargets,
    selectedTargets,
    targetRefusal,
    sandboxProvider,
    setSandboxProvider,
    sandboxDiskGb,
    setSandboxDiskGb,
    pickAgent,
    pickModel,
    pickOptions,
    start,
  };
}

export function useJudgeSetup(devUserId: string) {
  const queryClient = useQueryClient();
  const [judgeBackend, setJudgeBackend] = useState("");
  const [judgeModel, setJudgeModel] = useState("");
  const [judgeEffort, setJudgeEffort] = useState("");
  const [judgeCredentialChoice, setJudgeCredentialChoice] = useState<
    string | null
  >(null);
  const vault = useVault(devUserId);
  const judgeCatalog = useJudgeCatalog(devUserId);
  const judgeSources = useMemo(
    () => judgeCatalog.data ?? [],
    [judgeCatalog.data],
  );
  const judgeChoices = useMemo(
    () => vault.resources.credentials ?? [],
    [vault.resources.credentials],
  );
  const providerByJudge = useMemo(
    () =>
      new Map(judgeSources.map((source) => [source.id, source.credentialProvider])),
    [judgeSources],
  );
  const providerJudgeCredentials = useMemo(
    () =>
      credentialsForProvider(judgeChoices, providerByJudge.get(judgeBackend)),
    [judgeBackend, judgeChoices, providerByJudge],
  );
  const usableJudgeCredentials = useMemo(
    () => providerJudgeCredentials.filter((credential) => credential.usable),
    [providerJudgeCredentials],
  );
  const judgeCredentialId =
    judgeCredentialChoice === null
      ? (selectPreferredCredential(usableJudgeCredentials)?.id ?? "")
      : usableJudgeCredentials.some(
            (credential) => credential.id === judgeCredentialChoice,
          )
        ? judgeCredentialChoice
        : "";
  const setJudgeCredentialId = useCallback((credentialId: string) => {
    setJudgeCredentialChoice(credentialId);
  }, []);
  const pickJudgeBackend = useCallback(
    (backend: string) => {
      setJudgeBackend(backend);
      setJudgeModel("");
      setJudgeEffort("");
      const matches = credentialsForProvider(
        judgeChoices,
        providerByJudge.get(backend),
      ).filter((credential) => credential.usable);
      setJudgeCredentialChoice(selectPreferredCredential(matches)?.id ?? null);
    },
    [judgeChoices, providerByJudge],
  );
  const pickJudgeModel = useCallback((model: string) => {
    setJudgeModel(model);
    setJudgeEffort("");
  }, []);
  const retryJudgeCredentials = useCallback(
    () =>
      queryClient.refetchQueries({
        queryKey: queryKeys.credentials(devUserId),
        exact: true,
      }),
    [devUserId, queryClient],
  );
  const retryJudgeCatalog = useCallback(
    () =>
      queryClient.refetchQueries({
        queryKey: queryKeys.judgeCatalog(devUserId),
        exact: true,
      }),
    [devUserId, queryClient],
  );
  const judgeCatalogLoading =
    judgeCatalog.data === undefined && judgeCatalog.isFetching;
  const judgeCatalogError =
    judgeCatalog.data === undefined ? judgeCatalog.error : null;
  const judgeCatalogRefusal = judgeCatalogLoading
    ? "Wait for the judge catalog to load."
    : judgeCatalogError
      ? "Retry the judge catalog before launching."
      : null;

  return {
    judgeChoices,
    vaultCredentials: vault.resources.credentials,
    judgeSources,
    judgeCatalogLoading,
    judgeCatalogError,
    judgeCatalogRefusal,
    retryJudgeCatalog,
    judgeBackend,
    pickJudgeBackend,
    judgeModel,
    pickJudgeModel,
    judgeEffort,
    setJudgeEffort,
    judgeCredentialId,
    setJudgeCredentialId,
    judgeCredentialsLoading: vault.isLoading,
    judgeCredentialsError: vault.error,
    retryJudgeCredentials,
  };
}

export function JudgeControls({
  judgeCredentialId,
  onPickJudgeCredential,
  judgeBackend,
  onPickJudgeBackend,
  judgeModel,
  onPickJudgeModel,
  judgeEffort,
  onPickJudgeEffort,
  judgeChoices,
  judgeSources,
  judgeCatalogLoading = false,
  judgeCatalogError = null,
  onRetryJudgeCatalog,
  judgeCredentialsLoading = false,
  judgeCredentialsError = null,
  onRetryJudgeCredentials,
  disabled = false,
}: {
  judgeCredentialId: string;
  onPickJudgeCredential: (id: string) => void;
  judgeBackend: string;
  onPickJudgeBackend: (backend: string) => void;
  judgeModel: string;
  onPickJudgeModel: (model: string) => void;
  judgeEffort: string;
  onPickJudgeEffort: (effort: string) => void;
  judgeChoices: readonly Credential[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeCatalogLoading?: boolean;
  judgeCatalogError?: Error | null;
  onRetryJudgeCatalog?: () => void;
  judgeCredentialsLoading?: boolean;
  judgeCredentialsError?: Error | null;
  onRetryJudgeCredentials?: () => void;
  disabled?: boolean;
}) {
  const judgeSource = judgeSources.find((source) => source.id === judgeBackend);
  const judgeModelChoices = judgeSource?.models ?? [];
  const selectedJudgeModel = judgeModelChoices.find(
    (model) => model.slug === judgeModel,
  );
  const judgeCredentialChoices = credentialsForProvider(
    judgeChoices,
    judgeSource?.credentialProvider,
  );
  const soleJudgeCredential = judgeCredentialChoices[0];
  const soleUsableCredentialIsSelected =
    judgeCredentialChoices.length === 1 &&
    soleJudgeCredential?.usable &&
    soleJudgeCredential.id === judgeCredentialId;
  const showJudgeCredentialSelector =
    judgeCredentialChoices.length > 0 && !soleUsableCredentialIsSelected;

  return (
    <fieldset className="contents" aria-label="Judge configuration" disabled={disabled}>
      <label className="grid gap-1 font-mono text-[10.5px] text-faint">
        judge
        <select
          className="input"
          disabled={judgeCatalogLoading || Boolean(judgeCatalogError)}
          value={judgeBackend}
          onChange={(event) => onPickJudgeBackend(event.target.value)}
        >
          <option value="">none — judge-graded runs finish unscored</option>
          {judgeSources.map((source) => (
            <option
              key={source.id}
              value={source.id}
              disabled={Boolean(source.disabledReason)}
              title={source.disabledReason}
            >
              {source.label}
              {source.disabledReason ? ` — ${source.disabledReason}` : ""}
            </option>
          ))}
        </select>
      </label>
      {judgeCatalogLoading ? (
        <span className="font-mono text-[10px] text-faint">
          loading judge catalog…
        </span>
      ) : null}
      {!judgeCatalogLoading && judgeCatalogError ? (
        <div className="flex items-center gap-2">
          <span role="alert" className="font-mono text-[10px] text-err">
            Failed to load judge catalog: {judgeCatalogError.message}
          </span>
          {onRetryJudgeCatalog ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onRetryJudgeCatalog}
            >
              Retry judge catalog
            </Button>
          ) : null}
        </div>
      ) : null}
      {judgeBackend ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          judge model
          <select
            className="input"
            value={judgeModel}
            onChange={(event) => onPickJudgeModel(event.target.value)}
          >
            {judgeSource?.judgeSelector === "provider_route" ? (
              <option value="">choose a judge model…</option>
            ) : (
              <option value="">{judgeBackend} CLI default model</option>
            )}
            {judgeModelChoices.map((model) => (
              <option key={model.slug} value={model.slug}>
                {model.slug}
                {judgeBackend === "agy" && model.efforts.length
                  ? ` (effort ${model.efforts[0]})`
                  : ""}
              </option>
            ))}
          </select>
          {judgeSource?.state === "live" && judgeSource.credentialRequired ? (
            <span className="text-[10px] text-faint">live from the account catalog</span>
          ) : null}
          {judgeSource?.state === "live" && !judgeSource.credentialRequired ? (
            <span className="text-[10px] text-faint">
              certified models from your servers, via the platform gateway
            </span>
          ) : null}
          {judgeSource?.state === "unavailable" ? (
            <span className="text-[10px] text-warn">
              catalog unavailable{judgeSource.reason ? ` — ${judgeSource.reason}` : ""}
            </span>
          ) : null}
        </label>
      ) : null}
      {judgeBackend === "codex" &&
      judgeModel &&
      selectedJudgeModel?.efforts.length ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          judge effort
          <select
            className="input"
            value={judgeEffort}
            onChange={(event) => onPickJudgeEffort(event.target.value)}
          >
            <option value="">
              model default: {selectedJudgeModel.defaultEffort ?? "provider default"}
            </option>
            {selectedJudgeModel.efforts.map((effort) => (
              <option key={effort} value={effort}>
                {effort}
              </option>
            ))}
          </select>
        </label>
      ) : null}
      {judgeBackend && showJudgeCredentialSelector ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          judge credential
          <select
            className="input"
            value={judgeCredentialId}
            onChange={(event) => onPickJudgeCredential(event.target.value)}
          >
            <option value="">choose a judge credential…</option>
            {judgeCredentialChoices.map((credential) => (
              <option
                key={credential.id}
                value={credential.id}
                disabled={!credential.usable}
                title={credential.usable ? undefined : credential.unusableReason}
              >
                {credential.label} ({credential.provider})
                {credential.usable
                  ? ""
                  : ` — ${credential.unusableReason ?? credential.health}`}
              </option>
            ))}
          </select>
        </label>
      ) : null}
      {judgeBackend && soleUsableCredentialIsSelected ? (
        <span className="font-mono text-[10px] text-faint">
          judge credential: {soleJudgeCredential.label} ({soleJudgeCredential.provider})
        </span>
      ) : null}
      {judgeBackend && judgeCredentialsLoading ? (
        <span className="font-mono text-[10px] text-faint">
          loading judge credentials…
        </span>
      ) : null}
      {judgeBackend && !judgeCredentialsLoading && judgeCredentialsError ? (
        <div className="flex items-center gap-2">
          <span role="alert" className="font-mono text-[10px] text-err">
            Failed to load judge credentials: {judgeCredentialsError.message}
          </span>
          {onRetryJudgeCredentials ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onRetryJudgeCredentials}
            >
              Retry judge credentials
            </Button>
          ) : null}
        </div>
      ) : null}
      {judgeBackend &&
      judgeSource?.credentialRequired !== false &&
      !judgeCredentialsLoading &&
      !judgeCredentialsError &&
      judgeCredentialChoices.length === 0 ? (
        <span className="font-mono text-[10px] text-warn">
          no {judgeSource?.credentialProvider ?? judgeBackend} credential in the vault —
          register one in settings
        </span>
      ) : null}
    </fieldset>
  );
}

/** What the run-on select needs from a registry lane (the API's lane record shape). */
/** Boot disk bounds the API enforces (`SandboxSelection.disk_gb`, ticket 415). */
export const BOOT_DISK_GB = { min: 30, max: 2000 } as const;

export function bootDiskRefusal(diskGb: number | undefined): string | null {
  if (diskGb === undefined) return null;
  return diskGb >= BOOT_DISK_GB.min && diskGb <= BOOT_DISK_GB.max
    ? null
    : `Boot disk must be ${BOOT_DISK_GB.min} to ${BOOT_DISK_GB.max} GB.`;
}

export interface ExecutionLaneOption {
  readonly provider: string;
  readonly description: string;
  readonly ready: boolean;
  readonly reason?: string | null;
  /** True when the lane boots a VM disk a launch may size (415). */
  readonly sizesBootDisk?: boolean;
}

/** How a discovery option lands on an agent: a BYO gateway route funds LiteLLM
 *  (a sole route binds its credential), otherwise the agent-level catalog, and
 *  last a native credential choice whose scoped catalog offers it (PR 379). */
function bindDiscoveryOption(
  agent: AgentRosterEntry | undefined,
  model: string,
  option: ModelDiscoveryOption | undefined,
  currentCredentialId?: string,
): { offered: boolean; gateway?: "litellm"; credentialId?: string } {
  if (!agent || !model) return { offered: false };
  const byok = (option?.byokCredentialIds ?? []).filter((credentialId) =>
    agentOffersByokModel(agent, model, credentialId),
  );
  if (byok.length > 0) {
    return {
      offered: true,
      gateway: "litellm",
      ...(byok.length === 1 ? { credentialId: byok[0] } : {}),
    };
  }
  if (agentOffersModel(agent, model)) return { offered: true };
  const native = (option?.nativeCredentialIds ?? []).filter((credentialId) =>
    agentOffersModel(agentForCredential(agent, credentialId), model),
  );
  if (native.length === 0) return { offered: false };
  const credentialId =
    currentCredentialId && native.includes(currentCredentialId)
      ? currentCredentialId
      : native.length === 1
        ? native[0]
        : undefined;
  return { offered: true, ...(credentialId ? { credentialId } : {}) };
}

function credentialChoiceLabel(
  agent: AgentRosterEntry,
  choice: NonNullable<AgentRosterEntry["credentialChoices"]>[number],
): string {
  const provider = agent.credentialProvider
    ? `${providerLabel(agent.credentialProvider)} `
    : "";
  return `${choice.label} — ${provider}${KIND_LABEL[choice.kind]}`;
}

export function EmptyRun({
  agents,
  target,
  onPickAgent,
  onPickModel,
  onPickOptions,
  sandboxProvider,
  onPickSandbox,
  sandboxDiskGb,
  onPickSandboxDiskGb,
  lanes,
  lanesLoading,
  lanesError,
  judgeCredentialId,
  onPickJudgeCredential,
  judgeBackend,
  onPickJudgeBackend,
  judgeModel,
  onPickJudgeModel,
  judgeEffort,
  onPickJudgeEffort,
  judgeChoices,
  judgeSources,
  judgeCatalogLoading,
  judgeCatalogError,
  onRetryJudgeCatalog,
  judgeCredentialsLoading,
  judgeCredentialsError,
  onRetryJudgeCredentials,
  onRun,
  disabled,
  status,
  jobError,
  unavailableReason,
}: {
  agents: readonly AgentRosterEntry[];
  target: RunTargetSelection | null;
  onPickAgent: (
    name: string,
    providerModelId?: string,
    gateway?: "litellm",
    credentialId?: string,
  ) => void;
  onPickModel: (
    providerModelId: string,
    gateway?: "litellm",
    credentialId?: string,
  ) => void;
  /** Launch options for the first target; absent hides the controls. */
  onPickOptions?: (options: LaunchOptions | undefined) => void;
  sandboxProvider: SandboxProvider;
  onPickSandbox: (provider: SandboxProvider) => void;
  /** GCP Batch boot disk (GB); the input shows only with a handler (415). */
  sandboxDiskGb?: number;
  onPickSandboxDiskGb?: (gb: number | undefined) => void;
  /** The server's lane registry; the select offers exactly these. */
  lanes: readonly ExecutionLaneOption[];
  /** True while the readiness query is still in flight -- `lanes` reads
   *  empty then too, and that must not read as "no unready lanes". */
  lanesLoading?: boolean;
  lanesError?: Error | null;
  judgeCredentialId: string;
  onPickJudgeCredential: (id: string) => void;
  judgeBackend: string;
  onPickJudgeBackend: (backend: string) => void;
  judgeModel: string;
  onPickJudgeModel: (model: string) => void;
  judgeEffort: string;
  onPickJudgeEffort: (effort: string) => void;
  judgeChoices: readonly Credential[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeCatalogLoading?: boolean;
  judgeCatalogError?: Error | null;
  onRetryJudgeCatalog?: () => void;
  judgeCredentialsLoading?: boolean;
  judgeCredentialsError?: Error | null;
  onRetryJudgeCredentials?: () => void;
  onRun: () => void;
  disabled: boolean;
  status?: string;
  jobError?: string | null;
  unavailableReason?: string | null;
}) {
  const [pendingModel, setPendingModel] = useState("");
  const running = status === "pending" || status === "running";
  const selectedAgent = agents.find((agent) => agent.name === target?.harness);
  const selectedGatewayModel = gatewayModelId(selectedAgent);
  const selectedModel = target?.providerModelId ?? pendingModel;
  const optionAgent = selectedAgent
    ? agentForCredential(
        selectedAgent,
        target?.gateway ? undefined : target?.credentialId,
      )
    : undefined;
  const optionModel = optionAgent?.modelCatalog.models?.find(
    (candidate) => candidate.providerModelId === target?.providerModelId,
  );
  const selectedByokRoutes = (selectedAgent?.modelRoutes ?? []).filter(
    (route) =>
      Boolean(
        route.fundingRoute === "byo_api_key" &&
          route.credentialId &&
          agentOffersByokModel(
            selectedAgent,
            selectedModel,
            route.credentialId,
          ),
      ),
  );
  const selectedPlatformAvailable = agentOffersGatewayModel(
    selectedAgent,
    selectedModel,
  );
  const modelChoices = modelDiscoveryOptions(agents);

  const selectedLane = lanes.find((lane) => lane.provider === sandboxProvider);
  // Missing readiness (pending or failed query) must block Run, not read as
  // ready -- an empty `lanes` list is indistinguishable from "all unready".
  const lanesUnknown = Boolean(lanesLoading) || Boolean(lanesError) || lanes.length === 0;
  // A failed refetch must block Run even if a cached lane still reads ready
  // (229d): `lanesUnknown` alone was computed but never gated the button.
  const selectedLaneBlocked = lanesUnknown || !(selectedLane?.ready ?? false);
  const diskRefusal = selectedLane?.sizesBootDisk
    ? bootDiskRefusal(sandboxDiskGb)
    : null;
  const selectedLaneReason = selectedLaneBlocked
    ? (selectedLane?.reason ??
      (lanesError
        ? lanesError.message || "Execution lane readiness failed to load."
        : lanesUnknown
          ? "Checking execution lane readiness…"
          : "Selected execution lane is unavailable."))
    : null;

  return (
    <div className="grid flex-1 place-content-center justify-items-center gap-3 p-10 text-center text-faint">
      <div className="text-[26px] opacity-35">◈</div>
      <h3 className="text-sm font-medium text-muted">
        {running ? "Run in progress" : "Set up a run"}
      </h3>
      {!running && status === "failed" ? (
        <p className="max-w-[340px] font-mono text-[10.5px] text-err">
          last run failed{jobError ? `: ${jobError}` : ""}
        </p>
      ) : null}
      {running ? (
        <p className="max-w-[270px] text-[12.5px] leading-relaxed">
          Harbor is running this task. Its trial will open when ingestion
          finishes.
        </p>
      ) : (
        <div className="grid w-[340px] gap-2 text-left">
          {modelChoices.length > 0 ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              model
              <select
                className="input"
                value={selectedModel}
                onChange={(event) => {
                  const model = event.target.value;
                  const option = modelChoices.find(
                    (candidate) => candidate.id === model,
                  );
                  const binding = bindDiscoveryOption(
                    selectedAgent,
                    model,
                    option,
                    target?.gateway ? undefined : target?.credentialId,
                  );
                  setPendingModel(model);
                  if (!binding.offered) {
                    onPickAgent("");
                  } else if (binding.gateway) {
                    onPickModel(model, "litellm", binding.credentialId);
                  } else if (binding.credentialId) {
                    onPickModel(model, undefined, binding.credentialId);
                  } else {
                    onPickModel(model);
                  }
                }}
              >
                <option value="">choose a model…</option>
                {modelChoices
                  .filter((model) => !model.group)
                  .map((model) => (
                    <option
                      key={model.id}
                      value={model.id}
                      disabled={!model.available}
                    >
                      {model.available
                        ? model.id
                        : `${model.id} — ${model.reason ?? "unavailable"}`}
                    </option>
                  ))}
                {modelChoices.some((model) => model.group === "self-hosted") ? (
                  <optgroup label="Self-hosted servers">
                    {modelChoices
                      .filter((model) => model.group === "self-hosted")
                      .map((model) => (
                        <option
                          key={model.id}
                          value={model.id}
                          disabled={!model.available}
                        >
                          {model.label ?? model.id} ({model.id})
                          {model.available ? "" : ` — ${model.reason ?? "unavailable"}`}
                        </option>
                      ))}
                  </optgroup>
                ) : null}
              </select>
            </label>
          ) : null}
          <label className="grid gap-1 font-mono text-[10.5px] text-faint">
            agent
            <select
              className="input"
              value={target?.harness ?? ""}
              onChange={(event) => {
                const agent = agents.find(
                  (candidate) => candidate.name === event.target.value,
                );
                const option = modelChoices.find(
                  (candidate) => candidate.id === selectedModel,
                );
                const binding = bindDiscoveryOption(agent, selectedModel, option);
                if (binding.gateway) {
                  onPickAgent(
                    event.target.value,
                    selectedModel || undefined,
                    "litellm",
                    binding.credentialId,
                  );
                } else if (binding.credentialId) {
                  onPickAgent(
                    event.target.value,
                    selectedModel || undefined,
                    undefined,
                    binding.credentialId,
                  );
                } else {
                  onPickAgent(event.target.value, selectedModel || undefined);
                }
              }}
            >
              <option value="">choose an agent…</option>
              {agents.map((agent) => {
                const baseReason = GATE_PROBE_AGENTS.has(agent.name)
                  ? "gate probe — use Run gate on the task"
                  : agent.state === "unavailable"
                    ? (agent.reason ?? "unavailable")
                    : undefined;
                const option = modelChoices.find(
                  (candidate) => candidate.id === selectedModel,
                );
                const offersSelectedModel =
                  !selectedModel ||
                  bindDiscoveryOption(agent, selectedModel, option).offered;
                const reason =
                  baseReason ??
                  (!offersSelectedModel
                    ? `${agent.name} does not offer ${selectedModel}.`
                    : undefined);
                return (
                  <option
                    key={agent.name}
                    value={agent.name}
                    disabled={Boolean(reason)}
                    title={reason}
                  >
                    {harnessOptionLabel(agent, reason)}
                  </option>
                );
              })}
            </select>
          </label>
          {selectedAgent?.credentialChoiceRequired &&
          selectedAgent.credentialChoices?.length &&
          !target?.gateway ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              credential
              <select
                className="input"
                value={target?.credentialId ?? ""}
                onChange={(event) =>
                  onPickAgent(
                    selectedAgent.name,
                    selectedModel || undefined,
                    undefined,
                    event.target.value || undefined,
                  )
                }
              >
                <option value="" disabled>
                  choose a credential…
                </option>
                {selectedAgent.credentialChoices.map((choice) => (
                  <option key={choice.credentialId} value={choice.credentialId}>
                    {credentialChoiceLabel(selectedAgent, choice)}
                  </option>
                ))}
              </select>
              {selectedAgent.credentialChoiceOverflow ? (
                <span className="text-[9px]">
                  {selectedAgent.credentialChoiceOverflow} more usable
                  credential(s) not listed; mark one default in Settings.
                </span>
              ) : null}
            </label>
          ) : null}
          {selectedAgent?.satisfyingCredentialId && selectedGatewayModel ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              route
              <select
                className="input"
                value={target?.gateway ?? "credential"}
                onChange={(event) =>
                  event.target.value === "litellm"
                    ? onPickModel(selectedGatewayModel, "litellm")
                    : onPickModel(
                        target?.providerModelId &&
                          agentOffersModel(selectedAgent, target.providerModelId)
                          ? target.providerModelId
                          : (selectedAgent.modelCatalog.choices[0] ?? ""),
                      )
                }
              >
                <option value="credential">{nativeRouteLabel(selectedAgent)}</option>
                <option value="litellm">
                  {platformRouteLabel(selectedAgent, selectedGatewayModel)}
                </option>
              </select>
            </label>
          ) : null}
          {selectedAgent && selectedModel && selectedByokRoutes.length > 0 ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              funding route
              <select
                className="input"
                value={
                  target?.credentialSource === "byo_api_key" && target.credentialId
                    ? `byok:${target.credentialId}`
                    : selectedPlatformAvailable
                      ? "platform"
                      : ""
                }
                onChange={(event) => {
                  const credentialId = event.target.value.replace(/^byok:/, "");
                  onPickModel(
                    selectedModel,
                    "litellm",
                    event.target.value === "platform" ? undefined : credentialId,
                  );
                }}
              >
                {!selectedPlatformAvailable && !target?.credentialId ? (
                  <option value="" disabled>
                    choose a credential…
                  </option>
                ) : null}
                {selectedPlatformAvailable ? (
                  <option value="platform">
                    {platformRouteLabel(selectedAgent, selectedModel)}
                  </option>
                ) : null}
                {selectedByokRoutes.map((route) => (
                  <option
                    key={route.credentialId}
                    value={`byok:${route.credentialId}`}
                  >
                    {byokRouteLabel(route)}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {optionAgent && target?.providerModelId && onPickOptions ? (
            <LaunchOptionControls
              agent={optionAgent}
              target={target}
              model={optionModel}
              variant="stacked"
              onChange={(next) => onPickOptions(next.options)}
            />
          ) : null}
          <JudgeControls
            judgeCredentialId={judgeCredentialId}
            onPickJudgeCredential={onPickJudgeCredential}
            judgeBackend={judgeBackend}
            onPickJudgeBackend={onPickJudgeBackend}
            judgeModel={judgeModel}
            onPickJudgeModel={onPickJudgeModel}
            judgeEffort={judgeEffort}
            onPickJudgeEffort={onPickJudgeEffort}
            judgeChoices={judgeChoices}
            judgeSources={judgeSources}
            judgeCatalogLoading={judgeCatalogLoading}
            judgeCatalogError={judgeCatalogError}
            onRetryJudgeCatalog={onRetryJudgeCatalog}
            judgeCredentialsLoading={judgeCredentialsLoading}
            judgeCredentialsError={judgeCredentialsError}
            onRetryJudgeCredentials={onRetryJudgeCredentials}
          />
          <label className="grid gap-1 font-mono text-[10.5px] text-faint">
            run on
            <select
              className="input"
              value={sandboxProvider}
              onChange={(event) =>
                onPickSandbox(event.target.value as SandboxProvider)
              }
            >
              {(lanes.some((lane) => lane.provider === sandboxProvider)
                ? lanes
                : [
                    {
                      provider: sandboxProvider,
                      description: sandboxProvider,
                      ready: !lanesUnknown,
                    },
                    ...lanes,
                  ]
              ).map((lane) => (
                <option key={lane.provider} value={lane.provider} disabled={!lane.ready && lane.provider !== sandboxProvider}>
                  {lane.ready ? lane.description : `${lane.description} — unavailable${lane.reason ? `: ${lane.reason}` : ""}`}
                </option>
              ))}
            </select>
          </label>
          {selectedLane?.sizesBootDisk && onPickSandboxDiskGb ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              boot disk (GB)
              <input
                className="input"
                type="number"
                min={BOOT_DISK_GB.min}
                max={BOOT_DISK_GB.max}
                step={10}
                placeholder="50"
                value={sandboxDiskGb ?? ""}
                onChange={(event) => {
                  const next = Number.parseInt(event.target.value, 10);
                  onPickSandboxDiskGb(Number.isNaN(next) ? undefined : next);
                }}
              />
            </label>
          ) : null}
          {unavailableReason ?? selectedLaneReason ?? diskRefusal ? (
            <p className="font-mono text-[10.5px] text-warn">{unavailableReason ?? selectedLaneReason ?? diskRefusal}</p>
          ) : null}
        </div>
      )}
      <Button onClick={onRun} disabled={disabled || selectedLaneBlocked || diskRefusal !== null}>
        ▸ Run
      </Button>
    </div>
  );
}
