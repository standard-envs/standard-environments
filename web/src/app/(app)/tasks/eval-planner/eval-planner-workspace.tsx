"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";

import { RefinementAvailability } from "@/components/refinement-availability";
import { Button } from "@/components/ui/button";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  assertEvalPlanId, convertEvalPlan, createEvalPlan, deleteEvalPlan, EvalPlannerConflictError, fetchEvalPlan, fetchEvalPlans,
  type ConvertEvalPlanInput, type CreateEvalPlanInput, type DeleteEvalPlanInput, type EvalPlanDetail, type EvalPlansResponse,
} from "@/data/eval-planner-client";
import { refinementKeys, saveEvalPlanArtifact, type SaveEvalPlanArtifactRequest } from "@/data/refinement-client";
import { fetchTraceFolders, traceKeys } from "@/data/traces-client";
import { accessFailure } from "@/lib/benchmark-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { replaceUrl } from "@/lib/url-view";

import { tasksSectionHref } from "../tasks-sections";
import { PlannerCanvas } from "./canvas/planner-canvas";
import { catalogQuery, ConfiguredCatalogBrowser } from "./eval-planner-catalog";
import { EvalPlannerConversion } from "./eval-planner-conversion";
import { EvalPlannerHeader, PlanActions, PlanNotice, summarize, viewFrom, type SaveState, type View } from "./eval-planner-header";
import { EvalPlannerPreviews } from "./eval-planner-previews";
import { ScopeEditor, ScopeSource, ScopeTray, useEvalPlannerScope, WriteFailure } from "./eval-planner-scope";
import { isApp } from "./eval-planner-scope-input";
import { EvalPlannerRepos, useRepoForms } from "./eval-planner-repos";
import { EvalPlannerSeeds } from "./eval-planner-seeds";
import { EvalPlannerTraces, type TraceSession } from "./eval-planner-traces";
import { CREATE, failureMessage as message, newPress, outdated, plannerKeys, receiptFor, uncertain, useDraftWrites } from "./eval-planner-writes";

/** What the header opened under itself: the new-plan form, or one plan's sources. */
type Panel = { kind: "new" } | { kind: "sources"; plan: string };
/** A brief asked for by name; `press` tells a repeated request from the last one. */
type BriefRequest = { plan: string; stage: "deep_scan" | "seed_capture"; press: number };

/** Keep the section and guide parameters when changing the visible plan or view. */
function show(plan: string | null, view?: View) {
  const params = new URLSearchParams(window.location.search);
  if (plan === null) params.delete("plan");
  else params.set("plan", plan);
  if (view) params.set("view", view);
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

/** Show the owner's Planner section in Workspace, as a column that a canvas can fill and the scope tray can stick in. */
export function EvalPlannerWorkspace({ userId }: { userId: string }) {
  return (
    <section aria-label="Eval planner" data-docs-target="tasks-eval-planner" tabIndex={-1} className="flex min-h-0 min-w-0 flex-1 flex-col gap-3">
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
  const empty = id === null && !list.isPending && !plans?.length;
  const view = empty ? "catalog" : viewFrom(params.get("view"));
  useMarkContent(view !== "catalog" && listReady && !!detail);
  const catalog = useQuery(catalogQuery(userId));

  const [panel, setPanel] = useState<Panel | null>(null);
  const creating = panel?.kind === "new";
  // The service lists the newest plan first. Its ID goes in the URL, so a later reorder cannot swap the open plan.
  const newest = id === null && !creating ? plans?.[0]?.id : undefined;
  useEffect(() => {
    // A plan just created is in the URL before useSearchParams returns it.
    if (newest !== undefined && !new URLSearchParams(window.location.search).has("plan")) show(newest);
  }, [newest]);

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
  const [brief, setBrief] = useState<BriefRequest | null>(null);
  const [showExcluded, setShowExcluded] = useState(false);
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

  const repoForm = useRepoForms(creating ? CREATE : id ?? CREATE);
  const [name, setName] = useState("");
  const [denied, setDenied] = useState(false);
  const pendingCreates = useRef(new Map<string, CreateEvalPlanInput>());
  const [saves, setSaves] = useState(() => new Map<string, SaveState>());
  const [handedOff, setHandedOff] = useState<string | null>(null);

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
    void client.cancelQueries({ queryKey: listKey, exact: true });
    client.setQueryData<EvalPlansResponse>(listKey, (old) => old && { ...old, plans: old.plans.filter((row) => row.id !== plan) });
    void client.invalidateQueries({ queryKey: listKey });
  }

  const save = useMutation({
    mutationFn: ({ plan, body }: { plan: string; body: SaveEvalPlanArtifactRequest; builder: boolean }) => saveEvalPlanArtifact(plan, body),
    retry: false,
    onSuccess: (receipt, { plan, builder }) => {
      clearSave(plan);
      setHandedOff(builder ? plan : null);
      const key = draftKey(plan);
      if (!accessFailure(client.getQueryState(key)?.error)) {
        client.setQueryData<EvalPlanDetail | null>(key, (current) =>
          current && { ...current, plan: { ...current.plan, eval_artifact: receipt } },
        );
      }
      void client.invalidateQueries({ queryKey: refinementKeys.evalArtifactsAll(userId) });
    },
    onError: (error, { plan, body, builder }) => {
      if (error instanceof DatasetRequestError && error.status === 404) {
        discardDraft(plan);
        return;
      }
      setSaves((old) => new Map(old).set(plan, { error, retry: uncertain(error) ? body : undefined, builder }));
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
    setPanel((old) => old?.kind === "new" ? null : old);
    setName("");
    writes.install(result, true);
    if (window.location.search === origin) show(result.plan.id, "scope");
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
        if (new URLSearchParams(window.location.search).get("plan") === plan) show(null, "scope");
      },
    });
  }

  /** Save a snapshot with its builder scaffold, or repeat the one whose reply was lost. */
  function saveToEvals({ plan, version }: EvalPlanDetail, builder: boolean) {
    if (!writes.claim(plan.id, "save")) return;
    save.mutate({ plan: plan.id, builder, body: state?.retry ?? { ...newPress(version), include_scaffold: true } });
  }

  /** Open one stage of the plan's brief in Rehearse & Export. */
  function openBrief(plan: string, stage: BriefRequest["stage"]) {
    setBrief((old) => ({ plan, stage, press: (old?.press ?? 0) + 1 }));
    show(plan, "export");
  }

  const sourcesForm: typeof repoForm = {
    ...repoForm,
    /** A finished rescan closes the sources it was started from, leaving the notice. */
    setSuccess(value) {
      repoForm.setSuccess(value);
      setPanel((old) => old?.kind === "sources" && old.plan === id ? null : old);
    },
  };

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

  const sourcesOpen = panel?.kind === "sources" && panel.plan === id;
  const scanned = detail && repoForm.success?.id === detail.plan.id && repoForm.success.version === detail.version
    ? summarize(detail.plan) : undefined;
  const warnings = Array.isArray(detail?.warnings) ? detail.warnings.filter((text) => typeof text === "string") : [];
  const asked = detail && brief?.plan === detail.plan.id ? brief : undefined;

  return (
    <>
      <EvalPlannerHeader plans={plans} loading={list.isPending} id={id} detail={detail ?? undefined} view={view} empty={empty}
        catalogTotal={catalog.data?.counts?.total_indexed} creating={creating} onNew={() => setPanel({ kind: "new" })}
        onPlan={(plan) => show(plan, view)}
        onView={(next) => {
          if (view !== "export") setBrief(null);
          show(id, next);
        }}
        actions={detail && (
          <PlanActions key={detail.plan.id} detail={detail} state={state} deleteError={deletion?.error} scoping={unapplied}
            busy={save.isPending || remove.isPending || held} sourcesOpen={sourcesOpen} scanning={writes.pending.get(detail.plan.id) === "scan"}
            onSources={() => setPanel(sourcesOpen ? null : { kind: "sources", plan: detail.plan.id })}
            onBrief={() => openBrief(detail.plan.id, "deep_scan")}
            onSave={(builder) => saveToEvals(detail, builder)}
            onDelete={(version) => confirm(detail.plan.id, version)}
            onReload={async () => {
              if (!await reread(detail.plan.id)) return false;
              deletion?.reset();
              clearSave(detail.plan.id);
              return true;
            }} />
        )}>
        {list.isError && <Failure text={message(list.error)} onRetry={() => void list.refetch()} />}
        {scanned && detail && (
          <PlanNotice onDismiss={() => repoForm.setSuccess(undefined)}>
            Scanned {scanned.sources.length} {scanned.sources.length === 1 ? "repository" : "repositories"} into “{detail.plan.name || detail.plan.id}”
            {" "}({scanned.inScope} in scope, {scanned.total - scanned.inScope} excluded).
            {warnings.length > 0 && (
              <ul className="max-h-32 overflow-y-auto text-warn">{warnings.map((text, index) => <li key={index} className="break-all">{text}</li>)}</ul>
            )}
          </PlanNotice>
        )}
        {detail && handedOff === detail.plan.id && (
          <PlanNotice onDismiss={() => setHandedOff(null)}>
            Saved for Eval Builder. Choose this plan in a workflow round’s eval form.{" "}
            <Link className="text-accent underline" href={tasksSectionHref("workflows")}>Open Workflows</Link>
          </PlanNotice>
        )}
        {creating && <NewDraft name={name} setName={setName} writes={writes} request={requestDraft} onCreate={created} onClose={() => setPanel(null)} />}
      </EvalPlannerHeader>
      {creating && !accessFailure(list.error) && (
        <EvalPlannerRepos key={CREATE} userId={userId} name={name} form={repoForm} writes={writes}
          onCreate={created} onReload={reloadList} onDenied={() => setDenied(true)} />
      )}
      {sourcesOpen && detail && (
        <EvalPlannerRepos key={`repos:${detail.plan.id}`} userId={userId} name={detail.plan.name} detail={detail} form={sourcesForm}
          writes={writes} onCreate={created} onReload={reread} onDenied={() => setDenied(true)} />
      )}
      {missing && <Failure text="Plan not found." />}
      {selected && draft.isPending && <p role="status" className="text-sm text-muted">Loading plan…</p>}
      {selected && draft.isError && !missing && (
        <Failure text={message(draft.error)} onRetry={() => void draft.refetch()} />
      )}
      {scope && (view === "scope" || view === "convert" || view === "catalog") && <ScopeTray scope={scope} />}
      {view === "catalog" && (
        <ConfiguredCatalogBrowser userId={userId} listReady={listReady} entryAction={scope ? (entry) => isApp(entry) && (
          <ScopeSource scope={scope} action="Add to plan" item={{
            kind: "app", catalogId: entry.catalogId, label: entry.name || entry.catalogId,
          }} />
        ) : undefined} />
      )}
      {view === "scope" && scope && (
        <>
          <ScopeEditor userId={userId} scope={scope} />
          <section aria-label="Recorded sessions" className="surface-card grid min-w-0 gap-3 p-5">
            <h2 className="text-sm font-semibold">Recorded sessions</h2>
            <Traces userId={userId} sessionAction={(workflowId, session) => (
              <ScopeSource scope={scope} action="Add session" item={{ kind: "session", workflowId, sessionId: session.id, label: session.title }} />
            )} />
          </section>
        </>
      )}
      {view === "canvas" && detail && (
        <PlannerCanvas key={detail.plan.id} plan={detail.plan} showExcluded={showExcluded} onShowExcluded={setShowExcluded} />
      )}
      {view === "convert" && detail && recomputed && (
        <WriteFailure error={recomputed.error} onReload={async () => {
          if (await reread(detail.plan.id)) setRecompute(detail.plan.id);
        }} />
      )}
      {view === "convert" && detail && (
        <EvalPlannerConversion key={detail.plan.id} plan={detail.plan} busy={writes.pending.get(detail.plan.id) === "convert"}
          held={held || unapplied || outdated(recomputed?.error, detail.version)} onRecompute={() => recompute(detail)}
          planVersion={detail.version} writes={writes} onReload={() => { void reread(detail.plan.id); }} />
      )}
      {view === "seeds" && detail && <EvalPlannerSeeds plan={detail.plan} onOpenSeedBrief={() => openBrief(detail.plan.id, "seed_capture")} />}
      {view === "export" && detail && (
        <EvalPlannerPreviews key={asked ? `brief:${asked.press}` : "chosen"} userId={userId} planId={detail.plan.id} planVersion={detail.version}
          initialStage={asked?.stage} />
      )}
    </>
  );
}

/** Choose an owned workflow and inspect its recorded sessions. */
function Traces({ userId, sessionAction }: {
  userId: string; sessionAction: (workflowId: string, session: TraceSession) => ReactNode;
}) {
  const key = traceKeys.folders(userId);
  const folders = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolders(signal), retry: false });
  useLiveSubjects([liveSubject.traceFolders(userId)], key);
  const [choice, setChoice] = useState<string | null>(null);
  const owned = accessFailure(folders.error) ? [] : (folders.data ?? []).filter((folder) => folder.owner_id === userId);
  const workflowId = owned.some((folder) => folder.folder_id === choice) ? choice : owned[0]?.folder_id ?? null;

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
          sessionAction={workflowId ? (session) => sessionAction(workflowId, session) : undefined} />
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

/** Create a blank plan from the owner's name for it. */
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
      <input aria-label="Plan name" className="input min-w-0 flex-1 text-sm" placeholder="Plan name"
        value={name} disabled={busy} onChange={(event) => setName(event.target.value)} />
      <Button variant="primary" disabled={busy || !name.trim()}>Create plan</Button>
      <Button type="button" variant="ghost" disabled={busy} onClick={onClose}>Cancel</Button>
      {create.isError && <Failure text={message(create.error)} />}
    </form>
  );
}

type FailedRecompute = { error: Error; body: ConvertEvalPlanInput };
