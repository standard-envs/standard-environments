"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useState } from "react";
import { z } from "zod";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { credentialLabel } from "@/components/loop-model-combobox";
import { MachineCost } from "@/components/machine-cost";
import { useRefinementCredentials } from "@/components/workflow-credential-field";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EvalField,
  type EvalResumeForm,
  type EvalResumeRequest,
  evalResumeRequestSchema,
  fetchEvalResumeForm,
  type RefinementEval,
  refinementKeys,
  resumeEval,
} from "@/data/refinement-client";

import { evalHref, plain } from "../../evals-list";
import { signInOf } from "../../workflows/[workflowId]/rounds/[roundId]/eval/eval-role-field";
import { pressFailure, pressRefused } from "../../workflows/[workflowId]/workflow-run-actions";

const ROLE_ORDER = ["builder", "solver", "judge", "review"] as const;
const ROLE_LABELS: Readonly<Record<string, string>> = {
  builder: "Builder",
  solver: "Solver",
  judge: "Judge",
  review: "Review",
};
const CLI_LABELS: Readonly<Record<string, string>> = {
  "claude-code": "Claude Code",
  claude: "Claude Code",
  codex: "Codex",
  agy: "Antigravity",
  "antigravity-cli": "Antigravity",
};
const LIMIT_FIELDS = new Set(["builder_timeout_minutes", "map_timeout_minutes"]);

/** What the tab keeps for one eval's resume draft so a lost answer replays its exact request.
 *  Fields are checked one by one, so damaged limits don't lose the request to repeat. */
const keptSchema = z.object({
  id: z.uuid(),
  values: z.record(z.string(), z.string()).catch({}),
  /** The credential picked for each role. */
  picks: z.record(z.string(), z.string()).catch({}),
  /** Exact request persisted before dispatch so reload or retry replays it verbatim. */
  submitted: evalResumeRequestSchema.nullable().catch(null),
  startedId: z.string().nullable().catch(null),
});
type Kept = Readonly<z.infer<typeof keptSchema>>;

// Review note: each tab has its own id, as the eval form does. A press in a second tab is a second resume.
/** A fresh resume draft with a new idempotent UUID. */
function untouched(): Kept {
  return { id: crypto.randomUUID(), values: {}, picks: {}, submitted: null, startedId: null };
}

/** Keep *kept* in the tab; with storage off the panel holds it only while it is open. */
function store(slot: string, kept: Kept): void {
  try {
    window.sessionStorage.setItem(slot, JSON.stringify(kept));
  } catch {
    return;
  }
}

/** Restore the saved resume draft for *slot*, or create a fresh one. */
function restore(slot: string): Kept {
  try {
    const saved = keptSchema.safeParse(JSON.parse(window.sessionStorage.getItem(slot) ?? "null"));
    return saved.success ? saved.data : untouched();
  } catch {
    return untouched();
  }
}

/** Whether *raw* is an allowed integer string for *field* (empty clears the limit). */
function limitError(field: EvalField, raw: string): string | null {
  if (raw === "") return null;
  const parsed = Number(raw);
  if (!Number.isInteger(parsed)) return `${field.label} must be a whole number.`;
  if (field.minimum !== undefined && parsed < field.minimum) return `${field.label} must be at least ${field.minimum}.`;
  if (field.maximum !== undefined && parsed > field.maximum) return `${field.label} must be at most ${field.maximum}.`;
  return null;
}

/** Message shown when a resume request got no answer and may already have started. */
const UNCONFIRMED = "We couldn't confirm the resume. Press Retry resume: it won't start a second eval.";

/** What the panel shows while the form can't be read: only a request or child the tab kept. */
const UNREAD: EvalResumeForm = {
  resume_form: {
    parent: "", round: "", map_only: null, warning: null, roles: null, fields: [], time_limits_help: "", actions: [], refused: null,
  },
};

/** Owner-only Resume panel for failed or cancelled team evals with a saved discovery draft. */
export function EvalResume({ userId, record }: { userId: string; record: RefinementEval }) {
  const key = refinementKeys.evalResumeForm(userId, record.id);
  const read = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchEvalResumeForm(record.id, signal),
    retry: false,
  });
  const status = read.error instanceof DatasetRequestError ? read.error.status : undefined;
  if (status === 404) return null;
  if (!read.data && !read.isError) return null;
  return (
    <>
      {read.data ? null : (
        <Failure
          text={status === 503 ? UNAVAILABLE : "Could not check whether this eval can resume."}
          onRetry={() => void read.refetch()}
        />
      )}
      <ResumePanel key={`${userId}:${record.id}`} userId={userId} evalId={record.id} data={read.data ?? UNREAD} />
    </>
  );
}

/** Render the resume form, refusal banner, or in-tab lost-answer recovery control. */
function ResumePanel({ userId, evalId, data }: { userId: string; evalId: string; data: EvalResumeForm }) {
  const { resume_form: form, workflow_id: workflowId, workflow_name: workflowName } = data;
  const lane = data.lane ?? "";
  const slot = `ge.eval-resume.v1:${userId}:${evalId}`;
  const headingId = useId();
  const costId = useId();
  const [kept, update] = useState(() => restore(slot));
  // Review note: saved here, not in the updater, which React may run for a closed panel whose late
  // answer would then overwrite the draft of the panel opened since.
  useEffect(() => store(slot, kept), [slot, kept]);
  /** Change what is kept. */
  const change = (patch: Partial<Kept>) => update((was) => ({ ...was, ...patch }));
  const client = useQueryClient();
  const action = form.actions.find((each) => each.id === "resume");
  const canOffer = Boolean(action && form.warning && !form.refused);
  const picking = Boolean(workflowId && canOffer && !kept.submitted);
  const credentials = useRefinementCredentials(userId, workflowId ?? "", lane || undefined, picking);

  const resume = useMutation({
    mutationFn: ({ sent }: { sent: EvalResumeRequest; repeat: boolean }) => resumeEval(evalId, sent),
    onSuccess: (childId, { sent }) => {
      const nextId = crypto.randomUUID();
      update((was) =>
        was.id === sent.id || was.submitted?.id === sent.id
          ? { ...was, id: nextId, submitted: null, startedId: childId }
          : was,
      );
      void client.invalidateQueries({ queryKey: refinementKeys.evals(userId) });
      void client.invalidateQueries({ queryKey: refinementKeys.eval(userId, evalId) });
    },
    onError: (error, { sent, repeat }) => {
      // A refused repeat says nothing of the first press, which may have started an eval.
      if (!repeat && pressRefused(error)) {
        const nextId = crypto.randomUUID();
        update((was) => (was.submitted?.id === sent.id ? { ...was, id: nextId, submitted: null } : was));
      }
      void client.invalidateQueries({ queryKey: refinementKeys.evalResumeForm(userId, evalId) });
      // The live reads stop while a request is out, so a key withdrawn meanwhile may still be listed.
      void client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId ?? "") });
    },
  });

  /** Change what will be sent, under a new id: the service answers a known id with the eval it already started.
   *  A refusal shown was about the earlier request, so it goes. */
  const edit = (patch: Partial<Kept>) => {
    resume.reset();
    change({ ...patch, id: crypto.randomUUID() });
  };

  const orderedRoles = form.roles
    ? [
        ...ROLE_ORDER.filter((name) => name in form.roles!),
        ...Object.keys(form.roles).filter((name) => !ROLE_ORDER.includes(name as (typeof ROLE_ORDER)[number])),
      ]
    : [];
  const roleRows = orderedRoles.map((name) => {
    const { cli, model, effort } = form.roles![name];
    const cliName = CLI_LABELS[cli] ?? plain(cli);
    const signIn = signInOf(credentials.data, { role: name, cli, cliName, lane, workflowName: workflowName ?? "this workflow" });
    const picked = (signIn && kept.picks[name]) ?? "";
    const gone = Boolean(picked && !signIn?.offered.some((each) => each.credential_id === picked));
    const problem = gone ? "Choose an available sign-in or key." : picked ? null : signIn?.problem;
    const runsOn = [cliName, model, effort].filter(Boolean).join(" · ");
    return { name, label: ROLE_LABELS[name] ?? plain(name), runsOn, signIn, picked, gone, problem };
  });
  const missing = roleRows.flatMap(({ label, problem }) => (problem ? [label.toLowerCase()] : []));
  const fields = form.fields.filter((field) => LIMIT_FIELDS.has(field.name));
  const fieldProblems = fields.flatMap((field) => {
    const raw = kept.values[field.name];
    if (raw === undefined) return [];
    const why = limitError(field, raw);
    return why ? [why] : [];
  });
  const started = resume.isSuccess || Boolean(kept.startedId);
  const blocked = resume.isPending || fieldProblems.length > 0 || missing.length > 0 || (picking && !credentials.data) || started;
  const failed = pressRefused(resume.error) ? pressFailure(resume.error, "eval") : null;

  /** The request for this draft: its id and only what was picked or edited. */
  function payload(): EvalResumeRequest {
    const roles = Object.fromEntries(roleRows.flatMap(({ name, picked }) => (picked ? [[name, picked]] : [])));
    const limits = fields.flatMap(({ name }) => {
      const raw = kept.values[name];
      return raw === undefined ? [] : [[name, raw === "" ? null : Number(raw)] as const];
    });
    return { id: kept.id, ...(Object.keys(roles).length ? { roles } : {}), ...Object.fromEntries(limits) };
  }

  if (!canOffer && !form.refused && !kept.startedId && !kept.submitted) return null;

  return (
    <section aria-labelledby={headingId} className="surface-card space-y-3 px-4 py-3 text-[12px]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id={headingId} className="text-[12.5px] font-medium">
          {canOffer ? action!.label : "Resume"}
        </h2>
        {kept.startedId ? (
          <Link className="text-accent underline" href={evalHref(kept.startedId)}>
            Open resumed eval
          </Link>
        ) : null}
      </div>
      {kept.startedId ? (
        <p role="status" className="text-ok">
          Resumed eval started.{" "}
          <Link className="text-accent underline" href={evalHref(kept.startedId)}>
            Open it
          </Link>
        </p>
      ) : null}
      {kept.startedId && canOffer ? (
        <button
          type="button"
          className="button-secondary"
          onClick={() => {
            resume.reset();
            change({ startedId: null });
          }}
        >
          Resume again
        </button>
      ) : null}
      {form.refused ? <p className="break-words text-err">{form.refused.summary}</p> : null}
      {kept.submitted ? (
        <div className="space-y-2">
          {resume.isPending ? (
            <p className="text-muted">Waiting for an answer…</p>
          ) : (
            <p className="text-warn">
              {UNCONFIRMED}
              {canOffer ? " Start over can start and charge for a second eval." : null}
            </p>
          )}
          {failed ? <p role="alert" className="text-err"><CreditRefusalText text={failed} /></p> : null}
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="button-secondary"
              disabled={resume.isPending}
              onClick={() => resume.mutate({ sent: kept.submitted!, repeat: true })}
            >
              {resume.isPending ? "Checking…" : "Retry resume"}
            </button>
            {/* Review note: Start over stays, so a press that never arrived doesn't lock the settings for good. */}
            {canOffer && !resume.isPending ? (
              <button
                type="button"
                className="button-secondary"
                onClick={() => {
                  resume.reset();
                  change({ id: crypto.randomUUID(), submitted: null });
                }}
              >
                Start over
              </button>
            ) : null}
          </div>
        </div>
      ) : canOffer ? (
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            if (blocked) return;
            const sent = payload();
            // Stored before the request goes out, not by the effect after it, so a reload replays it verbatim.
            store(slot, { ...kept, submitted: sent });
            change({ submitted: sent });
            resume.mutate({ sent, repeat: false });
          }}
        >
          <p className="break-words text-warn">{form.warning}</p>
          {roleRows.length > 0 ? (
            <div className="space-y-2">
              <h3 className="font-mono text-[10.5px] text-faint">Fixed roles</h3>
              {picking && credentials.isError && !credentials.data ? (
                <Failure text="Could not load your sign-ins and keys." onRetry={() => void credentials.refetch()} />
              ) : null}
              <ul className="divide-y divide-border">
                {roleRows.map(({ name, label, runsOn, signIn, picked, gone, problem }) => (
                  <li key={name} className="grid gap-2 py-2 sm:grid-cols-[5rem_minmax(0,1fr)_minmax(11rem,14rem)] sm:items-center">
                    <span className="font-medium">{label}</span>
                    <span className="min-w-0 break-words text-muted">{runsOn}</span>
                    {signIn ? (
                      <select
                        aria-label={`${label} sign-in or key`}
                        className="input h-8 w-full min-w-0 text-[12px]"
                        value={picked}
                        onChange={(event) => edit({ picks: { ...kept.picks, [name]: event.target.value } })}
                      >
                        <option value="">{signIn.unpicked}</option>
                        {gone ? <option value={picked} disabled>Unavailable</option> : null}
                        {signIn.offered.map((each) => (
                          <option key={each.credential_id} value={each.credential_id}>
                            {credentialLabel(each)}
                          </option>
                        ))}
                      </select>
                    ) : picking && credentials.isPending ? (
                      <span className="font-mono text-[11px] text-faint">Loading sign-ins…</span>
                    ) : null}
                    {problem ? (
                      <p className="text-[11.5px] text-warn sm:col-span-2 sm:col-start-2">{problem}</p>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {fields.length > 0 ? (
            <div className="space-y-2">
              <div className="grid gap-3 sm:grid-cols-2">
                {fields.map((field) => {
                  const shown = kept.values[field.name] ?? (field.default === null || field.default === undefined ? "" : String(field.default));
                  const error = kept.values[field.name] === undefined ? null : limitError(field, kept.values[field.name]);
                  return (
                    <label key={field.name} className="grid content-start gap-1">
                      <span className="text-muted">{field.label}</span>
                      <input
                        type="number"
                        aria-label={field.label}
                        className="input h-8 w-full text-[12px]"
                        min={field.minimum}
                        max={field.maximum}
                        value={shown}
                        onChange={(event) => edit({ values: { ...kept.values, [field.name]: event.target.value } })}
                      />
                      {field.help ? <span className="text-[11px] text-faint">{field.help}</span> : null}
                      {error ? <span className="text-[11px] text-err">{error}</span> : null}
                    </label>
                  );
                })}
              </div>
              {fields.some((field) => field.name === "map_timeout_minutes") && form.time_limits_help ? (
                <p className="text-[11px] text-faint">{form.time_limits_help}</p>
              ) : null}
            </div>
          ) : null}
          <MachineCost id={costId} what="Resuming this eval" />
          {failed ? <p role="alert" className="text-err"><CreditRefusalText text={failed} /></p> : null}
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="submit"
              className="button-primary"
              aria-describedby={costId}
              disabled={blocked}
            >
              {resume.isPending ? "Resuming…" : action!.label}
            </button>
            {missing.length > 0 ? <p className="text-[11.5px] text-warn">Choose a sign-in or key for {missing.join(" and ")}.</p> : null}
          </div>
        </form>
      ) : null}
    </section>
  );
}
