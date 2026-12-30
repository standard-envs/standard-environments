"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { Failure, refusalOf, SwitchedOn } from "@/components/workflow-refinement";
import { lanesOf, useRunPages } from "@/components/workflow-runs";
import { DatasetRequestError } from "@/data/dataset-client";
import { refinementKeys, startCustomRefinement } from "@/data/refinement-client";
import { repositoryForLane, type TraceFolderDetail } from "@/data/traces-client";
import { useLeaveGuard } from "@/lib/use-leave-guard";
import { formatRelative } from "@/lib/utils";

import { tasksSectionHref } from "../../../tasks-sections";
import { workflowHref } from "../../workflow-addresses";
import { WorkflowFolder } from "../workflow-page";
import { keepDraft, type RefinementDraft, restoreDraft, untouched } from "./refine-draft";

const LEAVE = "What you typed stays in this tab until you close it. Leave the form?";

/** The typed fields, in the order the form shows them, with example placeholders. */
const FIELDS = [
  ["wrong", "What went wrong", "the lead gave lanes tasks that were too hard; lanes stopped without reporting back"],
  ["goal", "Goal", "refine the plugin from this run's failures"],
  ["notes", "Notes", "Optional context or constraints"],
] as const;

/** The page that starts a custom refinement of one workflow, for its owner. */
export function RefineFormView({ workflowId, draftWorkflowId }: {
  workflowId: string;
  /** The workflow ID as written in the link that opened the draft. */
  draftWorkflowId: string;
}) {
  return (
    <WorkflowFolder workflowId={workflowId}>
      {/** The form, for the workflow's owner. */ (folder, userId, failed) => (
        <div className="mx-auto w-full max-w-3xl">
          <header className="space-y-1.5 border-b border-border px-4 py-3">
            <WorkflowCrumbs
              items={[
                { label: "Workflows", href: tasksSectionHref("workflows") },
                { label: folder.name, href: workflowHref(workflowId) },
              ]}
            />
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-[15px] font-medium">Start a refinement</h1>
            </div>
          </header>
          <div className="space-y-3 p-4">
            {failed}
            {folder.owner_id === userId ? (
              <SwitchedOn plugin="workflow-refinement">
                <Form
                  key={`${userId} ${draftWorkflowId}`}
                  userId={userId}
                  workflowId={workflowId}
                  draftWorkflowId={draftWorkflowId}
                  refinement={folder.refinement}
                />
              </SwitchedOn>
            ) : (
              <Failure text="Only the workflow's owner can start a refinement." />
            )}
          </div>
        </div>
      )}
    </WorkflowFolder>
  );
}

/** What a refused or unanswered start says. */
function failureOf(error: unknown): string {
  if (error instanceof DatasetRequestError && error.status === 404) return "This run was not found.";
  const said = refusalOf(error);
  return said.charAt(0).toUpperCase() + said.slice(1);
}

/** The picker's value for one run: its lane and folder, whatever they hold. */
function runValue(lane: string, folder: string): string {
  return JSON.stringify([lane, folder]);
}

/** The run, the typed words and Start. */
function Form({ userId, workflowId, draftWorkflowId, refinement }: {
  userId: string;
  workflowId: string;
  draftWorkflowId: string;
  refinement: TraceFolderDetail["refinement"];
}) {
  const [draft, setDraft] = useState(/** What the tab kept. */ () => restoreDraft(userId, draftWorkflowId));
  const [interacted, setInteracted] = useState(false);
  /** Change what is kept. */
  const change = (patch: Partial<RefinementDraft>) => setDraft((was) => keepDraft(userId, draftWorkflowId, { ...was, ...patch }));
  const list = useRunPages(workflowId, userId, true);
  const router = useRouter();
  const client = useQueryClient();
  const picked = draft.run;
  const repository = picked ? repositoryForLane(refinement, picked.lane) : null;
  const start = useMutation({
    mutationFn: /** Send what is typed, under this opening's id. */ () => {
      const { id, goal, wrong, notes } = draft;
      return startCustomRefinement(workflowId, { id, lane: picked?.lane ?? "", run: picked?.folder ?? "", goal, wrong, notes });
    },
    onSuccess: /** Take a new id, reread the list and go to the workflow. */ () => {
      // Review note: the typed text stays on purpose, as planned. Only the id changes,
      // so the next start is another refinement.
      change({ id: crypto.randomUUID() });
      void client.invalidateQueries({ queryKey: refinementKeys.custom(userId, workflowId) });
      router.push(workflowHref(workflowId));
    },
  });
  // An answered start holds the form until the next page replaces it.
  // Review note: it needs no reset. The router keeps no left page mounted, so Back opens a new form.
  const starting = start.isPending || start.isSuccess;
  const conflict = start.isError && start.error instanceof DatasetRequestError && start.error.status === 409;
  const typed = FIELDS.some(([field]) => draft[field] !== "");
  useLeaveGuard(typed && !start.isSuccess, LEAVE);

  /** Start a fresh draft with the current run and text, clearing the conflict error. */
  function startAgain() {
    if (starting) return;
    change({ id: crypto.randomUUID() });
    start.reset();
  }

  /** Reset the run, typed fields, error, and draft id back to an untouched form. */
  function startOver() {
    if (starting) return;
    start.reset();
    setInteracted(false);
    setDraft(keepDraft(userId, draftWorkflowId, untouched()));
  }

  const runs = (list.data?.pages.flatMap((page) => page.runs) ?? []).filter((run) => run.ended_at !== null);
  // A run picked from a row of the list may be on a page not read yet.
  const listed = runs.some((run) => run.lane === picked?.lane && run.folder === picked.folder);
  const asked = draft.wrong.trim() !== "" || draft.goal.trim() !== "";
  const ready = repository !== null && picked !== null && asked;
  let hint = null;
  if (picked && repository === null) {
    hint = <p className="text-[11.5px] text-warn">Link a repository to the workflow or this lane first.</p>;
  } else if (!asked) {
    hint = (
      <p className={interacted ? "text-[11.5px] text-warn" : "text-[11.5px] text-muted"}>
        Say what went wrong, or give a goal.
      </p>
    );
  }

  return (
    <form
      className="surface-card space-y-3 p-4"
      onSubmit={/** Start, once the form is ready. */ (event) => {
        event.preventDefault();
        if (!asked) setInteracted(true);
        if (ready && !starting) start.mutate();
      }}
    >
      <label className="block space-y-1 text-[12px] text-muted">
        <span className="block">Run</span>
        <select
          className="input max-w-full text-[12px]"
          value={picked ? runValue(picked.lane, picked.folder) : ""}
          onChange={/** Keep the picked run. */ (event) => {
            const run = runs.find((each) => runValue(each.lane, each.folder) === event.target.value);
            if (run) change({ run: { lane: run.lane, folder: run.folder, name: run.name } });
          }}
        >
          <option value="" disabled>
            Choose a run
          </option>
          {picked && !listed ? (
            <option value={runValue(picked.lane, picked.folder)}>
              {picked.lane} · {picked.name}
            </option>
          ) : null}
          {lanesOf(runs).map((lane) => (
            <optgroup key={lane.name} label={lane.name}>
              {lane.runs.map((run) => (
                <option key={run.run_id} value={runValue(run.lane, run.folder)}>
                  {lane.name} · {run.name}
                  {run.ended_at ? ` · ${formatRelative(run.ended_at)}` : ""}
                </option>
              ))}
            </optgroup>
          ))}
        </select>
      </label>
      {!list.data ? (
        list.isError ? (
          <Failure text="Could not load this workflow's runs." onRetry={/** Read the runs again. */ () => void list.refetch()} />
        ) : (
          <p className="font-mono text-[11px] text-faint">Loading runs…</p>
        )
      ) : runs.length === 0 && !list.hasNextPage ? (
        <p className="font-mono text-[11px] text-faint">No finished runs yet.</p>
      ) : null}
      {list.hasNextPage ? (
        <button type="button" className="button-secondary" disabled={list.isFetchingNextPage} onClick={/** Read the next page of runs. */ () => void list.fetchNextPage()}>
          Show more runs
        </button>
      ) : null}
      {picked ? (
        <dl className="text-[12px]">
          <dt className="text-muted">Repository</dt>
          <dd className="break-words font-mono">
            {repository ? `${repository.full_name} · ${repository.folder || "whole repository"}` : "None linked"}
          </dd>
        </dl>
      ) : null}
      {FIELDS.map(([field, label, placeholder]) => (
        <label key={field} className="block space-y-1 text-[12px] text-muted">
          <span className="block">{label}</span>
          <textarea
            className="input min-h-20 w-full text-[12px]"
            placeholder={placeholder}
            value={draft[field]}
            onChange={/** Keep what is typed. */ (event) => {
              setInteracted(true);
              change({ [field]: event.target.value });
            }}
          />
        </label>
      ))}
      <MachineCost id="refine-cost" what="Starting a refinement" />
      {start.isError ? <p role="alert" className="text-[12px] text-err"><CreditRefusalText text={failureOf(start.error)} /></p> : null}
      <div className="flex flex-wrap items-center gap-3">
        <button type="submit" className="button-primary" disabled={!ready || starting} aria-describedby="refine-cost">
          {starting ? "Starting…" : "Start"}
        </button>
        <button type="button" className="button-secondary" disabled={starting} onClick={startOver}>
          Start over
        </button>
        {conflict ? (
          <button type="button" className="button-secondary" disabled={starting} onClick={startAgain}>
            Start again
          </button>
        ) : null}
        {hint}
      </div>
    </form>
  );
}
