"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type FormEvent, type ReactNode, useRef, useState } from "react";
import { z } from "zod";

import { RefinementAvailability } from "@/components/refinement-availability";
import { Button } from "@/components/ui/button";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  assertEvalPlanId, convertEvalPlan, createEvalPlan, deleteEvalPlan, EvalPlannerConflictError, fetchEvalPlan, fetchEvalPlans,
  type ConvertEvalPlanInput, type CreateEvalPlanInput, type DeleteEvalPlanInput, type EvalPlanDetail,
} from "@/data/eval-planner-client";
import {
  ARTIFACT_ID_PATTERN, EvalArtifactConflictError, refinementKeys, saveEvalPlanArtifact,
  type SaveEvalPlanArtifactRequest,
} from "@/data/refinement-client";
import { fetchTraceFolders, traceKeys } from "@/data/traces-client";
import { accessFailure } from "@/lib/benchmark-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { replaceUrl } from "@/lib/url-view";

import { artifactWriteFailure } from "../eval-artifact-write";
import { ConfiguredCatalogBrowser } from "./eval-planner-catalog";
import { EvalPlannerConversion } from "./eval-planner-conversion";
import { EvalPlannerPreviews } from "./eval-planner-previews";
import { ScopeEditor, ScopeSource, ScopeTray, useEvalPlannerScope, WriteFailure } from "./eval-planner-scope";
import { isApp } from "./eval-planner-scope-input";
import { EvalPlannerRepos, useRepoForms } from "./eval-planner-repos";
import { EvalPlannerSeeds } from "./eval-planner-seeds";
import { EvalPlannerTraces, type TraceSession } from "./eval-planner-traces";
import { CREATE, failureMessage as message, newPress, outdated, plannerKeys, receiptFor, uncertain, useDraftWrites } from "./eval-planner-writes";

const views = [
  ["catalog", "App Library"], ["plan", "Plan"], ["traces", "Traces"],
  ["convert", "Convert"], ["seeds", "Seeds"], ["previews", "Previews"],
] as const;
type View = (typeof views)[number][0];

/** Keep the section and guide parameters when changing the visible draft or view. */
function show(plan: string | null, view: View) {
  const params = new URLSearchParams(window.location.search);
  if (plan === null) params.delete("plan");
  else params.set("plan", plan);
  params.set("view", view);
  replaceUrl(`/tasks?${params}`);
}

/** Reject a malformed link before it can become a query or action target. */
function validId(id: string): boolean {
  try {
    assertEvalPlanId(id);
    return true;
  } catch {
    return false;
  }
}

/** A missing answer replaces cached draft content even on a live refresh. */
async function readDraft(id: string, signal: AbortSignal) {
  try {
    const result = await fetchEvalPlan(id, { signal });
    return result.plan.id === id ? result : null;
  } catch (error) {
    if (error instanceof DatasetRequestError && error.status === 404) return null;
    throw error;
  }
}

/** Show the owner's Planner section in Workspace, as a column so the scope tray can stick above its view. */
export function EvalPlannerWorkspace({ userId }: { userId: string }) {
  return (
    <section aria-label="Eval planner" data-docs-target="tasks-eval-planner" tabIndex={-1} className="flex min-w-0 flex-col gap-3">
      <RefinementAvailability userId={userId}>
        <Workspace key={userId} userId={userId} />
      </RefinementAvailability>
    </section>
  );
}

/** Observe the owner's list and selected draft separately from catalog searches. */
function Workspace({ userId }: { userId: string }) {
  const params = useSearchParams();
  const id = params.get("plan");
  const selected = id !== null && validId(id);
  const requested = params.get("view");
  const view: View = views.find(([value]) => value === requested)?.[0] ?? (id === null ? "catalog" : "plan");
  const planView = view === "plan" || view === "convert" || view === "seeds" || view === "previews";

  const client = useQueryClient();
  const { all: prefix, list: listKey, draft: draftKey } = plannerKeys(userId);
  const list = useQuery({ queryKey: listKey, queryFn: ({ signal }) => fetchEvalPlans({ signal }), retry: false });
  const draft = useQuery({
    queryKey: draftKey(id), enabled: selected, retry: false,
    queryFn: ({ signal }) => readDraft(id!, signal),
  });
  useLiveSubjects([liveSubject.refinementEvals(userId)], prefix);
  const plans = accessFailure(list.error) ? undefined : list.data?.plans;
  const missing = id !== null && (!selected || draft.data === null);
  const detail = selected && !missing && !accessFailure(draft.error) ? draft.data : undefined;
  const listReady = queryView(list, { keepsData: !accessFailure(list.error) }) === "content";
  useMarkContent(planView && listReady && (id === null || !!detail));

  const writes = useDraftWrites(userId);
  /** Read one draft again, held like a write; a failed read keeps the old copy, and a switch answers with another draft. */
  async function reread(plan: string) {
    if (!writes.claim(plan, "reload")) return undefined;
    try {
      const { isSuccess, data } = await draft.refetch();
      return isSuccess && data?.plan.id === plan ? data : undefined;
    } finally {
      writes.release(plan);
    }
  }
  const scope = useEvalPlannerScope({ detail, writes, reread });
  const held = detail !== undefined && detail !== null && writes.pending.has(detail.plan.id);
  const unapplied = scope?.unapplied ?? false;
  const [seedBrief, setSeedBrief] = useState<string | null>(null);
  const [recomputes, setRecomputes] = useState(() => new Map<string, FailedRecompute>());

  /** Keep one draft's failed recompute, or forget it. */
  function setRecompute(plan: string, failed?: FailedRecompute) {
    setRecomputes((old) => {
      const next = new Map(old);
      if (failed) next.set(plan, failed);
      else next.delete(plan);
      return next;
    });
  }

  /** Recompute the saved version; an unanswered press sends the same request again. */
  function recompute({ plan, version }: EvalPlanDetail) {
    if (!writes.claim(plan.id, "convert")) return;
    const last = recomputed && uncertain(recomputed.error) ? recomputed.body : undefined;
    setRecompute(plan.id);
    convert.mutate({ plan: plan.id, body: last ?? newPress(version) });
  }
  const convert = useMutation({
    mutationFn: async ({ plan, body }: { plan: string; body: ConvertEvalPlanInput }) => receiptFor(plan, await convertEvalPlan(plan, body)),
    retry: false,
    onSuccess: (receipt) => writes.install(receipt),
    onError: (error, { plan, body }) => {
      setRecompute(plan, { error, body });
      writes.refresh(plan);
    },
    onSettled: (_receipt, _error, { plan }) => writes.release(plan),
  });
  const failed = detail ? recomputes.get(detail.plan.id) : undefined;
  const met = (failed?.error instanceof EvalPlannerConflictError ? failed.error.conflict.version : undefined) ?? failed?.body.expected_version;
  // A failed recompute counts only until the draft moves past the version it met.
  const recomputed = detail && met !== undefined && detail.version <= met ? failed : undefined;

  const [creating, setCreating] = useState(false);
  const newDraft = creating || (view === "plan" && id === null);
  const repoForm = useRepoForms(newDraft ? CREATE : id ?? CREATE);
  const [name, setName] = useState("");
  const [denied, setDenied] = useState(false);
  const pendingCreates = useRef(new Map<string, CreateEvalPlanInput>());
  const [saves, setSaves] = useState(() => new Map<string, SaveState>());

  /** Forget the previous save for this draft. */
  function clearSave(plan: string) {
    setSaves((old) => {
      const next = new Map(old);
      next.delete(plan);
      return next;
    });
  }

  /** Stop an older read from restoring a draft the write found missing or deleted. */
  function discardDraft(plan: string) {
    clearSave(plan);
    const key = draftKey(plan);
    void client.cancelQueries({ queryKey: key, exact: true });
    client.setQueryData(key, null);
    void client.invalidateQueries({ queryKey: listKey });
  }

  const save = useMutation({
    mutationFn: ({ plan, body }: { plan: string; body: SaveEvalPlanArtifactRequest }) => saveEvalPlanArtifact(plan, body),
    retry: false,
    onSuccess: (receipt, { plan }) => {
      clearSave(plan);
      const key = draftKey(plan);
      if (!accessFailure(client.getQueryState(key)?.error)) {
        client.setQueryData<EvalPlanDetail | null>(key, (current) =>
          current && { ...current, plan: { ...current.plan, eval_artifact: receipt } },
        );
      }
      void client.invalidateQueries({ queryKey: refinementKeys.evalArtifactsAll(userId) });
    },
    onError: (error, { plan, body }) => {
      if (error instanceof DatasetRequestError && error.status === 404) {
        discardDraft(plan);
        return;
      }
      setSaves((old) => new Map(old).set(plan, { error, retry: uncertain(error) ? body : undefined }));
    },
    onSettled: (_receipt, _error, { plan }) => writes.release(plan),
  });
  const state = selected ? saves.get(id) : undefined;
  const remove = useMutation({
    mutationFn: ({ plan, body }: { plan: string; body: DeleteEvalPlanInput }) => deleteEvalPlan(plan, body),
    retry: false,
    onSettled: (_receipt, _error, { plan }) => writes.release(plan),
  });
  const deletion = remove.variables?.plan === id ? remove : undefined;

  /** Keep an unanswered create by name even when the owner closes the form. */
  async function requestDraft(name: string) {
    const requests = pendingCreates.current;
    const body = requests.get(name) ?? { name, request_id: crypto.randomUUID() };
    try {
      const result = await createEvalPlan(body);
      requests.delete(name);
      return result;
    } catch (error) {
      if (uncertain(error)) requests.set(name, body);
      else requests.delete(name);
      throw error;
    }
  }

  /** Open the newly created draft without waiting for the list notification. */
  function created(result: EvalPlanDetail, origin: string) {
    setCreating(false);
    setName("");
    writes.install(result, true);
    if (window.location.search === origin) show(result.plan.id, "plan");
  }

  /** Keep the confirmation alive if a live 404 unmounts the draft before the deletion answers. */
  function confirm(plan: string, version: number) {
    if (!writes.claim(plan, "delete")) return;
    const previous = deletion?.variables?.body;
    const replay = previous?.expected_version === version && deletion?.isError && uncertain(deletion.error);
    const body: DeleteEvalPlanInput = replay ? previous : {
      ...newPress(version), confirm: true,
    };
    remove.mutate({ plan, body }, {
      onError: (error) => {
        if (error instanceof DatasetRequestError && error.status === 404) {
          discardDraft(plan);
          remove.reset();
        }
      },
      onSuccess: () => {
        discardDraft(plan);
        if (new URLSearchParams(window.location.search).get("plan") === plan) show(null, "catalog");
      },
    });
  }

  /** Recheck the owner list before reviewing a conflicting create request. */
  async function reloadList() {
    if (!writes.claim(CREATE, "reload")) return false;
    try {
      return (await list.refetch()).isSuccess;
    } finally {
      writes.release(CREATE);
    }
  }

  if (denied) return <Failure text="Sign in to access your drafts and repositories." onRetry={async () => {
    const [plans, plan] = await Promise.all([list.refetch(), selected && draft.refetch()]);
    if (plans.isSuccess && (!plan || plan.isSuccess)) setDenied(false);
  }} />;

  return (
    <>
      <div className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
          <div role="group" aria-label="Eval planner views" className="flex flex-wrap gap-1">
            {views.map(([value, label]) => (
              <Button key={value} aria-pressed={value === view} variant="ghost"
                className={value === view ? "bg-accent-dim font-bold text-accent hover:bg-accent-dim hover:text-accent" : "font-bold"}
                onClick={() => {
                  if (view !== "previews") setSeedBrief(null);
                  show(id, value);
                }}>{label}</Button>
            ))}
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            {list.isPending && <span role="status" className="text-sm text-muted">Loading drafts…</span>}
            {plans?.length === 0 && id === null && <span className="text-sm text-muted">No drafts yet.</span>}
            {plans && (plans.length > 0 || id !== null) && (
              <select aria-label="Draft" className="input min-w-0 max-w-full text-sm" value={id ?? ""}
                onChange={(event) => show(event.target.value, view === "catalog" ? "plan" : view)}>
                <option value="" disabled>Choose a draft</option>
                {id && !plans.some((plan) => plan.id === id) && <option value={id}>{id}</option>}
                {plans.map((plan) => <option key={plan.id} value={plan.id}>{plan.name || plan.id}</option>)}
              </select>
            )}
            {!newDraft && <Button variant="secondary" onClick={() => setCreating(true)}>New draft</Button>}
          </div>
        </div>
        {list.isError && <Failure text={message(list.error)} onRetry={() => void list.refetch()} />}
        {newDraft && <NewDraft name={name} setName={setName} writes={writes} request={requestDraft} onCreate={created}
          onClose={() => {
            setCreating(false);
            if (view === "plan" && id === null) show(null, "catalog");
          }} />}
      </div>
      {newDraft && !accessFailure(list.error) && (
        <EvalPlannerRepos key={CREATE} userId={userId} name={name} form={repoForm} writes={writes}
          onCreate={created} onReload={reloadList} onDenied={() => setDenied(true)} />
      )}
      {scope && view !== "seeds" && view !== "previews" && <ScopeTray scope={scope} />}
      {!planView && id === null && listReady && <p className="text-sm text-muted">Choose a draft or create one to add to its scope.</p>}
      {view === "catalog" && (
        <ConfiguredCatalogBrowser userId={userId} listReady={listReady} entryAction={scope ? (entry) => isApp(entry) && (
          <ScopeSource scope={scope} action="Add to plan" item={{
            kind: "app", catalogId: entry.catalogId, label: entry.name || entry.catalogId,
          }} />
        ) : undefined} />
      )}
      {view === "traces" && (
        <Traces userId={userId} listReady={listReady} sessionAction={scope ? (workflowId, session) => (
          <ScopeSource scope={scope} action="Add session" item={{ kind: "session", workflowId, sessionId: session.id, label: session.title }} />
        ) : undefined} />
      )}
      {planView && id === null && (view !== "plan" || !!plans?.length) && <p className="text-sm text-muted">Choose a draft to inspect it.</p>}
      {missing && <Failure text="Draft not found." />}
      {selected && draft.isPending && <p role="status" className="text-sm text-muted">Loading draft…</p>}
      {selected && draft.isError && !missing && (
        <Failure text={message(draft.error)} onRetry={() => void draft.refetch()} />
      )}
      {view === "convert" && detail && recomputed && (
        <WriteFailure error={recomputed.error} onReload={async () => {
          if (await reread(detail.plan.id)) setRecompute(detail.plan.id);
        }} />
      )}
      {view === "convert" && detail && (
        <EvalPlannerConversion key={detail.plan.id} plan={detail.plan} busy={writes.pending.get(detail.plan.id) === "convert"}
          held={held || unapplied || outdated(recomputed?.error, detail.version)} onRecompute={() => recompute(detail)} />
      )}
      {view === "seeds" && detail && <EvalPlannerSeeds plan={detail.plan} onOpenSeedBrief={() => {
        setSeedBrief(detail.plan.id);
        show(id, "previews");
      }} />}
      {view === "previews" && detail && (
        <EvalPlannerPreviews key={seedBrief === detail.plan.id ? "seed" : "chosen"} userId={userId} planId={detail.plan.id} planVersion={detail.version}
          initialStage={seedBrief === detail.plan.id ? "seed_capture" : undefined} />
      )}
      {view === "plan" && detail && (
        <Draft key={detail.plan.id} detail={detail} state={state} deleteError={deletion?.error}
          onDelete={(version) => confirm(detail.plan.id, version)} busy={save.isPending || remove.isPending || held} scoping={unapplied}
          onSave={(scaffold) => {
            if (!writes.claim(detail.plan.id, "save")) return;
            save.mutate({ plan: detail.plan.id, body: state?.retry ?? { ...newPress(detail.version), include_scaffold: scaffold } });
          }}
          onReload={async () => {
            if (!await reread(detail.plan.id)) return false;
            deletion?.reset();
            clearSave(detail.plan.id);
            return true;
          }}
        />
      )}
      {view === "plan" && detail && !newDraft && (
        <EvalPlannerRepos key={`repos:${detail.plan.id}`} userId={userId} name={detail.plan.name} detail={detail} form={repoForm}
          writes={writes} onCreate={created} onReload={reread} onDenied={() => setDenied(true)} />
      )}
      {view === "plan" && scope && <ScopeEditor userId={userId} scope={scope} />}
    </>
  );
}

/** Choose an owned workflow and inspect its recorded sessions. */
function Traces({ userId, listReady, sessionAction }: {
  userId: string; listReady: boolean; sessionAction?: (workflowId: string, session: TraceSession) => ReactNode;
}) {
  const key = traceKeys.folders(userId);
  const folders = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolders(signal), retry: false });
  useLiveSubjects([liveSubject.traceFolders(userId)], key);
  const [choice, setChoice] = useState<string | null>(null);
  const owned = accessFailure(folders.error) ? [] : (folders.data ?? []).filter((folder) => folder.owner_id === userId);
  const workflowId = owned.some((folder) => folder.folder_id === choice) ? choice : owned[0]?.folder_id ?? null;
  useMarkContent(listReady && queryView(folders, { keepsData: !accessFailure(folders.error) }) === "content");

  return (
    <div className="grid min-w-0 gap-3">
      {folders.isPending && <p role="status" className="text-sm text-muted">Loading workflows…</p>}
      {folders.isError && <Failure text={message(folders.error)} onRetry={() => void folders.refetch()} />}
      {owned.length > 0 && (
        <label className="grid gap-1 text-sm">Workflow
          <select aria-label="Workflow" className="input max-w-full" value={workflowId ?? ""}
            onChange={(event) => setChoice(event.target.value)}>
            {owned.map((folder) => <option key={folder.folder_id} value={folder.folder_id}>{folder.name}</option>)}
          </select>
        </label>
      )}
      {!folders.isPending && (!folders.isError || owned.length > 0) && (
        <TraceSelection key={workflowId} userId={userId} workflowId={workflowId}
          sessionAction={workflowId && sessionAction ? (session) => sessionAction(workflowId, session) : undefined} />
      )}
    </div>
  );
}

/** Keep session selection local to the displayed workflow. */
function TraceSelection({ userId, workflowId, sessionAction }: {
  userId: string; workflowId: string | null; sessionAction?: (session: TraceSession) => ReactNode;
}) {
  const [session, setSession] = useState<string | null>(null);
  return (
    <>
      <EvalPlannerTraces userId={userId} workflowId={workflowId} selectedSessionId={session} onSelect={setSession}
        sessionAction={sessionAction} />
      {session && <p className="break-all text-sm text-accent">Selected session: {session}</p>}
    </>
  );
}

/** Create a blank draft from the owner's name for it. */
function NewDraft({ name, setName, writes, request, onCreate, onClose }: {
  name: string; setName: (value: string) => void; writes: ReturnType<typeof useDraftWrites>;
  request: (name: string) => Promise<EvalPlanDetail>;
  onCreate: (value: EvalPlanDetail, origin: string) => void;
  onClose: () => void;
}) {
  const busy = writes.pending.has(CREATE);
  const create = useMutation({ mutationFn: request, retry: false, onSettled: () => writes.release(CREATE) });

  /** Submit the trimmed name the owner entered. */
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || !writes.claim(CREATE, "blank")) return;
    const origin = window.location.search;
    create.mutate(name.trim(), {
      onSuccess: (result) => onCreate(result, origin),
    });
  }

  return (
    <form className="flex max-w-4xl flex-wrap items-center gap-2" onSubmit={submit}>
      <input aria-label="Draft name" className="input min-w-0 flex-1 text-sm" placeholder="Draft name"
        value={name} disabled={busy} onChange={(event) => setName(event.target.value)} />
      <Button variant="primary" disabled={busy || !name.trim()}>Create draft</Button>
      <Button type="button" variant="ghost" disabled={busy} onClick={onClose}>Cancel</Button>
      {create.isError && <Failure text={message(create.error)} />}
    </form>
  );
}

type FailedRecompute = { error: Error; body: ConvertEvalPlanInput };
type SaveState = { error: Error; retry?: SaveEvalPlanArtifactRequest };

const counts = z.array(z.unknown()).transform((items) => items.length);
const count = z.number().int().nonnegative();
const overview = z.object({
  graph: z.object({ nodes: counts, edges: counts }).nullish().catch(undefined),
  scope_profile: z.object({ preset: z.string().nullish() }).nullish().catch(undefined),
  conversion: z.object({ collector_count: count.optional(), gap_count: count.optional() }).nullish().catch(undefined),
  seed_plan: z.object({ collectors: counts.optional() }).nullish().catch(undefined),
  eval_artifact: z.object({ section: z.literal("eval-plans"), id: z.string(), revision: z.string() }).nullish().catch(undefined),
});

/** Count only fields the service reported. */
function quantity(value: number | undefined, label: string) {
  if (value === undefined) return null;
  return <span className="font-mono tabular-nums">{value} {label}{value === 1 ? "" : "s"}</span>;
}

/** Display the selected draft, its last receipt and version-bound actions. */
function Draft({ detail, state, busy, scoping, deleteError, onSave, onDelete, onReload }: {
  detail: EvalPlanDetail; state?: SaveState; busy: boolean; scoping: boolean; deleteError?: Error | null;
  onSave: (include: boolean) => void;
  onDelete: (version: number) => void; onReload: () => Promise<boolean>;
}) {
  const { plan, version } = detail;
  const info = overview.safeParse(plan).data;
  const receipt = info?.eval_artifact;
  const [scaffold, setScaffold] = useState(state?.retry?.include_scaffold ?? true);
  const [confirming, setConfirming] = useState<number | null>(null);
  const conflict = state?.error instanceof EvalArtifactConflictError ||
    (deleteError instanceof EvalPlannerConflictError && deleteError.conflict.error === "newer_version");

  /** A fresh read requires a new confirmation. */
  async function reload() {
    if (await onReload()) setConfirming(null);
  }

  return (
    <div className="surface-card grid min-w-0 gap-3 p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="min-w-0 break-words text-lg font-semibold">{plan.name || plan.id}</h2>
        <span className="font-mono text-sm text-muted">Version {version}</span>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-2 text-sm text-muted">
        {info?.scope_profile?.preset && <span>{info.scope_profile.preset}</span>}
        {quantity(info?.graph?.nodes, "node")}
        {quantity(info?.graph?.edges, "edge")}
        {quantity(info?.conversion?.collector_count ?? info?.seed_plan?.collectors, "collector")}
        {quantity(info?.conversion?.gap_count, "gap")}
      </div>
      {receipt && ARTIFACT_ID_PATTERN.test(receipt.id) && (
        <div className="grid min-w-0 gap-1 text-sm">
          <Link className="justify-self-start text-accent hover:underline"
            href={`/tasks?section=eval-library&view=artifacts&artifactSection=eval-plans&artifact=${encodeURIComponent(receipt.id)}`}>
            Open saved artifact
          </Link>
          <span className="break-all font-mono text-xs text-muted">{receipt.revision}</span>
        </div>
      )}
      {state?.error && <Failure text={artifactWriteFailure(state.error).message} />}
      {state?.retry && state.retry.expected_version !== version && (
        <p className="text-sm text-err">Retry uses version {state.retry.expected_version}.</p>
      )}
      {deleteError && <Failure text={message(deleteError)} />}
      {conflict && <Button className="justify-self-start" onClick={reload}>Reload draft</Button>}
      {!conflict && confirming === null && (
        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={state?.retry?.include_scaffold ?? scaffold}
              disabled={busy || !!state?.retry} onChange={(event) => setScaffold(event.target.checked)} />
            Include Builder scaffold
          </label>
          <Button variant={scoping ? "secondary" : "primary"} disabled={busy} onClick={() => onSave(scaffold)}>{state?.retry ? "Retry save" : "Save to library"}</Button>
          <Button variant="danger-soft" disabled={busy} onClick={() => setConfirming(version)}>Delete draft</Button>
        </div>
      )}
      {!conflict && confirming !== null && (
        <div role="group" aria-label="Confirm draft deletion" className="flex flex-wrap items-center gap-2">
          <p className="text-sm text-err">Delete {plan.name} version {confirming} permanently?</p>
          <Button variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancel</Button>
          <Button variant="danger" disabled={busy} onClick={() => onDelete(confirming)}>Confirm delete</Button>
        </div>
      )}
    </div>
  );
}
