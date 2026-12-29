"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { z } from "zod";

import { MachineCost } from "@/components/machine-cost";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EvalRetryForm, fetchEvalRetryForm, refinementKeys, retryEval, retryLimit,
} from "@/data/refinement-client";

import { evalHref } from "../../evals-list";
import { pressFailure, pressRefused } from "../../workflows/[workflowId]/workflow-run-actions";

const draftSchema = z.object({
  id: z.uuid(),
  edits: z.record(z.string(), z.string()),
  submitted: z.object({
    limits: z.partialRecord(retryLimit, z.number().nullable()),
  }).optional(),
});
type Draft = z.infer<typeof draftSchema>;
type Submission = NonNullable<Draft["submitted"]>;

/** Keep the request ID and inputs across reloads when tab storage is available. */
function save(slot: string, draft: Draft): Draft {
  try {
    window.sessionStorage.setItem(slot, JSON.stringify(draft));
  } catch {
    // Review note: Like eval-form, keep the UUID in memory while open. Code rule 14 precludes a storage gate.
  }
  return draft;
}

/** Reuse the form values for a separate request. */
function newDraft({ edits }: Draft): Draft {
  return { id: crypto.randomUUID(), edits };
}

/** Restore this viewer's draft for the parent eval in this tab. */
function restore(slot: string, current?: Draft): Draft {
  try {
    const read = draftSchema.safeParse(JSON.parse(window.sessionStorage.getItem(slot) ?? "null"));
    if (read.success) return read.data;
  } catch {
    // Keep the open form's draft if the browser blocks storage.
  }
  return current ?? save(slot, { id: crypto.randomUUID(), edits: {} });
}

/** Read under the detail key so eval notices refresh the offer along with the parent. */
export function EvalRetry({ userId, evalId }: { userId: string; evalId: string }) {
  const client = useQueryClient();
  const slot = `ge.eval-retry.v1:${userId}:${evalId}`;
  const [draft, setDraft] = useState(() => restore(slot));
  /** Save before dispatch so a reload during the request can recover it too. */
  const update = (next: Draft) => setDraft(save(slot, next));
  const read = useQuery({
    queryKey: [...refinementKeys.eval(userId, evalId), "retry-form"],
    queryFn: ({ signal }) => fetchEvalRetryForm(evalId, signal),
    retry: false,
  });
  const start = useMutation({
    mutationFn: ({ limits }: Submission) => retryEval(evalId, { id: draft.id, ...limits }),
    onMutate: (submitted) => {
      update({ ...draft, submitted });
      return draft.submitted;
    },
    onError: (error, _, previous) => {
      if (!pressRefused(error)) return;
      // A rejected second press cannot rule out a lost answer to the first.
      const current = restore(slot, draft);
      if (current.id === draft.id) update({ ...current, submitted: previous });
    },
    onSuccess: () => {
      const current = restore(slot, draft);
      if (current.id === draft.id) save(slot, newDraft(current));
      void client.invalidateQueries({ queryKey: refinementKeys.evals(userId) });
    },
  });
  if (start.isSuccess) {
    return (
      <p role="status" className="text-[13px] text-ok">
        Retry started. <Link className="text-accent underline" href={evalHref(start.data)}>Open retry</Link>
      </p>
    );
  }
  if (read.isError) {
    if (read.error instanceof DatasetRequestError && read.error.status === 404) return null;
    return <Failure text={UNAVAILABLE} onRetry={() => void read.refetch()} />;
  }
  if (!read.data) return null;
  const form = read.data.retry_form;
  const { submitted } = draft;
  const action = form.refused ? undefined : form.actions.find((item) => item.id === "start");
  if (!submitted && !action) return form.refused ? <Failure text={form.refused.summary} /> : null;
  /** Leave the outstanding request alone and open a separate draft without submitting it. */
  function startOver() {
    start.reset();
    update(newDraft(draft));
  }
  return (
    <section aria-label="Retry team build" className="surface-card space-y-3 px-4 py-3 text-[12px]">
      <h2 className="text-[14px] font-medium">Retry team build</h2>
      {form.refused ? <Failure text={form.refused.summary} /> : null}
      {submitted ? (
        <>
          <p>Recover retry resends your original settings to find the build. If it never started, recovery can start it while the build is still available.</p>
          {action ? (
            <p className="text-warn">Start over opens a separate draft. Submitting it can start a second build.</p>
          ) : null}
          <MachineCost what="Each new build" />
          <div className="flex flex-wrap gap-2">
            <button className="button-primary w-full sm:w-auto" disabled={start.isPending} onClick={() => start.mutate(submitted)}>
              {start.isPending ? "Sending…" : "Recover retry"}
            </button>
            {action ? (
              <button className="button-secondary w-full sm:w-auto" disabled={start.isPending} onClick={startOver}>Start over</button>
            ) : null}
          </div>
        </>
      ) : action ? (
        <RetryFields draft={draft} update={update} form={form} action={action} send={start.mutate} busy={start.isPending} />
      ) : null}
      {start.isError ? <Failure text={pressFailure(start.error, "eval")} /> : null}
    </section>
  );
}

/** Show the saved build settings and edit the numeric limits. */
function RetryFields({ draft, update, form, action, send, busy }: {
  draft: Draft;
  update: (draft: Draft) => void;
  form: EvalRetryForm["retry_form"];
  action: EvalRetryForm["retry_form"]["actions"][number];
  send: (request: Submission) => void;
  busy: boolean;
}) {
  if (!form.roles || !form.gates) return null;
  const blocked = busy || !action.enabled;
  /** Leave unchanged limits out and reset a cleared field with null. */
  function submit() {
    if (blocked) return;
    const limits: Submission["limits"] = {};
    for (const field of form.fields) {
      const value = draft.edits[field.name];
      if (value !== undefined) limits[field.name] = value === "" ? null : Number(value);
    }
    send({ limits });
  }
  return (
    <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); submit(); }}>
      <div className="space-y-1">
        <h3 className="font-medium">Saved roles</h3>
        <dl className="grid grid-cols-[5rem_1fr] gap-1">
          {Object.entries(form.roles).map(([role, agent]) => (
            <div key={role} className="contents">
              <dt className="capitalize">{role}</dt>
              <dd className="min-w-0 break-words text-muted">{[agent.cli, agent.model, agent.effort].filter(Boolean).join(" · ")}</dd>
            </div>
          ))}
        </dl>
      </div>
      <p className="flex flex-wrap gap-3 text-muted">
        <span className="font-medium text-foreground">Saved gates</span>
        {Object.entries(form.gates).map(([gate, on]) => (
          <span key={gate} className={on ? "text-ok" : "text-muted"}>{gate[0].toUpperCase() + gate.slice(1)} {on ? "on" : "off"}</span>
        ))}
      </p>
      <fieldset disabled={busy} className="grid min-w-0 gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <legend className="mb-2 font-medium">Build limits</legend>
        {form.fields.map((field) => (
          <label key={field.name} className="grid min-w-0 content-start gap-1">
            {field.label}
            <input
              type="number" aria-label={field.label} min={field.minimum} max={field.maximum}
              className="input h-8 min-w-0 w-full"
              value={draft.edits[field.name] ?? field.default ?? ""}
              onChange={(event) => update({ ...draft, edits: { ...draft.edits, [field.name]: event.target.value } })}
            />
            {field.help ? <span className="text-[11px] text-muted">{field.help}</span> : null}
          </label>
        ))}
      </fieldset>
      <p className="text-muted"><strong>Plan, create, repair and review</strong> · {form.time_limits_help}</p>
      <MachineCost what="This retry" />
      <button className="button-primary w-full sm:w-auto" type="submit" disabled={blocked}>{busy ? "Starting…" : action.label}</button>
      {action.why_not ? <p className="text-warn">{action.why_not}</p> : null}
    </form>
  );
}
