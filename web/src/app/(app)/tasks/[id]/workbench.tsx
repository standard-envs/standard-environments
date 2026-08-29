"use client";

/**
 * The contributor workbench (SPEC §6.4 screen 1).
 *
 * This file is the host, and it is deliberately thin: it fetches, it routes,
 * it decides what the viewer may do, and it hands a layout config to
 * `ModuleHost`. Every pixel inside the two panes is rendered by modules that
 * could be swapped by editing `workbenchLayout` — no bespoke view code.
 */

import { useRouter } from "next/navigation";
import { useCallback, useMemo, useState } from "react";

import { StateChip } from "@/components/state-chip";
import type { JudgeSourceCatalog, SandboxProvider } from "@/data/client";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import type {
  AgentRosterEntry,
  Credential,
  GateCheck,
  RunTargetSelection,
} from "@/contracts";
import {
  useAgentRoster,
  useJudgeCatalog,
  usePlatformRun,
  useVault,
  useWorkspace,
} from "@/data/hooks";
import { workbenchLayout } from "@/data/layouts";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";
import { ModuleHost } from "@/modules/host";

export function Workbench({ taskId }: { taskId: string }) {
  const router = useRouter();
  const { capabilities, identity } = useIdentity();
  const [chosenTargets, setChosenTargets] = useState<
    readonly RunTargetSelection[] | null
  >(null);
  const run = usePlatformRun(taskId, identity.userId);
  const activeTrial = run.job?.trialIds[0] ?? run.job?.liveTrialIds[0];

  /**
   * Navigation intents. Modules express "open this" and the host decides it
   * means a route push — which is why the same modules work unchanged inside
   * the trial page, where "open" could mean something else entirely.
   */
  const intents = useMemo(
    () => ({
      openTrial: (trialId: string) => router.push(`/trials/${trialId}`),
      openCriterion: (criterionId: string) =>
        router.push(`/tasks/${taskId}?criterion=${criterionId}`),
    }),
    [router, taskId],
  );

  const { resources, actions, isLoading, error } = useWorkspace(
    taskId,
    activeTrial,
    intents,
    identity.userId,
    /* "preview", not "authoring": authoring force-creates a successor draft
       (POST /tasks/{id}/drafts), a WRITE that imported benchmark tasks
       refuse with 404 — which killed this page before Run could fire.
       Running a task needs the read-only workspace; editing lives at
       /tasks/drafts/{id}, which keeps its authoring mode. */
    "preview",
  );
  const agents = useAgentRoster(identity.userId);
  /* The rubric's LLM judge is never inferred, only named -- an unnamed judge
     on a judge-graded task finishes NOT SCORED (it cost the principal his
     first two real trials, 2026-08-26). */
  const [judgeCredentialId, setJudgeCredentialId] = useState<string>("");
  /* Execution lane (121): this worker's lane, or a GCP Batch VM pair. */
  const [sandboxProvider, setSandboxProvider] =
    useState<SandboxProvider>("docker");
  /* REWARDKIT_JUDGE is the approved per-job selector naming which judge
     backend rewardkit invokes; values are the reviewed set in
     ge_core.models.job_env. */
  const [judgeBackend, setJudgeBackend] = useState<string>("");
  /* Each REWARDKIT_MODEL value is reviewed for exactly one backend
     (job_env.py refuses cross-backend pairs), so changing backend drops the
     pinned judge model rather than shipping a refused selector. */
  const [judgeModel, setJudgeModel] = useState<string>("");
  const [codexEffort, setCodexEffort] = useState<string>("");
  const vault = useVault(identity.userId);
  const judgeChoices = vault.resources.credentials ?? [];
  const judgeCatalog = useJudgeCatalog(identity.userId);
  const judgeCatalogData = judgeCatalog.data;
  const judgeSources = useMemo(
    () => judgeCatalogData ?? [],
    [judgeCatalogData],
  );
  /* Provider mapping comes off the served catalog (138.A): the client holds
     no judge metadata of its own. */
  const judgeProviderById = useMemo(
    () =>
      new Map(judgeSources.map((source) => [source.id, source.credentialProvider])),
    [judgeSources],
  );
  const pickJudgeBackend = useCallback(
    (backend: string) => {
      setJudgeBackend(backend);
      setJudgeModel("");
      setCodexEffort("");
      /* Self-satisfy like the agent roster: one matching credential IS the
         credential; a select appears only for a real choice. */
      const matches = (vault.resources.credentials ?? []).filter(
        (credential) =>
          !credential.revokedAt &&
          credential.provider === judgeProviderById.get(backend),
      );
      const selected = selectPreferredCredential(matches);
      setJudgeCredentialId(selected?.id ?? "");
    },
    [judgeProviderById, vault.resources.credentials],
  );
  const pickJudgeModel = useCallback((model: string) => {
    setJudgeModel(model);
    setCodexEffort("");
  }, []);
  /* A finished run buried the setup panel forever ("won't allow me to
     pick anything"); New run flips back. */
  const [configuring, setConfiguring] = useState(false);
  const roster = useMemo(() => agents.data ?? [], [agents.data]);
  const selectedTargets = useMemo(
    () => resolveRunTargets(roster, chosenTargets),
    [chosenTargets, roster],
  );
  const targetRefusal = useMemo(
    () => resolveRunTargetRefusal(roster, chosenTargets),
    [chosenTargets, roster],
  );
  const selectedCredentialId = selectedTargets[0]?.credentialId;

  const task = resources.task;
  const startPlatformRun = run.start;
  const startRun = useCallback(() => {
    const first = selectedTargets[0];
    if (!first) return;
    const firstAgent = roster.find((agent) => agent.name === first.harness);
    /* The targets path is the openrouter ROUTE machinery; a CLI harness with
       a live catalog is not routed — models-present was the wrong
       discriminator and refused every CLI run (Devin, PR 103). */
    const routed = Boolean(
      firstAgent?.credentialProvider === "openrouter" &&
        firstAgent.modelCatalog.models,
    );
    const cliModelName = firstAgent?.modelCatalog.models?.find(
      (model) => model.providerModelId === first.providerModelId,
    )?.harborModelName;
    setConfiguring(false);
    const judge = judgeCredentialId || undefined;
    /* Tiered agy slugs REQUIRE their measured effort; efforts[0] is safe
       only while slugs are single-effort (multi-effort → 138.A). */
    const agyEffort =
      judgeBackend === "agy"
        ? judgeSources
            .find((source) => source.id === "agy")
            ?.models.find((model) => model.slug === judgeModel)?.efforts[0]
        : undefined;
    /* A provider judge is one selector: openrouter/<model> routes through
       rewardkit's LLMJudge, so the route IS the model and REWARDKIT_MODEL
       never accompanies it. Without a model picked there is no judge to
       name -- the run goes out unjudged rather than half-specified. */
    const judgeEnv = judgeEnvironment(
      judgeBackend,
      judgeModel,
      agyEffort,
      codexEffort,
    );
    const request = routed
      ? startPlatformRun(
          selectedTargets,
          undefined,
          selectedCredentialId,
          judge,
          judgeEnv,
          sandboxProvider,
        )
      : startPlatformRun(
          first.harness,
          // Submit validates harbor-shaped names; a CLI pick is a bare slug.
          cliModelName ?? first.providerModelId,
          selectedCredentialId,
          judge,
          judgeEnv,
          sandboxProvider,
        );
    void request.catch(() => undefined);
  }, [
    sandboxProvider,
    judgeBackend,
    codexEffort,
    judgeCredentialId,
    judgeModel,
    judgeSources,
    roster,
    selectedCredentialId,
    selectedTargets,
    startPlatformRun,
  ]);

  const runIsActive = run.job?.status === "pending" || run.job?.status === "running";

  /* The server's `passed`, not a client-side recount of the chips. The
     database defines that column (all five checks, canary and schema
     included) and Submit is the one place a disagreement would matter --
     ticket 135 kept the derived verdict on the wire precisely so the UI
     would not have to invent a second one. */
  const gatePassed = task?.gatePassed ?? false;

  /* One gate action exists: POST /tasks/{id}/gate queues the ladder from the
     free rung. It is offered while any rung has never run (principal,
     2026-08-26: a clean prior result makes re-running pointless, so the
     button gives way to the recorded result). */
  const runGate = actions["task.runGate"];
  const gateOfferable =
    task?.gate.some((check) => check.offerable) ?? false;

  if (error) {
    return (
      <p className="p-4 font-mono text-[12px] text-err">
        Failed to load task: {error.message}
      </p>
    );
  }

  if (isLoading || !task) {
    return <p className="p-4 font-mono text-[11.5px] text-faint">loading workspace…</p>;
  }

  return (
    <div className="grid h-full grid-rows-[auto_1fr_auto] overflow-hidden">
      <div className="workspace-header flex h-[45px] shrink-0 items-center gap-2.5 px-3.5">
        <span className="text-[13px] text-muted">{task.org}</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{task.name}</b>
        <StateChip state={task.state} provenance={task.provenance} />

        <Chip title={task.digest}>{task.digest.slice(0, 13)}…</Chip>
        <div className="flex-1" />
        {/* Run configuration lives in the Set-up-a-run panel (principal,
            2026-08-26) -- the header shows a compact summary of the picks. */}
        {chosenTargets?.[0] ? (
          <div className="flex items-center gap-1.5">
            <EntityChip kind="harness" value={chosenTargets[0].harness} />
            {chosenTargets[0].providerModelId ? (
              <EntityChip kind="model" value={chosenTargets[0].providerModelId} />
            ) : null}
            <Chip>{judgeCredentialId ? "judged" : "unjudged"}</Chip>
            <Chip title="execution lane">
              {laneLabel(run.job?.environment ?? sandboxProvider)}
            </Chip>
          </div>
        ) : null}
        {activeTrial && !configuring ? (
          <Button variant="ghost" onClick={() => setConfiguring(true)}>
            New run
          </Button>
        ) : null}
        <Button
          onClick={startRun}
          disabled={
            selectedTargets.length === 0 ||
            runIsActive ||
            run.isStarting ||
            run.isResolvingTask ||
            !run.canStart
          }
          title={targetRefusal ?? run.unavailableReason ?? undefined}
        >
          ▸ {runIsActive || run.isStarting ? "Running…" : "Run"}
        </Button>
        {runIsActive ? (
          <Button
            variant="danger"
            onClick={() => void run.cancel().catch(() => undefined)}
            disabled={run.isCancelling}
          >
            {run.isCancelling ? "Cancelling…" : "Cancel"}
          </Button>
        ) : null}
        <Button
          variant="primary"
          disabled={!gatePassed || !capabilities.canWrite}
          title={
            !capabilities.canWrite
              ? "Read-only identity"
              : gatePassed
                ? "Ready to submit"
                : "Validity gate must pass first"
          }
        >
          Submit
        </Button>
      </div>

      <div className="grid min-h-0 grid-cols-1 overflow-hidden lg:grid-cols-[minmax(360px,1fr)_1px_minmax(400px,1.1fr)]">
        <section className="flex min-h-0 flex-col overflow-hidden">
          <div className="workspace-header flex h-[40px] shrink-0 items-center gap-2 px-3">
            <span className="section-label">Task definition</span>
            <div className="flex-1" />
            <Chip>task.toml</Chip>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto">
            <ModuleHost
              layout={workbenchLayout}
              slot="author"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
            />
          </div>
        </section>

        <div className="hidden bg-border lg:block" />

        <section className="flex min-h-0 flex-col overflow-hidden border-t border-border lg:border-t-0">
          {activeTrial && !configuring ? (
            <ModuleHost
              layout={workbenchLayout}
              slot="run"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
              className="h-full"
              missingResourceFallback={(missing) => (
                <RunDataPending missing={missing} />
              )}
              toolbar={
                <div className="flex items-center gap-1.5">
                  <EntityChip
                    kind="agent"
                    value={resources.transcript?.agent ?? "unknown agent"}
                  />
                  <EntityChip
                    kind="model"
                    value={resources.transcript?.model ?? "unknown model"}
                  />
                </div>
              }
            />
          ) : (
            <EmptyRun
              agents={roster}
              /* The RAW pick, not the validated one: a fresh agent pick has
                 no model yet (no defaults), which resolveRunTargets rejects
                 -- feeding it back here made the select snap to empty, so
                 "when i select an agent it does nothing" (principal,
                 2026-08-26). Validation still gates the Run button. */
              target={chosenTargets?.[0] ?? null}
              onPickAgent={(name) => {
                const agent = roster.find((a) => a.name === name);
                if (!agent) return setChosenTargets([]);
                setChosenTargets([
                  {
                    harness: agent.name,
                    // No default model either -- the model select starts
                    // empty and the Run button waits for an explicit pick.
                    providerModelId: undefined,
                    credentialId: agent.satisfyingCredentialId ?? undefined,
                    credentialSource: agent.satisfyingCredentialSource ?? undefined,
                  },
                ]);
              }}
              onPickModel={(providerModelId) =>
                setChosenTargets((current) =>
                  (current ?? selectedTargets).map((target, index) =>
                    index === 0 ? { ...target, providerModelId } : target,
                  ),
                )
              }
              sandboxProvider={sandboxProvider}
              onPickSandbox={setSandboxProvider}
              judgeCredentialId={judgeCredentialId}
              onPickJudgeCredential={setJudgeCredentialId}
              judgeBackend={judgeBackend}
              onPickJudgeBackend={pickJudgeBackend}
              judgeModel={judgeModel}
              onPickJudgeModel={pickJudgeModel}
              judgeEffort={codexEffort}
              onPickJudgeEffort={setCodexEffort}
              judgeChoices={judgeChoices}
              judgeSources={judgeSources}
              onRun={startRun}
              disabled={
                selectedTargets.length === 0 ||
                runIsActive ||
                run.isStarting ||
                run.isResolvingTask ||
                !run.canStart
              }
              status={run.job?.status}
              jobError={run.job?.lastError ?? null}
              unavailableReason={targetRefusal ?? run.unavailableReason}
            />
          )}
        </section>
      </div>

      <GatePanel
        checks={task.gate}
        outcome={task.gateOutcome ?? null}
        canRun={capabilities.canWrite && gateOfferable && runGate !== undefined}
        onRunGate={runGate}
        runError={run.error?.message ?? null}
      />
    </div>
  );
}

export function RunDataPending({ missing }: { missing: readonly string[] }) {
  return (
    <div className="m-3 rounded-[var(--radius)] border border-border-soft bg-panel p-3.5">
      <div className="text-[12.5px] font-medium text-muted">
        {missing.includes("grade")
          ? "Grades awaiting ingestion"
          : "Run data awaiting ingestion"}
      </div>
      <p className="mt-1 text-[12px] leading-relaxed text-faint">
        Harbor has started this run, but this panel&apos;s retained data is not
        available yet.
      </p>
    </div>
  );
}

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

/* Gate probes, not user harnesses: nop and oracle run through the gate
   button (ticket 135) — offering them here made "oracle" the silent default
   the moment no live model catalog existed, which then disabled every real
   harness via the multi-harness rule. */
const GATE_PROBE_AGENTS = new Set(["nop", "oracle"]);

function initialTarget(agent: AgentRosterEntry): RunTargetSelection | null {
  if (agent.state !== "available") return null;
  if (GATE_PROBE_AGENTS.has(agent.name)) return null;
  const liveModels = agent.modelCatalog.models;
  const providerModelId = liveModels
    ? agent.modelCatalog.freshness === "fresh"
      ? liveModels.find((model) => model.available)?.providerModelId
      : undefined
    : agent.modelCatalog.choices[0];
  if (liveModels && !providerModelId) return null;
  return {
    harness: agent.name,
    ...(providerModelId ? { providerModelId } : {}),
    ...(agent.satisfyingCredentialId
      ? { credentialId: agent.satisfyingCredentialId }
      : {}),
    ...(agent.satisfyingCredentialSource
      ? { credentialSource: agent.satisfyingCredentialSource }
      : {}),
  };
}

function targetIsCurrent(
  roster: readonly AgentRosterEntry[],
  target: RunTargetSelection,
): boolean {
  const agent = roster.find((candidate) => candidate.name === target.harness);
  if (!agent || agent.state !== "available") return false;
  if (agent.satisfyingCredentialId !== target.credentialId) return false;
  const liveModels = agent.modelCatalog.models;
  if (liveModels) {
    return (
      agent.modelCatalog.freshness === "fresh" &&
      liveModels.some(
        (model) =>
          model.providerModelId === target.providerModelId && model.available,
      )
    );
  }
  return target.providerModelId
    ? agent.modelCatalog.choices.includes(target.providerModelId)
    : agent.modelCatalog.choices.length === 0;
}

export function selectAvailableTargets(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
): readonly RunTargetSelection[] {
  if (chosenTargets.length === 0) {
    /**
     * Prefer a harness whose models come from the live server catalog. Every
     * other selectable harness is refused the moment a live-catalog one joins
     * it (ordered multi-harness runs require live server models), so deriving
     * a runtime-default agent when a live one exists strands the contributor
     * with an add-list where nothing is enabled.
     */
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
        !roster.find((agent) => agent.name === target.harness)?.modelCatalog
          .models,
    )
  ) {
    return [];
  }
  return chosenTargets.every((target) => targetIsCurrent(roster, target))
    ? chosenTargets
    : [];
}

const NO_TARGET_REFUSAL = "Select at least one harness to start a run.";

/**
 * `null` means the contributor has not touched the selector yet, so the roster
 * derives a default for them. An empty array means they cleared it on purpose
 * and it must stay cleared — re-deriving there would make the remove control a
 * no-op, which is the dead end this distinction exists to prevent.
 */
export function resolveRunTargets(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[] | null,
): readonly RunTargetSelection[] {
  /* No silent default (principal, 2026-08-26: "nothing should default to
     anything — it should be pick your own"). An unset selection is empty,
     not the roster's first runnable agent. */
  if (chosenTargets === null || chosenTargets.length === 0) return [];
  return selectAvailableTargets(roster, chosenTargets);
}

export function resolveRunTargetRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[] | null,
): string | null {
  if (chosenTargets === null) return null;
  if (chosenTargets.length === 0) return NO_TARGET_REFUSAL;
  return runTargetRefusal(roster, chosenTargets);
}

export function runTargetRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
): string | null {
  if (chosenTargets.length === 0) return null;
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
      // Ordered runs ride the openrouter ROUTE; a CLI catalog is not a route
      // (Devin, PR 103 — models-present admitted CLI harnesses here).
      return (
        agent?.credentialProvider !== "openrouter" || !agent.modelCatalog.models
      );
    })
  ) {
    return "Ordered multi-harness runs require live server models.";
  }
  for (const target of chosenTargets) {
    const agent = roster.find((candidate) => candidate.name === target.harness);
    if (!agent) return "The selected harness is no longer in the server roster.";
    if (agent.state !== "available") return agent.reason ?? "unavailable";
    if (agent.satisfyingCredentialId !== target.credentialId) {
      return "All ordered targets must use one credential.";
    }
    if (agent.modelCatalog.models) {
      /* Catalog health precedes the missing-pick nudge — "Pick a model"
         over an empty dropdown was a dead end (Devin, PR 101). */
      if (agent.modelCatalog.freshness !== "fresh") {
        return agent.modelCatalog.reason ?? "unavailable";
      }
      if (!agent.modelCatalog.models.some((candidate) => candidate.available)) {
        return (
          agent.modelCatalog.models[0]?.availabilityReason ??
          "No models are currently available for this harness."
        );
      }
      if (!target.providerModelId) {
        /* Model selects start empty on purpose (no defaults) -- name the
           missing pick instead of the catch-all "unavailable". */
        return "Pick a model to start the run.";
      }
      const model = agent.modelCatalog.models.find(
        (candidate) => candidate.providerModelId === target.providerModelId,
      );
      if (!model?.available) {
        return model?.availabilityReason ?? "unavailable";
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

/* Per-check tone. `not_run` is muted rather than warning-coloured: a rung
   nobody has asked has told us nothing, and painting it amber made every
   imported task read as broken (ticket 135). `info` is never a verdict. */
const GATE_TONE: Record<GateCheck["status"], { text: string; dot: string }> = {
  pass: { text: "text-ok", dot: "bg-ok" },
  fail: { text: "text-err", dot: "bg-err" },
  void: { text: "text-warn", dot: "bg-warn" },
  running: { text: "text-accent", dot: "bg-accent pulse-dot" },
  not_run: { text: "text-faint", dot: "bg-faint" },
};

const GATE_STATUS_WORD: Record<GateCheck["status"], string> = {
  pass: "passed",
  fail: "failed",
  void: "void",
  running: "running",
  not_run: "not run",
};

export function GateIndicator({ check }: { check: GateCheck }) {
  const tone = GATE_TONE[check.status];
  const title = [
    check.kind === "info" ? null : GATE_STATUS_WORD[check.status],
    check.detail,
  ]
    .filter(Boolean)
    .join(" — ");

  return (
    <span
      className={cn(
        "flex items-center gap-1.5",
        check.kind === "info" ? "text-faint" : tone.text,
      )}
      title={title || undefined}
      data-check={check.id}
      data-status={check.status}
    >
      <span
        className={cn(
          "h-1.5 w-1.5 rounded-full",
          check.kind === "info" ? "bg-faint" : tone.dot,
        )}
      />
      {check.label}
    </span>
  );
}

/* The server's own reading, in its own vocabulary. Kept as a footnote rather
   than the headline (ticket 135 ruling 12): a task many people run with many
   models is not summarised by one verdict, but the derived field is still the
   thing Submit is gated on, so it is shown rather than hidden. */
const GATE_OUTCOME_WORDS: Record<string, string> = {
  passing: "server outcome: passing",
  not_run: "server outcome: gate not finished",
  nop_positive: "server outcome: nop scored above zero",
  oracle_below_one: "server outcome: oracle scored below one",
  checks_failed: "server outcome: a check is unsatisfied",
  void: "server outcome: void — a rung could not answer",
};

export function GatePanel({
  checks,
  outcome,
  canRun,
  onRunGate,
  runError,
}: {
  checks: readonly GateCheck[];
  outcome: string | null;
  canRun: boolean;
  onRunGate?: () => Promise<void>;
  runError: string | null;
}) {
  /* Which rungs the button would actually run, named on the button itself so
     pressing it is not a guess about what gets spent. */
  const offered = checks
    .filter((check) => check.offerable)
    .map((check) => check.id)
    .join(" → ");
  /* Keyed to the offered set it was queued FOR — success changes the set
     and the flag derives false (plain boolean never reset; PR 102). */
  const [queuedFor, setQueuedFor] = useState<string | null>(null);
  const queued = queuedFor === offered;
  const setQueued = (value: boolean) => setQueuedFor(value ? offered : null);
  const [gateError, setGateError] = useState<string | null>(null);
  const [reportOpen, setReportOpen] = useState(false);
  const qualityCheck = checks.find(
    (check) => check.id === "check" && check.trialId && check.report,
  );

  return (
    <footer className="relative flex h-[33px] shrink-0 items-center gap-3.5 border-t border-border bg-panel px-3 font-mono text-[11px] text-faint">
      {checks.map((check) => (
        <GateIndicator key={check.id} check={check} />
      ))}
      {canRun && offered ? (
        <Button
          variant="ghost"
          onClick={() => {
            if (!onRunGate) return;
            setGateError(null);
            setQueued(true);
            onRunGate().catch((cause: unknown) => {
              setQueued(false);
              setGateError(
                cause instanceof Error ? cause.message : "Gate run failed to queue",
              );
            });
          }}
          disabled={queued}
        >
          {queued ? "Gate queued…" : `Run ${offered}`}
        </Button>
      ) : null}
      {qualityCheck?.report ? (
        <Button
          variant="ghost"
          onClick={() => setReportOpen((open) => !open)}
          title={`${qualityCheck.report?.criteria.length ?? 0} criteria · ${qualityCheck.report?.agent ?? "quality check"} · ${qualityCheck.report?.model ?? "unknown model"}`}
        >
          View task quality report
        </Button>
      ) : null}
      {reportOpen && qualityCheck?.report ? (
        <section
          role="dialog"
          aria-label="Task quality report"
          className="absolute bottom-full right-3 z-20 mb-2 max-h-[60vh] w-[min(620px,calc(100vw-24px))] overflow-auto rounded border border-border bg-panel p-3 text-text shadow-xl"
        >
          <div className="mb-2 flex items-center justify-between gap-3">
            <strong>Task quality report</strong>
            <span>{qualityCheck.report.agent} · {qualityCheck.report.model}</span>
          </div>
          <div className="space-y-2">
            {qualityCheck.report.criteria.map((criterion) => (
              <article key={criterion.id} className="rounded border border-border p-2">
                <div className="flex justify-between gap-3 text-text">
                  <span>{criterion.id}</span>
                  <span>{criterion.outcome.replace("_", " ")}</span>
                </div>
                <p className="mt-1 whitespace-pre-wrap text-muted">
                  {criterion.explanation ?? "No explanation retained."}
                </p>
              </article>
            ))}
          </div>
        </section>
      ) : null}
      {gateError ? (
        <span role="alert" className="text-err">
          {gateError}
        </span>
      ) : null}
      <div className="flex-1" />
      {runError ? <span className="text-err">{runError}</span> : null}
      <span title="Derived from the per-check facts by the server.">
        {outcome ? (GATE_OUTCOME_WORDS[outcome] ?? `server outcome: ${outcome}`) : "no gate row yet"}
      </span>
    </footer>
  );
}

/* The judge mirrors the agent block: pick the judge, its model, then a
   credential. Sources, labels, models, and disable reasons are ALL served
   from the provider table via GET /judges/models (138.A) — zero client data. */

/** Every lane gets its own name; an unknown value shows as itself. */
function laneLabel(environment: string): string {
  if (environment === "gcpbatch") return "gcp batch";
  if (environment === "docker") return "local docker";
  return environment;
}

export function EmptyRun({
  agents,
  target,
  onPickAgent,
  onPickModel,
  sandboxProvider,
  onPickSandbox,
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
  onRun,
  disabled,
  status,
  jobError,
  unavailableReason,
}: {
  agents: readonly AgentRosterEntry[];
  target: RunTargetSelection | null;
  onPickAgent: (name: string) => void;
  onPickModel: (providerModelId: string) => void;
  sandboxProvider: SandboxProvider;
  onPickSandbox: (provider: SandboxProvider) => void;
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
  onRun: () => void;
  disabled: boolean;
  status?: string;
  jobError?: string | null;
  unavailableReason?: string | null;
}) {
  const running = status === "pending" || status === "running";
  const selectedAgent = agents.find((agent) => agent.name === target?.harness);
  /* Unavailable models stay listed, disabled with their reason — dropping
     them left a "pick a model" demand with nothing to pick (Devin, PR 101). */
  const models = selectedAgent?.modelCatalog.models
    ? selectedAgent.modelCatalog.models.map((model) => ({
        id: model.providerModelId,
        available: model.available,
        reason: model.availabilityReason ?? "unavailable",
      }))
    : (selectedAgent?.modelCatalog.choices ?? []).map((id) => ({
        id,
        available: true,
        reason: "",
      }));
  /* Every judge source serves its own models now, openrouter included
     (credential-scoped server-side) — the roster detour is gone (138.A). */
  const judgeSource = judgeSources.find((source) => source.id === judgeBackend);
  const judgeModelChoices = judgeSource?.models ?? [];
  const selectedJudgeModel = judgeModelChoices.find(
    (model) => model.slug === judgeModel,
  );
  const judgeCredentialChoices = judgeChoices.filter(
    (credential) =>
      !credential.revokedAt &&
      credential.provider === judgeSource?.credentialProvider,
  );
  /* The run recipe lives HERE, in the space the run will fill — the top bar
     was too compact to explain itself (principal, 2026-08-26: "pick the
     agent and the judge beforehand"). */
  return (
    <div className="grid flex-1 place-content-center justify-items-center gap-3 p-10 text-center text-faint">
      <div className="text-[26px] opacity-35">◈</div>
      <h3 className="text-sm font-medium text-muted">
        {running ? "Run in progress" : "Set up a run"}
      </h3>
      {/* A run that dies before producing a trial used to bounce back to
          this form with no explanation (principal, 2026-08-27: "when i
          clicked run it went to the setup screen instead of running"). */}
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
          <label className="grid gap-1 font-mono text-[10.5px] text-faint">
            agent
            <select
              className="input"
              value={target?.harness ?? ""}
              onChange={(event) => onPickAgent(event.target.value)}
            >
              <option value="">choose an agent…</option>
              {agents
                .filter(
                  (agent) =>
                    agent.name !== "nop" &&
                    agent.name !== "oracle" &&
                    agent.state === "available",
                )
                .map((agent) => (
                  <option key={agent.name} value={agent.name}>
                    {agent.name}
                  </option>
                ))}
            </select>
          </label>
          {/* Only a harness with a model catalog asks for a model — the rest
              go straight to the judge picks (principal, 2026-08-27: "select
              judge only as some are just models.. then pick the model if a
              cli agent comes up"). */}
          {selectedAgent && models.length > 0 ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              model
              <select
                className="input"
                value={target?.providerModelId ?? ""}
                onChange={(event) => onPickModel(event.target.value)}
              >
                <option value="">choose a model…</option>
                {models.map((model) => (
                  <option
                    key={model.id}
                    value={model.id}
                    disabled={!model.available}
                  >
                    {model.available ? model.id : `${model.id} — ${model.reason}`}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {/* The judge mirrors the agent block: pick the judge, then its
              model, then a credential of the provider that judge needs
              (principal, 2026-08-27: "it is not too different from the
              agent"). */}
          <label className="grid gap-1 font-mono text-[10.5px] text-faint">
            judge
            <select
              className="input"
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
          {judgeBackend ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              judge model
              <select
                className="input"
                value={judgeModel}
                onChange={(event) => onPickJudgeModel(event.target.value)}
              >
                {judgeSource?.judgeSelector === "provider_route" ? (
                  /* A routed judge IS its model -- no CLI default exists. */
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
              {judgeSource?.state === "live" ? (
                <span className="text-[10px] text-faint">
                  live from the account catalog
                </span>
              ) : null}
              {judgeSource?.state === "unavailable" ? (
                <span className="text-[10px] text-warn">
                  catalog unavailable
                  {judgeSource.reason ? ` — ${judgeSource.reason}` : ""}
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
          <label className="grid gap-1 font-mono text-[10.5px] text-faint">
            run on
            <select
              className="input"
              value={sandboxProvider}
              onChange={(event) =>
                onPickSandbox(event.target.value as SandboxProvider)
              }
            >
              <option value="docker">this worker (docker or gke)</option>
              <option value="gcpbatch">GCP Batch (private VM pair)</option>
            </select>
          </label>
          {/* Credential self-satisfies like the agent's (one match = it IS
              the credential); a select only for a genuine choice. */}
          {judgeBackend && judgeCredentialChoices.length > 1 ? (
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              judge credential
              <select
                className="input"
                value={judgeCredentialId}
                onChange={(event) => onPickJudgeCredential(event.target.value)}
              >
                <option value="">choose a judge credential…</option>
                {judgeCredentialChoices.map((credential) => (
                  <option key={credential.id} value={credential.id}>
                    {credential.label} ({credential.provider})
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {judgeBackend && judgeCredentialChoices.length === 1 ? (
            <span className="font-mono text-[10px] text-faint">
              judge credential: {judgeCredentialChoices[0].label} (
              {judgeCredentialChoices[0].provider})
            </span>
          ) : null}
          {judgeBackend && judgeCredentialChoices.length === 0 ? (
            <span className="font-mono text-[10px] text-warn">
              no {judgeSource?.credentialProvider ?? judgeBackend} credential
              in the vault — register one in settings
            </span>
          ) : null}
          {unavailableReason ? (
            <p className="font-mono text-[10.5px] text-warn">{unavailableReason}</p>
          ) : null}
        </div>
      )}
      <Button onClick={onRun} disabled={disabled}>
        ▸ Run
      </Button>
    </div>
  );
}
