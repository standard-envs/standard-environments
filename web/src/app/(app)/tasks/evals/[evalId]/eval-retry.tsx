"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { z } from "zod";

import { credentialLabel } from "@/components/loop-model-combobox";
import { MachineCost } from "@/components/machine-cost";
import { useRefinementCredentials } from "@/components/workflow-credential-field";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import {
  type EvalRetryForm, type EvalRetryRequest, fetchEvalRetryForm, refinementKeys, retryEval,
} from "@/data/refinement-client";

import { evalHref } from "../../evals-list";
import { signInOf } from "../../workflows/[workflowId]/rounds/[roundId]/eval/eval-role-field";
import { pressFailure } from "../../workflows/[workflowId]/workflow-run-actions";

const draftSchema = z.object({
  id: z.uuid(),
  edits: z.record(z.string(), z.string()),
  picks: z.record(z.string(), z.string()),
});
type Draft = z.infer<typeof draftSchema>;

/** Keep the UUID alongside the edits so reopening a tab after a lost answer can repeat the request. */
function save(slot: string, draft: Draft): Draft {
  try {
    window.sessionStorage.setItem(slot, JSON.stringify(draft));
  } catch {
    // With storage disabled the open form still has its UUID.
  }
  return draft;
}

/** Only edits override the saved build. An empty edit resets a limit to the engine default. */
function restore(slot: string): Draft {
  try {
    const read = draftSchema.safeParse(JSON.parse(window.sessionStorage.getItem(slot) ?? "null"));
    if (read.success) return read.data;
  } catch {
    // A discarded or inaccessible draft starts a new request.
  }
  return save(slot, { id: crypto.randomUUID(), edits: {}, picks: {} });
}

/** Read under the detail key so eval notices refresh the offer along with the parent. */
export function EvalRetry({ userId, evalId }: { userId: string; evalId: string }) {
  const client = useQueryClient();
  const slot = `ge.eval-retry.v1:${userId}:${evalId}`;
  const read = useQuery({
    queryKey: [...refinementKeys.eval(userId, evalId), "retry-form"],
    queryFn: ({ signal }) => fetchEvalRetryForm(evalId, signal),
    retry: false,
  });
  const start = useMutation({
    mutationFn: (sent: EvalRetryRequest) => retryEval(evalId, sent),
    onSuccess: (_, sent) => {
      const current = restore(slot);
      if (current.id === sent.id) save(slot, { ...current, id: crypto.randomUUID() });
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
  if (form.refused) return <Failure text={form.refused.summary} />;
  const action = form.actions.find((item) => item.id === "start");
  if (!action) return null;
  return (
    <section aria-label="Retry team build" className="surface-card space-y-3 px-4 py-3 text-[12px]">
      <h2 className="text-[14px] font-medium">Retry team build</h2>
      <RetryFields userId={userId} slot={slot} data={read.data} action={action} send={start.mutate} busy={start.isPending} />
      {start.isError ? <Failure text={pressFailure(start.error, "eval")} /> : null}
    </section>
  );
}

/** Present the original agents and gates with a credential selector for each required role. */
function RetryFields({ userId, slot, data, action, send, busy }: {
  userId: string;
  slot: string;
  data: EvalRetryForm;
  action: EvalRetryForm["retry_form"]["actions"][number];
  send: (request: EvalRetryRequest) => void;
  busy: boolean;
}) {
  const { workflow_id: workflowId, lane, retry_form: form } = data;
  const [draft, setDraft] = useState(() => restore(slot));
  useFollowPlugins(true);
  const credentials = useRefinementCredentials(userId, workflowId, lane || undefined, true);
  if (!form.roles || !form.gates) return null;
  if (credentials.isError) return <Failure text="Could not load sign-ins or keys." onRetry={() => void credentials.refetch()} />;
  if (!credentials.data) return <p role="status" className="text-muted">Loading sign-ins and keys…</p>;

  const roles = Object.entries(form.roles).map(([role, agent]) => {
    const label = role[0].toUpperCase() + role.slice(1);
    const signIn = signInOf(credentials.data, {
      role, cli: agent.cli, cliName: agent.cli, lane: lane ?? "", workflowName: "this workflow",
    });
    const pick = draft.picks[role] ?? "";
    const missing = pick && !signIn?.offered.some((key) => key.credential_id === pick);
    const problem = missing ? "Choose an available sign-in or key." : !pick && signIn?.problem;
    return { role, label, agent, signIn, pick, missing, problem };
  });
  const blocked = busy || !action.enabled || roles.some(({ problem }) => problem);
  /** Send only choices for the fixed roles and limits edited on this form. */
  function submit() {
    if (blocked) return;
    const picks: Record<string, string | null> = {};
    for (const { role, pick } of roles) {
      if (role in draft.picks) picks[role] = pick || null;
    }
    const body: EvalRetryRequest = { id: draft.id, roles: picks };
    for (const field of form.fields) {
      const value = draft.edits[field.name];
      if (value !== undefined) body[field.name] = value === "" ? null : Number(value);
    }
    send(body);
  }
  return (
    <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); submit(); }}>
      <fieldset disabled={busy} className="min-w-0 space-y-2">
        <legend className="mb-1 font-medium">Saved roles</legend>
        {roles.map(({ role, label, agent, signIn, pick, missing, problem }) => (
          <div key={role} className="grid items-center gap-1 sm:grid-cols-[5rem_1fr_minmax(0,40%)] sm:gap-3">
            <span className="font-medium">{label}</span>
            <span className="min-w-0 break-words text-muted">{[agent.cli, agent.model, agent.effort].filter(Boolean).join(" · ")}</span>
            {signIn ? (
              <select
                aria-label={`${label} sign-in or key`}
                className="input h-8 min-w-0 w-full"
                value={pick}
                onChange={(event) => setDraft(save(slot, { ...draft, picks: { ...draft.picks, [role]: event.target.value } }))}
              >
                <option value="">{signIn.unpicked}</option>
                {missing ? <option value={pick} disabled>Unavailable</option> : null}
                {signIn.offered.map((key) => <option key={key.credential_id} value={key.credential_id}>{credentialLabel(key)}</option>)}
              </select>
            ) : null}
            {problem ? <p className="text-warn sm:col-span-full">{problem}</p> : null}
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
              onChange={(event) => setDraft(save(slot, { ...draft, edits: { ...draft.edits, [field.name]: event.target.value } }))}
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
