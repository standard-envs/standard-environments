"use client";

import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { ForkToEditButton } from "@/components/fork-to-edit";
import { HarborChecks } from "@/components/harbor-checks";
import { EmptyRun, useRunSetupController } from "@/components/run-setup";
import { StateChip } from "@/components/state-chip";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { AuthorRunStatus } from "@/contracts";
import {
  AuthoringRequestError,
  fetchDraftBase,
  REVIEWED_VISIBILITIES,
  loadAppSelectionCatalog,
  loadDraftAuthoringWorkspace,
  replaceDraftAppSelection,
  savePrivateVersion,
  submitDraftForReview,
  writeDraftInstruction,
} from "@/data/authoring-client";
import { draftMutationKeys, queryKeys } from "@/data/hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { useExecutionLanes } from "@/data/run-groups-hooks";
import { useIdentity } from "@/lib/identity";
import { ModuleHost } from "@/modules/host";
import type { LayoutConfig } from "@/modules/types";

import { JobLogs } from "@/components/job-logs";

import { AppSelector } from "./app-selector";
import { HarborAuthoringEditor } from "./harbor-authoring-editor";
import { useMountedRef } from "@/lib/use-mounted";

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

export function DraftWorkbench({
  draftId,
  initialJobId,
}: {
  draftId: string;
  initialJobId?: string;
}) {
  // Staged Harbor edits and app choices are local until compiled or applied; Save version waits.
  const [harborStaged, setHarborStaged] = useState(false);
  const [appsStaged, setAppsStaged] = useState(false);
  const staged = harborStaged || appsStaged;
  const { identity, capabilities } = useIdentity();
  const queryClient = useQueryClient();
  const writeController = useRef<AbortController | undefined>(undefined);
  const selectionController = useRef<AbortController | undefined>(undefined);
  const queryKey = queryKeys.draftAuthoring(draftId, identity.userId);
  const workspace = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      loadDraftAuthoringWorkspace(draftId, signal),
    retry: false,
  });
  const people = usePersonNames(workspace.data ? [workspace.data.org] : []);
  // An edit landing mid-save would be a revision the saved version never held.
  const saving = useIsMutating({ mutationKey: draftMutationKeys.saveVersion(draftId) }) > 0;
  const catalog = useQuery({
    queryKey: queryKeys.appSelectionCatalog(identity.userId),
    queryFn: ({ signal }) => loadAppSelectionCatalog(signal),
    retry: false,
  });
  const selectApps = useMutation({
    mutationKey: draftMutationKeys.write(draftId),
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
        controller.signal,
      );
    },
    onSuccess: (updated) => queryClient.setQueryData(queryKey, updated),
  });
  const writeInstruction = useMutation({
    mutationKey: draftMutationKeys.write(draftId),
    mutationFn: async (instruction: string) => {
      if (!workspace.data) throw new Error("Draft workspace is not loaded");
      const controller = new AbortController();
      writeController.current = controller;
      return writeDraftInstruction(
        workspace.data,
        instruction,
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
    <div className="grid h-full grid-cols-1 grid-rows-[auto_1fr_auto] min-h-0 min-w-0 overflow-clip">
      <header className="workspace-header flex min-h-[45px] shrink-0 flex-wrap items-center gap-x-2.5 gap-y-1.5 px-3.5 py-1.5">
        <span className="whitespace-nowrap text-[13px] text-muted" title={rawTitle(draft.org, draft.name, people.data)}><OrgSlot org={draft.org} people={people.data} /></span>
        <span className="text-faint">/</span>
        <b className="whitespace-nowrap font-mono text-[12.5px] font-medium">{draft.name}</b>
        <StateChip state={draft.state} />
        <Chip title={draft.digest}>{draft.digest.slice(0, 13)}…</Chip>
        {/* Review finding shown invalid: a press runs the saved revision its card is keyed
            to, as "Run authored revision" does; only Save version waits on staged edits. */}
        <HarborChecks
          devUserId={identity.userId}
          subject={{ kind: "draft", id: draft.draftId, revisionId: draft.revisionId }}
        />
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
        <fieldset disabled={saving} className="contents">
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
            onStagedChange={setHarborStaged}
          />
          {catalog.data ? (
            <AppSelector
              key={`${draft.revisionId}:${draft.baseImageId ?? ""}:${draft.apps.map((app) => app.id).join(",")}`}
              catalog={catalog.data}
              selectedSlugs={draft.apps.map((app) => app.id)}
              initialBaseImageId={draft.baseImageId}
              pending={selectApps.isPending}
              onStagedChange={setAppsStaged}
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
        </fieldset>
        {selectApps.error ? (
          <p role="alert" className="m-3 rounded border border-err p-2 text-xs text-err">
            {selectApps.error instanceof AuthoringRequestError &&
            selectApps.error.status === 409 &&
            selectApps.error.currentRevisionId
              ? `Revision ${selectApps.error.currentRevisionId} is current. Reload before applying the selection.`
              : `App selection failed: ${selectApps.error.message}`}
          </p>
        ) : null}
        <DraftRunControls workspace={draft} initialJobId={initialJobId} staged={staged} />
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
  initialJobId,
  staged = false,
}: {
  initialJobId?: string;
  /** Harbor edits staged in the editor and not yet compiled; Save version waits. */
  staged?: boolean;
  workspace: import("@/data/authoring-client").DraftAuthoringWorkspace;
}) {
  const { identity, capabilities } = useIdentity();
  const queryClient = useQueryClient();
  const router = useRouter();
  const refreshedJobState = useRef<string | null>(null);
  const setup = useRunSetupController(
    { draftId: workspace.draftId, revisionId: workspace.revisionId },
    identity.userId,
    initialJobId,
  );
  const {
    run,
    picker,
    agentsLoading,
    agentsError,
    loadAgentModels,
    vaultCredentials,
    endpoints,
    judgeChoices,
    judgeSources,
    judgeCatalogLoading,
    judgeCatalogError,
    retryJudgeCatalog,
    judgeCredentialsLoading,
    judgeCredentialsError,
    retryJudgeCredentials,
    chosenTargets,
    selectedTargets,
    targetRefusal,
    sandboxProvider,
    setSandboxProvider,
    sandboxDiskGb,
    setSandboxDiskGb,
    judgeBackend,
    pickJudgeBackend,
    judgeModel,
    pickJudgeModel,
    judgeEffort,
    setJudgeEffort,
    judgeCredentialId,
    setJudgeCredentialId,
    setTarget,
    setCredentialListings,
    start,
  } = setup;
  const submit = useMutation({
    mutationFn: () => submitDraftForReview(workspace),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.draftAuthoring(workspace.draftId, identity.userId),
      }),
  });
  /* A new task, a fork, or the caller's own private task saves with no review; an
     edit of a public task goes through Submit, and a shared one is forked first. */
  const base = useQuery({
    queryKey: ["draft-base", workspace.baseTaskId ?? "", identity.userId],
    queryFn: ({ signal }) => fetchDraftBase(workspace.baseTaskId as string, signal),
    enabled: workspace.baseTaskId !== null,
  });
  const savesPrivately =
    workspace.baseTaskId === null ||
    (base.data?.visibility === "private" && (base.data.contributorId === identity.userId || base.data.canSavePrivate === true));
  const reviewed = base.data !== undefined && REVIEWED_VISIBILITIES.has(base.data.visibility);
  // Private saves require the author or an explicit benchmark Edit grant.
  const ownDraft = workspace.contributorId === identity.userId || base.data?.canSavePrivate === true;
  // The base decides the button, so none is offered until it is known; a failed
  // refetch keeps the base it already read.
  const baseKnown = workspace.baseTaskId === null || base.data !== undefined;
  // Reviewed: the hook-level onSuccess outlives the page, so it navigates only while
  // mounted. The save is not aborted: aborting the POST would not stop the server
  // minting the version, only lose the response and the cache invalidations below.
  const mounted = useMountedRef();
  // A write still landing would make the minted revision miss it; wait for it.
  const writing = useIsMutating({ mutationKey: draftMutationKeys.write(workspace.draftId) }) > 0;
  const save = useMutation({
    mutationKey: draftMutationKeys.saveVersion(workspace.draftId),
    mutationFn: () => savePrivateVersion(workspace),
    onSuccess: (taskId) => {
      // The version this draft replaced is superseded, so its cached Edit is stale.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.previewWorkspace(workspace.baseTaskId ?? undefined, identity.userId),
      });
      void queryClient.invalidateQueries({ queryKey: ["tasks", identity.userId] });
      void queryClient.invalidateQueries({ queryKey: ["custom-benchmarks", identity.userId] });
      if (mounted.current) router.push(`/tasks/${taskId}`);
    },
  });
  const active = run.job?.status === "pending" || run.job?.status === "running";
  const executionLanes = useExecutionLanes(identity.userId, { watchChanges: !active });
  useEffect(() => {
    const job = run.job;
    if (!job) {
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.set("job", job.id);
    window.history.replaceState(null, "", url);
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
        {initialJobId ? (
          <Button variant="ghost" onClick={() => router.replace(`/tasks/drafts/${workspace.draftId}`)}>
            New run
          </Button>
        ) : null}
        {active ? (
          <Button
            variant="danger"
            disabled={run.isCancelling}
            onClick={() => void run.cancel().catch(() => undefined)}
          >
            {run.isCancelling ? "Cancelling…" : "Cancel"}
          </Button>
        ) : null}
        {!baseKnown ? (
          <Button variant="primary" disabled>
            Checking…
          </Button>
        ) : savesPrivately ? (
          <Button
            variant="primary"
            disabled={
              !ownDraft ||
              !capabilities.canWrite ||
              workspace.state !== "draft" ||
              save.isPending ||
              writing ||
              staged
            }
            title={
              !ownDraft
                ? "Only this draft's author can save it"
                : staged
                ? "Save or discard the staged Harbor and app changes first"
                : "Save this revision as your task's next private version; nothing private is reviewed"
            }
            onClick={() => {
              // Read at click time: the blur that flushes typed text starts its write
              // in the same gesture, before `writing` can re-render this button.
              if (queryClient.isMutating({ mutationKey: draftMutationKeys.write(workspace.draftId) }) > 0) return;
              void save.mutateAsync().catch(() => undefined);
            }}
          >
            {save.isPending ? "Saving…" : "Save version"}
          </Button>
        ) : !reviewed ? (
          <ForkToEditButton taskId={workspace.baseTaskId as string} />
        ) : (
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
        )}
      </div>
      {base.error ? (
        <p role="alert" className="mx-3 mt-2 text-xs text-err">
          Could not load the task this draft edits: {base.error.message}{" "}
          <button type="button" className="underline" onClick={() => void base.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {save.error ? (
        <p role="alert" className="mx-3 mt-2 text-xs text-err">
          Save failed: {save.error.message}
        </p>
      ) : null}
      {submit.error ? (
        <p role="alert" className="mx-3 mt-2 text-xs text-err">
          Submission failed: {submit.error.message}
        </p>
      ) : null}
      {run.job ? <JobLogs jobId={run.job.id} terminal={!active} /> : null}
      <EmptyRun
        picker={picker}
        agentsLoading={agentsLoading}
        agentsError={agentsError}
        target={chosenTargets?.[0] ?? null}
        onTargetChange={setTarget}
        onCredentialListingsChange={setCredentialListings}
        loadAgentModels={loadAgentModels}
        devUserId={identity.userId}
        credentials={vaultCredentials}
        endpoints={endpoints}
        sandboxProvider={sandboxProvider}
        onPickSandbox={setSandboxProvider}
        sandboxDiskGb={sandboxDiskGb}
        onPickSandboxDiskGb={setSandboxDiskGb}
        // A draft subject is never ReviewState.ACCEPTED, so a lane that
        // refuses drafts (229d, derived from the registry) is not offered.
        lanes={(executionLanes.data?.lanes ?? []).filter(
          (lane) => lane.acceptsDrafts,
        )}
        lanesLoading={executionLanes.isPending}
        lanesError={executionLanes.error}
        readinessRecheck={{
          disabled: executionLanes.isFetching,
          onRecheck: /** Fetch current lane verdicts for the draft picker. */ () => void executionLanes.refetch(),
        }}
        judgeCredentialId={judgeCredentialId}
        onPickJudgeCredential={setJudgeCredentialId}
        judgeBackend={judgeBackend}
        onPickJudgeBackend={pickJudgeBackend}
        judgeModel={judgeModel}
        onPickJudgeModel={pickJudgeModel}
        judgeEffort={judgeEffort}
        onPickJudgeEffort={setJudgeEffort}
        judgeChoices={judgeChoices}
        judgeSources={judgeSources}
        judgeCatalogLoading={judgeCatalogLoading}
        judgeCatalogError={judgeCatalogError}
        onRetryJudgeCatalog={() => void retryJudgeCatalog()}
        judgeCredentialsLoading={judgeCredentialsLoading}
        judgeCredentialsError={judgeCredentialsError}
        onRetryJudgeCredentials={() => void retryJudgeCredentials()}
        onRun={start}
        disabled={
          selectedTargets.length === 0 ||
          Boolean(targetRefusal) ||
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
