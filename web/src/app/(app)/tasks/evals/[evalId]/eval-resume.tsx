"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { credentialLabel } from "@/components/loop-model-combobox";
import { MachineCost } from "@/components/machine-cost";
import { useRefinementCredentials } from "@/components/workflow-credential-field";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import {
  type EvalField,
  type EvalResumeForm,
  type EvalResumeRequest,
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

/** What the tab keeps for one eval's resume draft so a lost answer replays its exact request. */
interface Kept {
  readonly id: string;
  readonly values: Readonly<Record<string, string>>;
  readonly picks: Readonly<Record<string, string>>;
  /** Exact request persisted before dispatch so reload or retry replays it verbatim. */
  readonly submitted: EvalResumeRequest | null;
  readonly startedId: string | null;
}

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
    const saved = JSON.parse(window.sessionStorage.getItem(slot) ?? "null") as Partial<Kept> | null;
    if (saved && typeof saved.id === "string") {
      const submitted = saved.submitted && typeof saved.submitted.id === "string" ? saved.submitted : null;
      return { ...untouched(), ...saved, submitted };
    }
  } catch {
    return untouched();
  }
  return untouched();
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
  if (read.isError && !read.data) {
    return (
      <Failure
        text={status === 503 ? UNAVAILABLE : "Could not check whether this eval can resume."}
        onRetry={() => void read.refetch()}
      />
    );
  }
  if (!read.data) return null;
  return <ResumePanel key={`${userId}:${record.id}`} userId={userId} evalId={record.id} data={read.data} />;
}

/** Render the resume form, refusal banner, or in-tab lost-answer recovery control. */
function ResumePanel({ userId, evalId, data }: { userId: string; evalId: string; data: EvalResumeForm }) {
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
  const { form, workflowId, workflowName, lane } = data;
  const action = form.actions.find((each) => each.id === "resume");
  const canOffer = Boolean(action && form.warning && !form.refused);
  const followEnabled = Boolean(workflowId && canOffer && !kept.submitted);
  useFollowPlugins(followEnabled);
  const credentials = useRefinementCredentials(userId, workflowId ?? "", lane || undefined, followEnabled);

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
  const roleRows = orderedRoles.map((name) => {
    const fixed = form.roles![name];
    const cliName = CLI_LABELS[fixed.cli] ?? plain(fixed.cli);
    const label = ROLE_LABELS[name] ?? plain(name);
    const signIn = signInOf(credentials.data, {
      role: name,
      cli: fixed.cli,
      cliName,
      lane,
      workflowName: workflowName ?? "this workflow",
    });
    const rawPick = kept.picks[name] ?? "";
    const picked = signIn && !signIn.offered.some((each) => each.credential_id === rawPick) ? "" : rawPick;
    return { name, label, cliName, fixed, signIn, picked };
  });

  const fields = form.fields.filter((field) => LIMIT_FIELDS.has(field.name));
  const fieldProblems = fields.flatMap((field) => {
    const raw = kept.values[field.name];
    if (raw === undefined) return [];
    const why = limitError(field, raw);
    return why ? [why] : [];
  });
  const missingCreds = followEnabled
    ? roleRows.flatMap(({ label, signIn, picked }) => (!picked && signIn?.problem ? [label.toLowerCase()] : []))
    : [];
  const credsBlocked = followEnabled && !credentials.data;
  const started = resume.isSuccess || Boolean(kept.startedId);
  const failed = pressRefused(resume.error) ? pressFailure(resume.error, "eval") : null;

  /** Build the minimal resume payload containing id, optional role credential IDs, and edited limits. */
  function payload(): EvalResumeRequest {
    const body: { id: string; roles?: Record<string, string | null>; builder_timeout_minutes?: number | null; map_timeout_minutes?: number | null } = {
      id: kept.id,
    };
    if (canOffer) {
      if (!credsBlocked) {
        const roles: Record<string, string | null> = {};
        for (const row of roleRows) {
          roles[row.name] = row.picked || null;
        }
        if (Object.keys(roles).length > 0) body.roles = roles;
      }
      for (const field of fields) {
        const raw = kept.values[field.name];
        if (raw === undefined) continue;
        const parsed = raw === "" ? null : Number(raw);
        if (field.name === "builder_timeout_minutes") body.builder_timeout_minutes = parsed;
        if (field.name === "map_timeout_minutes") body.map_timeout_minutes = parsed;
      }
    }
    return body;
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
            if (resume.isPending || fieldProblems.length > 0 || missingCreds.length > 0 || credsBlocked || started) return;
            const sent = payload();
            // Stored before the request goes out, not by the effect after it, so a reload replays it verbatim.
            store(slot, { ...kept, submitted: sent });
            change({ submitted: sent });
            resume.mutate(sent);
          }}
        >
          <p className="break-words text-warn">{form.warning}</p>
          {roleRows.length > 0 ? (
            <div className="space-y-2">
              <h3 className="font-mono text-[10.5px] text-faint">Fixed roles</h3>
              {followEnabled && credentials.isError ? (
                <Failure text="Could not load sign-ins or keys." onRetry={() => void credentials.refetch()} />
              ) : null}
              <ul className="divide-y divide-border">
                {roleRows.map(({ name, label: roleLabel, cliName, fixed, signIn, picked }) => (
                  <li key={name} className="grid gap-2 py-2 sm:grid-cols-[minmax(0,1fr)_minmax(11rem,14rem)] sm:items-center">
                    <div className="min-w-0 break-words">
                      <span className="font-medium">{roleLabel}</span>{" "}
                      <span className="text-muted">{[cliName, fixed.model, fixed.effort].filter(Boolean).join(" · ")}</span>
                    </div>
                    {signIn ? (
                      <select
                        aria-label={`${roleLabel} sign-in or key`}
                        className="input h-8 w-full min-w-0 text-[12px]"
                        value={picked}
                        onChange={(event) => change({ picks: { ...kept.picks, [name]: event.target.value } })}
                      >
                        <option value="">{signIn.unpicked}</option>
                        {signIn.offered.map((each) => (
                          <option key={each.credential_id} value={each.credential_id}>
                            {credentialLabel(each)}
                          </option>
                        ))}
                      </select>
                    ) : followEnabled && credentials.isPending ? (
                      <span className="font-mono text-[11px] text-faint">Loading sign-ins…</span>
                    ) : null}
                    {signIn && !picked && signIn.problem ? (
                      <p className="text-[11.5px] text-warn sm:col-span-2">{signIn.problem}</p>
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
              disabled={resume.isPending || fieldProblems.length > 0 || missingCreds.length > 0 || credsBlocked || started}
            >
              {resume.isPending ? "Resuming…" : action!.label}
            </button>
            {missingCreds.length > 0 ? <p className="text-[11.5px] text-warn">Choose a key or sign-in for {missingCreds.join(" and ")}.</p> : null}
          </div>
        </form>
      ) : null}
    </section>
  );
}
