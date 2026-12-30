"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { z } from "zod";

import { credentialLabel } from "@/components/loop-model-combobox";
import { useRefinementCredentials } from "@/components/workflow-credential-field";
import { MachineCost } from "@/components/machine-cost";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EvalRetryForm, fetchEvalRetryForm, refinementKeys, retryEval, retryLimit,
} from "@/data/refinement-client";

import { evalHref } from "../../evals-list";
import { signInOf } from "../../workflows/[workflowId]/rounds/[roundId]/eval/eval-role-field";
import { pressFailure, pressRefused } from "../../workflows/[workflowId]/workflow-run-actions";

const picksSchema = z.record(z.string(), z.uuid().nullable());
const draftSchema = z.object({
  id: z.uuid(),
  edits: z.record(z.string(), z.string()),
  picks: picksSchema.optional(),
  submitted: z.object({
    roles: picksSchema.optional(),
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
function newDraft({ edits, picks }: Draft): Draft {
  return { id: crypto.randomUUID(), edits, picks };
}

/** Restore this viewer's draft for the parent eval in this tab. */
function restore(slot: string, current?: Draft): Draft {
  try {
    const read = draftSchema.safeParse(JSON.parse(window.sessionStorage.getItem(slot) ?? "null"));
    if (read.success) return read.data;
  } catch {
    // Keep the open form's draft if the browser blocks storage.
  }
  return current ?? { id: crypto.randomUUID(), edits: {} };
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
    mutationFn: ({ roles, limits }: Submission) => retryEval(evalId, { id: draft.id, roles, ...limits }),
    onMutate: (submitted) => {
      update({ ...draft, submitted });
      return draft.submitted;
    },
    onError: (error, _, previous) => {
      // The live reads stop while a request is out, so a key withdrawn meanwhile may still be listed.
      void client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, read.data?.workflow_id ?? "") });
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
  /** Open a separate draft: neither an outstanding request nor a refusal shown is about it. */
  function renew(next: Draft) {
    start.reset();
    update(newDraft(next));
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
              <button className="button-secondary w-full sm:w-auto" disabled={start.isPending} onClick={() => renew(draft)}>Start over</button>
            ) : null}
          </div>
        </>
      ) : action ? (
        <RetryFields userId={userId} draft={draft} renew={renew} data={read.data} action={action} send={start.mutate} busy={start.isPending} />
      ) : null}
      {start.isError ? <Failure text={pressFailure(start.error, "eval")} /> : null}
    </section>
  );
}

/** Choose credentials for the fixed agents and edit the build limits. */
function RetryFields({ userId, draft, renew, data, action, send, busy }: {
  userId: string;
  draft: Draft;
  renew: (draft: Draft) => void;
  data: EvalRetryForm;
  action: EvalRetryForm["retry_form"]["actions"][number];
  send: (request: Submission) => void;
  busy: boolean;
}) {
  const { retry_form: form, workflow_id: workflowId, workflow_name: workflowName, lane } = data;
  const credentials = useRefinementCredentials(userId, workflowId, lane || undefined, true);
  if (!form.roles || !form.gates) return null;
  if (credentials.isError) return <Failure text="Could not load sign-ins or keys." onRetry={() => void credentials.refetch()} />;
  if (!credentials.data) return <p role="status" className="text-muted">Loading sign-ins and keys…</p>;

  const roles = Object.entries(form.roles).map(([role, agent]) => {
    const signIn = signInOf(credentials.data, { role, cli: agent.cli, cliName: agent.cli, lane: lane ?? "", workflowName });
    const pick = draft.picks?.[role] ?? "";
    const missing = pick && !signIn?.offered.some((key) => key.credential_id === pick);
    const problem = missing ? "Choose an available sign-in or key." : !pick && signIn?.problem;
    return { role, agent, signIn, pick, missing, problem };
  });
  const blocked = busy || !action.enabled || roles.some(({ problem }) => problem);
  /** Leave unchanged limits out and reset a cleared field with null. */
  function submit() {
    if (blocked) return;
    const limits: Submission["limits"] = {};
    for (const field of form.fields) {
      const value = draft.edits[field.name];
      if (value !== undefined) limits[field.name] = value === "" ? null : Number(value);
    }
    const picks: Record<string, string | null> = {};
    for (const { role, pick } of roles) {
      if (draft.picks && role in draft.picks) picks[role] = pick || null;
    }
    send({ limits, roles: Object.keys(picks).length ? picks : undefined });
  }
  return (
    <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); submit(); }}>
      <fieldset disabled={busy} className="min-w-0 space-y-2">
        <legend className="font-medium">Saved roles</legend>
        {roles.map(({ role, agent, signIn, pick, missing, problem }) => (
          <div key={role} className="grid min-w-0 items-center gap-1 sm:grid-cols-[5rem_minmax(0,1fr)_minmax(0,40%)] sm:gap-3">
            <span className="capitalize">{role}</span>
            <span className="min-w-0 break-words text-muted">{[agent.cli, agent.model, agent.effort].filter(Boolean).join(" · ")}</span>
            {signIn ? (
              <select
                aria-label={`${role[0].toUpperCase() + role.slice(1)} sign-in or key`}
                className="input h-8 min-w-0 w-full"
                value={pick}
                onChange={(event) => renew({ ...draft, picks: { ...draft.picks, [role]: event.target.value || null } })}
              >
                <option value="">{signIn.unpicked}</option>
                {missing ? <option value={pick} disabled>Unavailable</option> : null}
                {signIn.offered.map((key) => <option key={key.credential_id} value={key.credential_id}>{credentialLabel(key)}</option>)}
              </select>
            ) : null}
            {problem ? <p className="text-warn sm:col-span-2 sm:col-start-2">{problem}</p> : null}
          </div>
        ))}
      </fieldset>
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
              onChange={(event) => renew({ ...draft, edits: { ...draft.edits, [field.name]: event.target.value } })}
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
