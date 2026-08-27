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
import { AgentSelector } from "@/components/agent-selector";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type {
  AgentRosterEntry,
  GateCheck,
  RunTargetSelection,
} from "@/contracts";
import { useAgentRoster, usePlatformRun, useWorkspace } from "@/data/hooks";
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
    "authoring",
  );
  const agents = useAgentRoster(identity.userId);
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
    const liveCatalog = roster.find(
      (agent) => agent.name === first.harness,
    )?.modelCatalog.models;
    const request = liveCatalog
      ? startPlatformRun(selectedTargets, undefined, selectedCredentialId)
      : startPlatformRun(
          first.harness,
          first.providerModelId,
          selectedCredentialId,
        );
    void request.catch(() => undefined);
  }, [roster, selectedCredentialId, selectedTargets, startPlatformRun]);

  const runIsActive = run.job?.status === "pending" || run.job?.status === "running";

  const gatePassed = task?.gate.every((c) => c.status === "pass") ?? false;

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
      <div className="flex h-[37px] shrink-0 items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="text-[13px] text-muted">{task.org}</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{task.name}</b>
        <StateChip state={task.state} provenance={task.provenance} />
        <Chip>harbor {task.harborVersion}</Chip>
        <Chip title={task.digest}>{task.digest.slice(0, 13)}…</Chip>
        <div className="flex-1" />
        <AgentSelector
          agents={roster}
          targets={selectedTargets}
          onTargetsChange={setChosenTargets}
          isLoading={agents.isPending && agents.fetchStatus !== "idle"}
        />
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
          <div className="flex h-[37px] shrink-0 items-center gap-2 border-b border-border bg-panel px-3">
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
          {activeTrial ? (
            <ModuleHost
              layout={workbenchLayout}
              slot="run"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
              className="h-full"
              toolbar={
                <Chip>
                  {resources.transcript?.model ?? "—"} · {resources.transcript?.agent ?? "—"}
                </Chip>
              }
            />
          ) : (
            <EmptyRun
              onRun={startRun}
              disabled={
                selectedTargets.length === 0 ||
                runIsActive ||
                run.isStarting ||
                run.isResolvingTask ||
                !run.canStart
              }
              status={run.job?.status}
              unavailableReason={targetRefusal ?? run.unavailableReason}
            />
          )}
        </section>
      </div>

      <footer className="flex h-[33px] shrink-0 items-center gap-3.5 border-t border-border bg-panel px-3 font-mono text-[11px] text-faint">
        {task.gate.map((check) => (
          <GateIndicator key={check.id} check={check} />
        ))}
        <div className="flex-1" />
        {run.error ? <span className="text-err">{run.error.message}</span> : null}
        <span>
          {gatePassed
            ? "all checks passed · ready to submit"
            : `${task.gate.filter((c) => c.status !== "pass").length} checks must pass before submit`}
        </span>
      </footer>
    </div>
  );
}

function initialTarget(agent: AgentRosterEntry): RunTargetSelection | null {
  if (agent.state !== "available") return null;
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
  if (chosenTargets === null) return selectAvailableTargets(roster, []);
  if (chosenTargets.length === 0) return [];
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
    chosenTargets.some(
      (target) =>
        !roster.find((agent) => agent.name === target.harness)?.modelCatalog
          .models,
    )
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
      if (agent.modelCatalog.freshness !== "fresh") {
        return agent.modelCatalog.reason ?? "unavailable";
      }
      const model = agent.modelCatalog.models.find(
        (candidate) => candidate.providerModelId === target.providerModelId,
      );
      if (!model?.available) {
        return model?.availabilityReason ?? "unavailable";
      }
    } else if (
      target.providerModelId &&
      !agent.modelCatalog.choices.includes(target.providerModelId)
    ) {
      return "The selected model is no longer in the server roster.";
    }
  }
  return null;
}

function GateIndicator({ check }: { check: GateCheck }) {
  const tone =
    check.status === "pass"
      ? "text-ok"
      : check.status === "fail"
        ? "text-err"
        : check.status === "running"
          ? "text-accent"
          : "text-warn";
  const dot =
    check.status === "pass"
      ? "bg-ok"
      : check.status === "fail"
        ? "bg-err"
        : check.status === "running"
          ? "bg-accent pulse-dot"
          : "bg-warn";

  return (
    <span className={cn("flex items-center gap-1.5", tone)} title={check.detail}>
      <span className={cn("h-1.5 w-1.5 rounded-full", dot)} />
      {check.label}
    </span>
  );
}

function EmptyRun({
  onRun,
  disabled,
  status,
  unavailableReason,
}: {
  onRun: () => void;
  disabled: boolean;
  status?: string;
  unavailableReason?: string | null;
}) {
  return (
    <div className="grid flex-1 place-content-center justify-items-center gap-3 p-10 text-center text-faint">
      <div className="text-[26px] opacity-35">◈</div>
      <h3 className="text-sm font-medium text-muted">
        {status === "pending" || status === "running" ? "Run in progress" : "No run selected"}
      </h3>
      <p className="max-w-[270px] text-[12.5px] leading-relaxed">
        {status === "pending" || status === "running"
          ? "Harbor is running this task. Its trial will open when ingestion finishes."
          : unavailableReason ??
            "Select an available agent to launch this task through Harbor."}
      </p>
      <Button onClick={onRun} disabled={disabled}>
        ▸ Run
      </Button>
    </div>
  );
}
