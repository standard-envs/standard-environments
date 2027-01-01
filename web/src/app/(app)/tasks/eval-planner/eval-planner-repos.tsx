import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { z } from "zod";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { useRepoSources } from "@/components/repo-imports";
import { Button } from "@/components/ui/button";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  assertEvalPlanId, createEvalPlan, evalPlanSourceInputSchema, EvalPlannerConflictError, rescanEvalPlan,
  type EvalPlanDetail, type EvalPlanSourceInput, type RescanEvalPlanInput,
} from "@/data/eval-planner-client";
import { accessFailure } from "@/lib/benchmark-query";
import { restoreVisibleFocus, trapTab } from "@/lib/modal-focus";

import { CREATE, newPress, plannerWriteFailure, receiptFor, uncertain, type DraftWrites } from "./eval-planner-writes";

type Fields = { repo_source_id: string; ref: string; folder: string; role: string };
type Row = { fields: Fields; saved?: string; invalid?: boolean };
type Scan = RescanEvalPlanInput | { name: string; sources: EvalPlanSourceInput[]; request_id: string; auto_convert: true };
type Form = {
  version?: number;
  rows: Row[];
  original: Row[];
  input?: Fields;
  editing?: number;
  error?: unknown;
  retry?: Scan;
};
type Review = {
  userId: string;
  plan: string;
  liveVersion?: number;
  version?: number;
  name: string;
  choices: { name: string; source: EvalPlanSourceInput }[];
  removed: string[];
  retry?: Scan;
};
const empty: Fields = { repo_source_id: "", ref: "", folder: "", role: "" };
const savedSource = z.object({
  source_id: z.string(), name: z.string(), role: z.string().nullish(), folder: z.string().nullish(),
  commit_sha: z.string().regex(/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/),
});

/** Keep each saved row visible, including one that cannot be scanned as supplied. */
function savedRows(value: unknown): Row[] {
  if (value == null) return [];
  return (Array.isArray(value) ? value : [value]).map((item, index) => {
    const row = z.record(z.string(), z.unknown()).safeParse(item).data;
    /** Keep readable fields even if another field is invalid. */
    const text = (key: string) => typeof row?.[key] === "string" ? row[key] : "";
    const fields = { repo_source_id: text("source_id"), ref: "", folder: text("folder"), role: text("role") };
    return {
      fields,
      invalid: !savedSource.safeParse(item).success || !Array.isArray(value),
      saved: [text("name") || `Source ${index + 1}`, fields.repo_source_id, fields.folder || "Repository root", fields.role, text("commit_sha")].filter(Boolean).join(" · "),
    };
  });
}

/** Convert only the reviewable selector fields, leaving branch encoding to the API. */
function selection(fields: Fields): EvalPlanSourceInput {
  const ref = fields.ref.trim();
  const folder = fields.folder.trim();
  const role = fields.role.trim();
  return { repo_source_id: fields.repo_source_id, ...(ref && { ref }), ...(folder && { folder }), ...(role && { role }) };
}

/** A source keeps its identity across branch and role changes. */
function identity(source: EvalPlanSourceInput) {
  return JSON.stringify([source.repo_source_id, source.folder]);
}

/** Match fresh metadata to staged selectors and include sources added elsewhere since editing began. */
function reconcile({ original, rows }: Form, fresh: Row[]) {
  /** A malformed source cannot be matched by UUID alone. */
  const key = (row: Row) => row.invalid ? row.saved : identity(selection(row.fields));
  const latest = new Map(fresh.map((row) => [key(row), row]));
  const known = new Set([...original, ...rows].map(key));
  const kept = rows.map((row) => {
    const match = latest.get(key(row));
    if (!match) return row;
    return original.includes(row) ? match : { ...row, saved: match.saved };
  });
  return [...kept, ...fresh.filter((row) => !known.has(key(row)))];
}

/** Mirror the Planner route's connection/folder identity and shared lookup limits. */
function problem(rows: Row[], names: Map<string, string>): string | undefined {
  // STA-2089, 2027-01-01: 101 scans and 100 branch aliases led to the API's selection and lookup limits.
  if (rows.length > 100) return "Choose at most 100 repository selections.";
  const seen = new Set<string>();
  const groups = new Set<string>();
  for (const [index, row] of rows.entries()) {
    const source = selection(row.fields);
    if (row.invalid || !evalPlanSourceInputSchema.safeParse(source).success) return `Replace or remove invalid source ${index + 1}.`;
    if (!names.has(source.repo_source_id)) return `Source ${index + 1} is disconnected. Replace or remove it.`;
    if (source.folder?.split("/").some((part) => !part || part === "." || part === ".." || /^[a-z]:|[\\\0]/i.test(part))) {
      return "Use a relative subfolder without empty, . or .. segments, drive letters or backslashes.";
    }
    const key = identity(source);
    if (seen.has(key)) return "Choose each folder once per repository, even across branches.";
    seen.add(key);
    groups.add(JSON.stringify([source.repo_source_id, source.ref]));
  }
  if (groups.size > 20) return "Choose at most 20 repository and branch combinations.";
}

/** Keep unfinished selections and exact retries across draft and view switches in this workspace. */
export function useRepoForms(plan: string) {
  const [forms, setForms] = useState(new Map<string, Form>());
  const [success, setSuccess] = useState<{ id: string; version: number }>();

  /** Update the originating form even if another draft is now open. */
  function update(form?: Form) {
    setForms((previous) => {
      const next = new Map(previous);
      if (form) next.set(plan, form);
      else next.delete(plan);
      return next;
    });
  }

  return { current: forms.get(plan), update, success, setSuccess };
}

/** Explain scan refusals separately from the two versioned write conflicts. */
function scanError(error: unknown) {
  if (error instanceof EvalPlannerConflictError && error.conflict.error === "different_form") {
    return "The earlier request had different data. A branch may have moved. Choose Reload latest and check the draft list before reviewing again.";
  }
  if (error instanceof DatasetRequestError) {
    switch (error.status) {
      case 402: return "The scan requires payment. Check your credits.";
      case 404: return "The draft or a repository could not be found. Check your connections and draft list.";
      case 422: return "Check branches and folders for eligible text. Scans allow 5,000 files and 8,000,000 characters across paths and text.";
      case 429: return "Repository scans are busy. Try again later.";
      case 502: return "GitHub or the refinement service could not answer.";
      case 503: return "GitHub or refinement is unavailable.";
    }
  }
  return plannerWriteFailure(error).message;
}

/** Review the frozen selection, including any saved sources the new list would remove. */
function ReviewScan({ review, changed, close, confirm }: {
  review: Review; changed: boolean; close: () => void; confirm: () => void;
}) {
  const cancel = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    cancel.current?.focus();
    return () => restoreVisibleFocus(opener, ["[data-docs-target=tasks-eval-planner]"]);
  }, []);
  useEffect(() => {
    if (changed) cancel.current?.focus();
  }, [changed]);
  const title = review.retry ? "Retry scan" : review.plan ? "Rescan repos" : "Create draft from repos";
  return (
    <div role="dialog" aria-modal="true" aria-label={title} className="fixed inset-0 z-[100000] grid place-items-center bg-black/60 p-4"
      onKeyDown={(event) => { trapTab(event, event.currentTarget); if (event.key === "Escape") close(); }}>
      <div className="surface-card grid max-h-[90vh] w-full max-w-lg min-w-0 gap-3 overflow-y-auto p-5">
        <h3 className="font-semibold">{title}</h3>
        <p className="break-all">{review.name} {review.plan && <span className="font-mono">· {review.plan} · Version {review.version}</span>}</p>
        {review.plan && <p className="text-warn">This replaces the existing sources and refreshes scope and conversion.</p>}
        {review.liveVersion !== review.version && <p className="text-warn">
          The current draft is version {review.liveVersion}. Retry still uses version {review.version}.
        </p>}
        {review.retry && <p className="text-warn">Repeat the exact request. A branch may have moved since the last scan.</p>}
        <ol className="grid gap-2">
          {review.choices.map(({ name, source }) => (
            <li className="break-all" key={identity(source)}>
              <strong>{name}</strong> · <span className="font-mono">{source.ref ?? "Default branch"} · {source.folder ?? "Repository root"}</span>
              {source.role && <> · {source.role}</>}
            </li>
          ))}
        </ol>
        {review.removed.map((label, index) => <p key={index} className="break-all text-warn">Remove {label}</p>)}
        {changed && <p role="alert" className="text-warn">Selections or draft changed. Cancel and review again.</p>}
        <div className="flex justify-end gap-2">
          <Button ref={cancel} variant="ghost" onClick={close}>Cancel</Button>
          <Button variant="primary" disabled={changed} onClick={confirm}>Confirm scan</Button>
        </div>
      </div>
    </div>
  );
}

/** Stage a complete list for a new draft or the selected draft's next scan. */
export function EvalPlannerRepos({ userId, name, detail, form, writes, onCreate, onReload, onDenied }: {
  userId: string; name: string; detail?: EvalPlanDetail; form: ReturnType<typeof useRepoForms>; writes: DraftWrites;
  onCreate: (result: EvalPlanDetail, origin: string) => void;
  onReload: () => Promise<boolean | EvalPlanDetail | null | undefined>; onDenied: () => void;
}) {
  const plan = detail?.plan.id ?? CREATE;
  const sources = useRepoSources(true);
  const [review, setReview] = useState<Review>();
  const saved = savedRows(detail?.plan.sources);
  const state: Form = form.current ?? { version: detail?.version, rows: saved, original: saved };
  const { rows, input, editing, error, version } = state;
  const fields = input ?? empty;
  const ready = sources.lookupState === "ready";
  const names = new Map(sources.data?.map((source) => [source.source_id, source.full_name]));
  const busy = writes.pending.has(plan);
  const conflict = error != null && plannerWriteFailure(error).recovery === "reload";
  const stale = version !== detail?.version || conflict;
  const title = plan ? name : name.trim();
  const retry = state.retry && ("expected_version" in state.retry || state.retry.name === title) ? state.retry : undefined;
  const issue = ready && problem(rows, names);
  const inputIssue = ready && fields.repo_source_id && problem([{ fields }], names);
  const choices = rows.map((row) => ({ name: names.get(row.fields.repo_source_id) ?? "", source: selection(row.fields) }));
  const included = new Set(choices.map(({ source }) => identity(source)));
  const removed = saved.filter((row) => row.invalid || !included.has(identity(selection(row.fields)))).map((row) => row.saved!);
  const current: Review = { userId, plan, version, liveVersion: detail?.version, name: title, choices, removed, retry };
  const disabled = busy || !ready || !!issue || !!input || !rows.length || (!plan && !title) || (stale && !retry);
  const changed = disabled || JSON.stringify(review) !== JSON.stringify(current);
  const action = retry ? "Retry scan" : plan ? "Rescan repos" : "Create draft from repos";

  /** A changed selection needs a new request ID. */
  function replace(next: Row[]) {
    form.update({ rows: next, original: state.original, version, error: conflict ? error : undefined });
  }

  /** Keep edits and bring in newly attached sources for the next review. */
  async function reload() {
    if (!writes.claim(plan, "reload")) return;
    try {
      const latest = await onReload();
      if (!latest) return;
      const fresh = latest === true ? [] : savedRows(latest.plan.sources);
      form.update({
        rows: reconcile(state, fresh), original: fresh, input, editing,
        version: latest === true ? undefined : latest.version,
      });
      setReview(undefined);
    } finally {
      writes.release(plan);
    }
  }

  /** Keep the reviewed request for an exact retry if the reply is uncertain. */
  async function confirm() {
    if (!review || changed || !writes.claim(plan, "scan")) return;
    const origin = window.location.search;
    setReview(undefined);
    const selections = review.choices.map(({ source }) => source);
    const body: Scan = review.retry ?? (review.version === undefined
      ? { name: review.name, request_id: crypto.randomUUID(), sources: selections, auto_convert: true }
      : { ...newPress(review.version), sources: selections, auto_convert: true });
    try {
      const result = "expected_version" in body
        ? receiptFor(plan, await rescanEvalPlan(plan, body)) : await createEvalPlan(body);
      if (!writes.active.current) return;
      assertEvalPlanId(result.plan.id);
      z.array(savedSource).min(1).parse(result.plan.sources);
      if ("expected_version" in body && result.version <= body.expected_version) throw new Error("Missing scan version.");
      if (plan) writes.install(result);
      else onCreate(result, origin);
      form.update();
      form.setSuccess({ id: result.plan.id, version: result.version });
    } catch (failure) {
      if (!writes.active.current) return;
      if (failure instanceof DatasetRequestError && (failure.status === 401 || failure.status === 403)) {
        onDenied();
        return;
      }
      if (failure instanceof DatasetRequestError && failure.status === 404) void sources.refetch();
      form.update({ ...state, error: failure, retry: uncertain(failure) ? body : undefined });
      writes.refresh(plan);
    } finally {
      writes.release(plan);
    }
  }

  if (!ready && accessFailure(sources.error)) {
    return <Failure text="Could not access your repositories." onRetry={() => void sources.refetch()} />;
  }

  return (
    <section aria-label="Repositories" className="surface-card grid min-w-0 max-w-4xl gap-3 p-5 text-sm">
      <h2 className="font-semibold">Repositories</h2>
      {sources.lookupState === "waiting" && <p role="status" className="text-muted">Loading GitHub repositories…</p>}
      {sources.lookupState === "failed" && <Failure text="Could not load GitHub repositories." onRetry={() => void sources.refetch()} />}
      {ready && !names.size && (
        <p>Connect a GitHub repository in <Link className="text-accent underline" href={settingsSectionHref("repositories")}>Settings → Repositories</Link>.</p>
      )}
      {saved.length > 0 && <p className="text-warn">Previous branch unavailable. Enter a branch again or use the default branch.</p>}
      <ul className="max-h-80 divide-y divide-border-soft overflow-y-auto">
        {rows.map(({ fields: row, saved: label, invalid }, index) => (
          <li key={index} className="flex flex-wrap items-center gap-2 py-2">
            <div className="grid min-w-0 flex-1 basis-60 gap-1 break-all">
              {label && <span className="font-mono text-xs text-muted">Saved · {label}</span>}
              <div>
                <strong>{names.get(row.repo_source_id) ?? row.repo_source_id}</strong>
                {invalid ? <span className="text-warn"> Invalid source</span> : ready && !names.has(row.repo_source_id) && <span className="text-warn"> Disconnected</span>}
                <span className="font-mono"> · {row.ref || "Default branch"} · {row.folder || "Repository root"}</span>
                {row.role && <> · {row.role}</>}
              </div>
            </div>
            <Button variant="secondary" disabled={busy || !!input}
              onClick={() => form.update({ ...state, input: row, editing: index })}>Edit</Button>
            <Button disabled={busy || !!input} onClick={() => replace(rows.filter((_, i) => i !== index))}>Remove</Button>
          </li>
        ))}
      </ul>
      <form className="flex min-w-0 flex-wrap items-end gap-2" onSubmit={(event) => {
        event.preventDefault();
        if (!ready || busy || !fields.repo_source_id || inputIssue) return;
        const next = rows.slice();
        next[editing ?? rows.length] = { fields: { ...fields, ref: fields.ref.trim(), folder: fields.folder.trim(), role: fields.role.trim() } };
        replace(next);
      }}>
        <label className="grid min-w-0 max-w-full gap-1">GitHub repository
          <select className="input max-w-full" value={fields.repo_source_id} disabled={busy || !ready || !names.size}
            onChange={(event) => form.update({ ...state, input: { ...fields, repo_source_id: event.target.value } })}>
            <option value="">Choose a repository</option>
            {fields.repo_source_id && !names.has(fields.repo_source_id) && <option disabled value={fields.repo_source_id}>{fields.repo_source_id}</option>}
            {Array.from(names, ([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </label>
        {([["ref", "Branch", "Default branch"], ["folder", "Subfolder", "Repository root"], ["role", "Role", "Optional"]] as const)
          .map(([key, label, placeholder]) => (
            <label key={key} className="grid min-w-0 flex-1 basis-32 gap-1">{label}
              <input className="input min-w-0" value={fields[key]} placeholder={placeholder} disabled={busy}
                onChange={(event) => form.update({ ...state, input: { ...fields, [key]: event.target.value } })} />
            </label>
          ))}
        <Button variant="secondary" disabled={busy || !ready || !fields.repo_source_id || !!inputIssue}>
          {editing === undefined ? "Add repository" : "Save selection"}
        </Button>
        {input && <Button type="button" variant="ghost" disabled={busy}
          onClick={() => form.update({ ...state, input: undefined, editing: undefined })}>Cancel edit</Button>}
      </form>
      {(inputIssue || issue) && <p role="alert" className="text-err">{inputIssue || issue}</p>}
      {writes.pending.get(plan) === "scan" && <p role="status" className="text-muted">Scanning repositories…</p>}
      {error != null && <Failure text={scanError(error)} />}
      {stale && <div className="flex flex-wrap items-center gap-2 text-warn">
        {retry ? "Reload to review a new scan or retry the original request." : "Review the latest data before scanning."}
        <Button variant="secondary" disabled={busy} onClick={reload}>Reload latest</Button>
      </div>}
      {detail && !form.current && form.success?.id === plan && form.success.version === detail.version && (
        <p role="status" className="text-ok">Scan complete.</p>
      )}
      {Array.isArray(detail?.warnings) && detail.warnings.map((warning, index) =>
        typeof warning === "string" && <p key={index} className="break-all text-warn">{warning}</p>)}
      <Button className="justify-self-start" variant="secondary" disabled={disabled} onClick={() => setReview(current)}>{action}</Button>
      {review && <ReviewScan review={review} changed={changed} close={() => setReview(undefined)} confirm={confirm} />}
    </section>
  );
}
