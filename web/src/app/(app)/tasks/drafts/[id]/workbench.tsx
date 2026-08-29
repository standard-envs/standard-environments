"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { StateChip } from "@/components/state-chip";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type {
  AuthorRunStatus,
  Credential,
  RunTargetSelection,
} from "@/contracts";
import type { JudgeSourceCatalog, SandboxProvider } from "@/data/client";
import {
  AuthoringRequestError,
  loadAppSelectionCatalog,
  loadDraftAuthoringWorkspace,
  replaceDraftAppSelection,
  submitDraftForReview,
  writeDraftInstruction,
} from "@/data/authoring-client";
import {
  queryKeys,
  useAgentRoster,
  useJudgeCatalog,
  usePlatformRun,
  useVault,
} from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { ModuleHost } from "@/modules/host";
import type { LayoutConfig } from "@/modules/types";

import { AppSelector } from "./app-selector";
import { HarborAuthoringEditor } from "./harbor-authoring-editor";
import {
  resolveRunTargetRefusal,
  resolveRunTargets,
} from "../../[id]/workbench";
import { EmptyRun } from "../../[id]/workbench";
import {
  selectPreferredCredential,
  startConfiguredRun,
} from "@/data/run-setup";

const draftInstructionLayout: LayoutConfig = {
  id: "draft.instruction",
  name: "Draft instruction editor",
  slots: {
    author: {
      presentation: "stack",
      instances: [
        {
          instanceId: "draft-instruction",
          moduleId: "instruction-editor",
          config: { minRows: 7, showProvenanceHint: true },
        },
      ],
    },
  },
};

export function DraftWorkbench({ draftId }: { draftId: string }) {
  const { identity, capabilities } = useIdentity();
  const queryClient = useQueryClient();
  const writeController = useRef<AbortController | undefined>(undefined);
  const selectionController = useRef<AbortController | undefined>(undefined);
  const queryKey = queryKeys.draftAuthoring(draftId, identity.userId);
  const workspace = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      loadDraftAuthoringWorkspace(draftId, identity.userId, signal),
    retry: false,
  });
  const catalog = useQuery({
    queryKey: queryKeys.appSelectionCatalog(identity.userId),
    queryFn: ({ signal }) => loadAppSelectionCatalog(identity.userId, signal),
    retry: false,
  });
  const selectApps = useMutation({
    mutationFn: async ({
      baseImageId,
      appIds,
      wireStateDumps,
    }: {
      baseImageId: string;
      appIds: readonly string[];
      wireStateDumps: boolean;
    }) => {
      if (!workspace.data) throw new Error("Draft workspace is not loaded");
      selectionController.current?.abort();
      const controller = new AbortController();
      selectionController.current = controller;
      return replaceDraftAppSelection(
        workspace.data,
        baseImageId,
        appIds,
        wireStateDumps,
        identity.userId,
        controller.signal,
      );
    },
    onSuccess: (updated) => queryClient.setQueryData(queryKey, updated),
  });
  const writeInstruction = useMutation({
    mutationFn: async (instruction: string) => {
      if (!workspace.data) throw new Error("Draft workspace is not loaded");
      const controller = new AbortController();
      writeController.current = controller;
      return writeDraftInstruction(
        workspace.data,
        instruction,
        identity.userId,
        controller.signal,
      );
    },
    onSuccess: (updated) => queryClient.setQueryData(queryKey, updated),
  });
  useEffect(
    () => () => {
      writeController.current?.abort();
      selectionController.current?.abort();
    },
    [],
  );

  if (workspace.error) {
    const detail =
      workspace.error instanceof AuthoringRequestError && workspace.error.status === 404
        ? "Draft is unavailable."
        : workspace.error instanceof AuthoringRequestError &&
            workspace.error.status === 503
          ? "Draft storage is unavailable. Try again."
          : `Draft unavailable: ${workspace.error.message}`;
    return (
      <p role="alert" className="p-4 font-mono text-[12px] text-err">
        {detail}
      </p>
    );
  }
  if (!workspace.data) {
    return (
      <p className="p-4 font-mono text-[11.5px] text-faint">
        Loading draft {draftId}…
      </p>
    );
  }

  const draft = workspace.data;
  return (
    <div className="grid h-full grid-rows-[auto_1fr_auto] overflow-hidden">
      <header className="workspace-header flex h-[45px] items-center gap-2.5 px-3.5">
        <span className="text-[13px] text-muted">{draft.org}</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{draft.name}</b>
        <StateChip state={draft.state} />
        <Chip title={draft.digest}>{draft.digest.slice(0, 13)}…</Chip>
        <div className="flex-1" />
        {draft.parentTaskId && draft.forkedFromDigest ? (
          <Link
            href={`/tasks/drafts/${draft.draftId}/compare`}
            className={buttonVariants({ variant: "default" })}
          >
            Compare with parent
          </Link>
        ) : null}
        <span className="font-mono text-[11px] text-faint">
          revision {draft.revisionId.slice(0, 13)}…
        </span>
        <AuthorRunChip status={draft.authorRunStatus} />
      </header>
      <main className="min-h-0 overflow-y-auto">
        {writeInstruction.error ? (
          <p role="alert" className="m-3 rounded border border-err p-2 font-mono text-[11px] text-err">
            {writeInstruction.error instanceof AuthoringRequestError &&
            writeInstruction.error.status === 409 &&
            writeInstruction.error.currentRevisionId
              ? `Revision ${writeInstruction.error.currentRevisionId} is current. Reload, then retry your preserved edit.`
              : `Draft save failed: ${writeInstruction.error.message}`}
          </p>
        ) : null}
        <ModuleHost
          layout={draftInstructionLayout}
          slot="author"
          resources={{
            authoringDocument: draft.document,
            criteria: draft.criteria,
          }}
          actions={{
            "authoringDocument.setInstruction": async (instruction) => {
              await writeInstruction.mutateAsync(instruction);
            },
          }}
          capabilities={capabilities}
        />
        <HarborAuthoringEditor
          workspace={draft}
          principalId={identity.userId}
        />
        {catalog.data ? (
          <AppSelector
            key={`${draft.revisionId}:${draft.baseImageId ?? ""}:${draft.apps.map((app) => app.id).join(",")}`}
            catalog={catalog.data}
            selectedSlugs={draft.apps.map((app) => app.id)}
            initialBaseImageId={draft.baseImageId}
            pending={selectApps.isPending}
            onApply={async (baseImageId, appIds, wireStateDumps) => {
              await selectApps.mutateAsync({ baseImageId, appIds, wireStateDumps });
            }}
          />
        ) : catalog.isPending ? (
          <p className="border-t border-border p-3 font-mono text-[11px] text-faint">
            Loading app catalog…
          </p>
        ) : (
          <p role="alert" className="border-t border-border p-3 text-xs text-err">
            App catalog unavailable: {catalog.error?.message ?? "unknown error"}
          </p>
        )}
        {selectApps.error ? (
          <p role="alert" className="m-3 rounded border border-err p-2 text-xs text-err">
            {selectApps.error instanceof AuthoringRequestError &&
            selectApps.error.status === 409 &&
            selectApps.error.currentRevisionId
              ? `Revision ${selectApps.error.currentRevisionId} is current. Reload before applying the selection.`
              : `App selection failed: ${selectApps.error.message}`}
          </p>
        ) : null}
        <DraftRunControls workspace={draft} />
      </main>
      <footer className="flex h-[33px] items-center gap-3 border-t border-border bg-panel px-3 font-mono text-[11px] text-faint">
        <span>{draft.apps.length} apps</span>
        <span>{draft.gate.filter((check) => check.status !== "pass").length} checks pending</span>
      </footer>
    </div>
  );
}

function AuthorRunChip({ status }: { status: AuthorRunStatus }) {
  const label: Record<AuthorRunStatus, string> = {
    not_applicable: "run not required",
    not_run: "not run",
    running: "run in progress",
    failed: "run failed",
    completed: "run completed",
  };
  return <Chip>authored revision: {label[status]}</Chip>;
}

function DraftRunControls({
  workspace,
}: {
  workspace: import("@/data/authoring-client").DraftAuthoringWorkspace;
}) {
  const { identity, capabilities } = useIdentity();
  const queryClient = useQueryClient();
  const refreshedJobState = useRef<string | null>(null);
  const [chosenTargets, setChosenTargets] = useState<
    readonly RunTargetSelection[] | null
  >(null);
  const [sandboxProvider, setSandboxProvider] =
    useState<SandboxProvider>("docker");
  const [judgeBackend, setJudgeBackend] = useState("");
  const [judgeModel, setJudgeModel] = useState("");
  const [judgeEffort, setJudgeEffort] = useState("");
  const [judgeCredentialId, setJudgeCredentialId] = useState("");
  const run = usePlatformRun(
    { draftId: workspace.draftId, revisionId: workspace.revisionId },
    identity.userId,
  );
  const agents = useAgentRoster(identity.userId);
  const vault = useVault(identity.userId);
  const judgeCatalog = useJudgeCatalog(identity.userId);
  const roster = useMemo(() => agents.data ?? [], [agents.data]);
  const judgeSources = useMemo(
    () => judgeCatalog.data ?? [],
    [judgeCatalog.data],
  );
  const selectedTargets = useMemo(
    () => resolveRunTargets(roster, chosenTargets),
    [chosenTargets, roster],
  );
  const targetRefusal = useMemo(
    () => resolveRunTargetRefusal(roster, chosenTargets),
    [chosenTargets, roster],
  );
  const providerByJudge = useMemo(
    () =>
      new Map(judgeSources.map((source) => [source.id, source.credentialProvider])),
    [judgeSources],
  );
  const submit = useMutation({
    mutationFn: () => submitDraftForReview(workspace, identity.userId),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.draftAuthoring(workspace.draftId, identity.userId),
      }),
  });
  const pickJudgeBackend = useCallback(
    (backend: string) => {
      setJudgeBackend(backend);
      setJudgeModel("");
      setJudgeEffort("");
      const matches = (vault.resources.credentials ?? []).filter(
        (credential) =>
          !credential.revokedAt &&
          credential.provider === providerByJudge.get(backend),
      );
      setJudgeCredentialId(selectPreferredCredential(matches)?.id ?? "");
    },
    [providerByJudge, vault.resources.credentials],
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
      sandboxProvider,
      start: run.start,
    });
    void request?.catch(() => undefined);
  }, [
    judgeBackend,
    judgeCredentialId,
    judgeEffort,
    judgeModel,
    judgeSources,
    roster,
    run,
    sandboxProvider,
    selectedTargets,
  ]);
  const active = run.job?.status === "pending" || run.job?.status === "running";
  useEffect(() => {
    const job = run.job;
    if (!job) {
      return;
    }
    const observed = `${job.id}:${job.status}`;
    if (refreshedJobState.current === observed) return;
    refreshedJobState.current = observed;
    void queryClient.invalidateQueries({
      queryKey: queryKeys.draftAuthoring(workspace.draftId, identity.userId),
    });
  }, [identity.userId, queryClient, run.job, workspace.draftId]);
  const canSubmit =
    capabilities.canWrite &&
    workspace.state === "draft" &&
    workspace.authorRunStatus === "completed" &&
    workspace.gatePassed;

  return (
    <section className="border-t border-border">
      <div className="flex items-center gap-2 px-3 pt-3">
        <span className="section-label">Run authored revision</span>
        <div className="flex-1" />
        {active ? (
          <Button
            variant="danger"
            disabled={run.isCancelling}
            onClick={() => void run.cancel().catch(() => undefined)}
          >
            {run.isCancelling ? "Cancelling…" : "Cancel"}
          </Button>
        ) : null}
        <Button
          variant="primary"
          disabled={!canSubmit || submit.isPending}
          title={
            workspace.state !== "draft"
              ? "This revision has already been submitted"
              : workspace.authorRunStatus !== "completed"
              ? "Run this exact authored revision before submitting"
              : canSubmit
                ? "Submit this revision for review"
                : "Validity gate must pass first"
          }
          onClick={() => void submit.mutateAsync().catch(() => undefined)}
        >
          {submit.isPending ? "Submitting…" : "Submit"}
        </Button>
      </div>
      {submit.error ? (
        <p role="alert" className="mx-3 mt-2 text-xs text-err">
          Submission failed: {submit.error.message}
        </p>
      ) : null}
      <EmptyRun
        agents={roster}
        target={chosenTargets?.[0] ?? null}
        onPickAgent={(name) => {
          const agent = roster.find((candidate) => candidate.name === name);
          if (!agent) return setChosenTargets([]);
          setChosenTargets([
            {
              harness: agent.name,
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
        onPickJudgeModel={(model) => {
          setJudgeModel(model);
          setJudgeEffort("");
        }}
        judgeEffort={judgeEffort}
        onPickJudgeEffort={setJudgeEffort}
        judgeChoices={(vault.resources.credentials ?? []) as readonly Credential[]}
        judgeSources={judgeSources as readonly JudgeSourceCatalog[]}
        onRun={start}
        disabled={
          selectedTargets.length === 0 ||
          active ||
          run.isStarting ||
          !run.canStart
        }
        status={run.job?.status}
        jobError={run.job?.lastError ?? null}
        unavailableReason={targetRefusal ?? run.unavailableReason}
      />
    </section>
  );
}
