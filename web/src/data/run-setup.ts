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

type RunStarter = (
  selection: string | readonly RunTargetSelection[],
  model?: string,
  credentialId?: string,
  judgeCredentialId?: string,
  env?: Record<string, string>,
  sandbox?: SandboxProvider,
) => Promise<PlatformJob>;

/** Build the one canonical task/draft Harbor launch request from UI picks. */
export function startConfiguredRun({
  roster,
  selectedTargets,
  judgeSources,
  judgeBackend,
  judgeModel,
  judgeEffort,
  judgeCredentialId,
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
  sandboxProvider: SandboxProvider;
  start: RunStarter;
}): Promise<PlatformJob> | null {
  const first = selectedTargets[0];
  if (!first) return null;
  const agent = roster.find((candidate) => candidate.name === first.harness);
  const routed = Boolean(
    agent?.credentialProvider === "openrouter" && agent.modelCatalog.models,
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
  return routed
    ? start(
        selectedTargets,
        undefined,
        first.credentialId,
        judgeCredentialId || undefined,
        judgeEnv,
        sandboxProvider,
      )
    : start(
        first.harness,
        cliModel ?? first.providerModelId,
        first.credentialId,
        judgeCredentialId || undefined,
        judgeEnv,
        sandboxProvider,
      );
}
