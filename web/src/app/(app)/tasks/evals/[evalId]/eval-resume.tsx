"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useState } from "react";
import { z } from "zod";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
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
  /** Exact request persisted before dispatch so reload or retry replays it verbatim. */
  submitted: evalResumeRequestSchema.nullable().catch(null),
  startedId: z.string().nullable().catch(null),
});
type Kept = Readonly<z.infer<typeof keptSchema>>;

// Review note: each tab has its own id, as the eval form does. A press in a second tab is a second resume.
/** A fresh resume draft with a new idempotent UUID. */
function untouched(): Kept {
  return { id: crypto.randomUUID(), values: {}, submitted: null, startedId: null };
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
  parent: "", round: "", map_only: null, warning: null, roles: null, fields: [], time_limits_help: "", actions: [], refused: null,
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
      <ResumePanel key={`${userId}:${record.id}`} userId={userId} evalId={record.id} form={read.data ?? UNREAD} />
    </>
  );
}

/** Render the resume form, refusal banner, or in-tab lost-answer recovery control. */
function ResumePanel({ userId, evalId, form }: { userId: string; evalId: string; form: EvalResumeForm }) {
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

  const resume = useMutation({
    mutationFn: (body: EvalResumeRequest) => resumeEval(evalId, body),
    onSuccess: (childId, sent) => {
      const nextId = crypto.randomUUID();
      update((was) =>
        was.id === sent.id || was.submitted?.id === sent.id
          ? { ...was, id: nextId, submitted: null, startedId: childId }
          : was,
      );
      void client.invalidateQueries({ queryKey: refinementKeys.evals(userId) });
      void client.invalidateQueries({ queryKey: refinementKeys.eval(userId, evalId) });
    },
    onError: (error, sent) => {
      if (pressRefused(error)) {
        update((was) => (was.submitted?.id === sent.id ? { ...was, submitted: null } : was));
      }
      void client.invalidateQueries({ queryKey: refinementKeys.evalResumeForm(userId, evalId) });
    },
  });

  const orderedRoles = form.roles
    ? [
        ...ROLE_ORDER.filter((name) => name in form.roles!),
        ...Object.keys(form.roles).filter((name) => !ROLE_ORDER.includes(name as (typeof ROLE_ORDER)[number])),
      ]
    : [];
  const fields = form.fields.filter((field) => LIMIT_FIELDS.has(field.name));
  const fieldProblems = fields.flatMap((field) => {
    const raw = kept.values[field.name];
    if (raw === undefined) return [];
    const why = limitError(field, raw);
    return why ? [why] : [];
  });
  const started = resume.isSuccess || Boolean(kept.startedId);
  const failed = pressRefused(resume.error) ? pressFailure(resume.error, "eval") : null;

  /** The request for this draft: its id and only the limits that were edited. */
  function payload(): EvalResumeRequest {
    const limits = fields.flatMap(({ name }) => {
      const raw = kept.values[name];
      return raw === undefined ? [] : [[name, raw === "" ? null : Number(raw)] as const];
    });
    return { id: kept.id, ...Object.fromEntries(limits) };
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
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="button-secondary"
              disabled={resume.isPending}
              onClick={() => resume.mutate(kept.submitted!)}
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
            if (resume.isPending || fieldProblems.length > 0 || started) return;
            const sent = payload();
            // Stored before the request goes out, not by the effect after it, so a reload replays it verbatim.
            store(slot, { ...kept, submitted: sent });
            change({ submitted: sent });
            resume.mutate(sent);
          }}
        >
          <p className="break-words text-warn">{form.warning}</p>
          {orderedRoles.length > 0 ? (
            <div className="space-y-2">
              <h3 className="font-mono text-[10.5px] text-faint">Fixed roles</h3>
              <dl className="grid grid-cols-[5rem_minmax(0,1fr)] gap-1">
                {orderedRoles.map((name) => {
                  const { cli, model, effort } = form.roles![name];
                  return (
                    <div key={name} className="contents">
                      <dt className="font-medium">{ROLE_LABELS[name] ?? plain(name)}</dt>
                      <dd className="min-w-0 break-words text-muted">
                        {[CLI_LABELS[cli] ?? plain(cli), model, effort].filter(Boolean).join(" · ")}
                      </dd>
                    </div>
                  );
                })}
              </dl>
              <p className="text-[11px] text-faint">
                Each role uses the sign-in or key saved for its lane, workflow or plugin, then your account default.
              </p>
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
                        onChange={(event) => change({ values: { ...kept.values, [field.name]: event.target.value } })}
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
              disabled={resume.isPending || fieldProblems.length > 0 || started}
            >
              {resume.isPending ? "Resuming…" : action!.label}
            </button>
          </div>
        </form>
      ) : null}
    </section>
  );
}
