import type {
  AgentRosterEntry,
  Credential,
  RunTargetSelection,
} from "@/contracts";
import type {
  JudgeSourceCatalog,
  PlatformJob,
  SandboxProvider,
} from "@/data/client";
import { agentUsesGatewayRoute } from "@/lib/harness-routing";

export function selectPreferredCredential(
  candidates: readonly Credential[],
): Credential | undefined {
  const defaults = candidates.filter((credential) => credential.isDefault);
  if (defaults.length === 1) return defaults[0];
  if (defaults.length === 0 && candidates.length === 1) return candidates[0];
  return undefined;
}

export function judgeEnvironment(
  backend: string,
  model: string,
  agyEffort?: string,
  codexEffort?: string,
): Record<string, string> | undefined {
  if (!backend) return undefined;
  if (backend === "openrouter") {
    return model ? { REWARDKIT_JUDGE: `openrouter/${model}` } : undefined;
  }
  return {
    REWARDKIT_JUDGE: backend,
    ...(model ? { REWARDKIT_MODEL: model } : {}),
    ...(model && agyEffort ? { AGY_MODEL_EFFORT: agyEffort } : {}),
    ...(backend === "codex" && model && codexEffort
      ? { CODEX_MODEL_EFFORT: codexEffort }
      : {}),
  };
}

export function judgeConfigurationRefusal(
  judgeSources: readonly JudgeSourceCatalog[],
  backend: string,
  model: string,
  effort: string,
  credentialId: string,
): string | null {
  if (!backend) return null;
  const source = judgeSources.find((candidate) => candidate.id === backend);
  if (!source) return "The selected judge is no longer available.";
  if (source.judgeSelector === "provider_route" && !model) {
    return "Choose a judge model.";
  }
  const selectedModel = source.models.find((candidate) => candidate.slug === model);
  if (model && !selectedModel) {
    return "The selected judge model is no longer available.";
  }
  if (effort && !selectedModel?.efforts.includes(effort)) {
    return "The selected judge effort is no longer available.";
  }
  return credentialId ? null : "Choose a judge credential.";
}

export interface RunLaunchRequest {
  selection: string | readonly RunTargetSelection[];
  model?: string;
  credentialId?: string;
  judgeCredentialId?: string;
  env?: Record<string, string>;
  sandbox?: SandboxProvider;
  gateway?: "litellm";
}

type RunStarter = (request: RunLaunchRequest) => Promise<PlatformJob>;

/** Build the one canonical task/draft Harbor launch request from UI picks. */
export function startConfiguredRun({
  roster,
  selectedTargets,
  judgeSources,
  judgeBackend,
  judgeModel,
  judgeEffort,
  judgeCredentialId,
  judgeCatalogRefusal,
  sandboxProvider,
  start,
}: {
  roster: readonly AgentRosterEntry[];
  selectedTargets: readonly RunTargetSelection[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeBackend: string;
  judgeModel: string;
  judgeEffort: string;
  judgeCredentialId: string;
  judgeCatalogRefusal?: string | null;
  sandboxProvider: SandboxProvider;
  start: RunStarter;
}): Promise<PlatformJob> | null {
  const request = configuredRunRequest({
    roster,
    selectedTargets,
    judgeSources,
    judgeBackend,
    judgeModel,
    judgeEffort,
    judgeCredentialId,
    judgeCatalogRefusal,
    sandboxProvider,
  });
  return request ? start(request) : null;
}

/** Resolve shared harness, model, credential, judge, and routing UI state. */
export function configuredRunRequest({
  roster,
  selectedTargets,
  judgeSources,
  judgeBackend,
  judgeModel,
  judgeEffort,
  judgeCredentialId,
  judgeCatalogRefusal,
  sandboxProvider,
}: {
  roster: readonly AgentRosterEntry[];
  selectedTargets: readonly RunTargetSelection[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeBackend: string;
  judgeModel: string;
  judgeEffort: string;
  judgeCredentialId: string;
  judgeCatalogRefusal?: string | null;
  sandboxProvider: SandboxProvider;
}): RunLaunchRequest | null {
  const first = selectedTargets[0];
  if (!first) return null;
  if (judgeCatalogRefusal) return null;
  if (
    judgeConfigurationRefusal(
      judgeSources,
      judgeBackend,
      judgeModel,
      judgeEffort,
      judgeCredentialId,
    )
  ) {
    return null;
  }
  const selectedAgents = selectedTargets.map((target) =>
    roster.find((candidate) => candidate.name === target.harness),
  );
  const agent = selectedAgents[0];
  const gatewayRouted = selectedTargets.every((target, index) => {
    const candidate = selectedAgents[index];
    return (
      agentUsesGatewayRoute(candidate, target.providerModelId, target.gateway) &&
      candidate?.routing.gatewaySmokeProven &&
      candidate.routing.gatewaySmokeModel ===
        `openrouter/${target.providerModelId ?? ""}`
    );
  });
  const routed = selectedAgents.every(
    (candidate) =>
      candidate?.credentialProvider === "openrouter" &&
      candidate.modelCatalog.models,
  );
  const cliModel = agent?.modelCatalog.models?.find(
    (model) => model.providerModelId === first.providerModelId,
  )?.harborModelName;
  const agyEffort =
    judgeBackend === "agy"
      ? judgeSources
          .find((source) => source.id === "agy")
          ?.models.find((model) => model.slug === judgeModel)?.efforts[0]
      : undefined;
  const judgeEnv = judgeEnvironment(
    judgeBackend,
    judgeModel,
    agyEffort,
    judgeEffort,
  );
  return gatewayRouted
    ? {
        selection: selectedTargets,
        judgeCredentialId: judgeCredentialId || undefined,
        env: judgeEnv,
        sandbox: sandboxProvider,
        gateway: "litellm",
      }
    : routed
      ? {
          selection: selectedTargets,
          credentialId: first.credentialId,
          judgeCredentialId: judgeCredentialId || undefined,
          env: judgeEnv,
          sandbox: sandboxProvider,
        }
      : {
          selection: first.harness,
          model: cliModel ?? first.providerModelId,
          credentialId: first.credentialId,
          judgeCredentialId: judgeCredentialId || undefined,
          env: judgeEnv,
          sandbox: sandboxProvider,
        };
}
