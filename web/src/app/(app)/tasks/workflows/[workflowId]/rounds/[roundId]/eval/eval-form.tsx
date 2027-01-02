"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { useRefinementCredentials } from "@/components/workflow-credential-field";
import { Failure, SwitchedOn, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  agentSettingOf,
  appCli,
  buildEvalFromMap,
  EvalTeamStartError,
  fetchEvalBuildForm,
  fetchEvalForm,
  fetchRefinementSettings,
  fetchRoundPlan,
  isVariationSource,
  picksFor,
  refinementKeys,
  startEval,
  type AgentPick,
  type EvalBuildForm,
  type EvalBuildMapped,
  type EvalBuildRequest,
  type EvalField,
  type EvalForm,
  type EvalFormRole,
  type EvalStartRequest,
  type EvalTeam,
  type EvalTeamOverrides,
  type EvalVariation,
  type PluginPick,
  type RefinementCredentials,
  type RefinementSetting,
} from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useLeaveGuard } from "@/lib/use-leave-guard";
import { isKeyAccessRefused, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

import { evalHref } from "../../../../../evals-list";
import { useEvalVariation, VariationSource } from "../../../../../eval-variation";
import { tasksSectionHref } from "../../../../../tasks-sections";
import { canonicalUuid, workflowHref, workflowRoundHref } from "../../../../workflow-addresses";
import { WorkflowFolder } from "../../../workflow-page";
import { pressFailure, pressRefused } from "../../../workflow-run-actions";
import { planTitle } from "../plan-group";
import { EvalRoleField, MODEL_EFFORT_GRID, ROLE_ROW_GRID, signInOf, type RoleAgent } from "./eval-role-field";
import { TeamEditor, teamTiming } from "./team-editor";

const LEAVE = "What you typed stays in this tab until you close it. Leave the form?";
const MAP = "Map the workflow";
const BUILD = "Build eval";
/** What a team's eval can do, with what each choice runs. */
const TEAM_EVALS = [
  { builds: false, label: MAP, says: "Reads how the team worked and writes no task. Runs the builder alone." },
  { builds: true, label: BUILD, says: "Maps the workflow, then writes and checks tasks. Runs every role under Agents, and no live team trial." },
];
/** What the form says when a start had no answer, by what the button pressed is called. */
const unconfirmed = (button: string) => `We couldn't confirm the start. Press ${button} again: it won't start a second eval.`;
const JUDGE_HELP =
  "The judge runs in the grader's container. If a task's check runs the agent's code, that code can read the judge's login. A key ends with the eval; a sign-in or a public proxy's key stays valid.";
/** The gates that are each a run of the review role. */
const REVIEWED = ["check", "analyze"];
/** Stage timeout fields that share the builder-and-review inheritance hint. */
const STAGE_LIMITS = ["plan_timeout_minutes", "create_timeout_minutes", "repair_timeout_minutes", "review_timeout_minutes"];
/** Brief textareas shown side-by-side in a responsive 2-column row. */
const BRIEF_PAIR = ["scenarios", "success_criteria"];
const TEAM_TIMEOUT = "team_timeout_minutes";
/** What only a task has: a map reads the team and writes none. */
const TASK_ONLY = ["max_tasks", "repair_rounds", "lint", "check", "analyze"];
/** The time limits a map takes: the builder's, the team's and the mapping one. */
const MAP_LIMITS = ["builder_timeout_minutes", TEAM_TIMEOUT, "map_timeout_minutes"];
/** Whether a map takes this field. */
const mapUses = (name: string) => (name.endsWith("_timeout_minutes") ? MAP_LIMITS.includes(name) : !TASK_ONLY.includes(name));

/** Pluralize a prefill count from the service's `counts` record. */
function countLabel(value: number, singular: string): string {
  return `${value} ${value === 1 ? singular : `${singular}s`}`;
}

/** The approved plan's sections and how many points each holds, or none when the service counted none. */
function sectionLine(sections: { heading: string; count: number }[] | undefined): string | null {
  if (!sections?.length) return null;
  return `Approved plan: ${sections.map((section) => `${section.heading} (${section.count})`).join(", ")}`;
}

/** Compact prefill summary matching dev's findings and worked-note line. */
function prefillSummary(counts: EvalForm["counts"]): string | null {
  if (!counts) return null;
  return `${countLabel(counts.findings, "finding")} · ${countLabel(counts.worked, "worked note")}`;
}

/** Pick the single stage-limit inheritance hint from `time_limits_help` or identical per-field help. */
function stageLimitsHint(
  form: Pick<EvalForm, "time_limits_help">,
  limits: readonly EvalField[],
): { hint: string | null; hoisted: boolean } {
  if (form.time_limits_help) return { hint: form.time_limits_help, hoisted: true };
  const stageFields = limits.filter((field) => STAGE_LIMITS.includes(field.name));
  if (stageFields.length >= 2) {
    const first = stageFields[0].help;
    if (first && stageFields.every((field) => field.help === first)) return { hint: first, hoisted: true };
  }
  return { hint: null, hoisted: false };
}

/** What a person changed on the form, kept for one browser tab so it is there again. */
interface Kept {
  /** The eval's id, made by the page: the same form sent twice starts one eval. */
  readonly id: string;
  /** A team build's own id, as the service answers a second press of one id with the first eval. */
  readonly buildId: string;
  /** Whether Build eval is picked for a team, not Map the workflow. */
  readonly builds: boolean;
  readonly folder: string;
  /** A folder typed where the change is too large to list every one. */
  readonly extra: string;
  readonly values: Readonly<Record<string, string | boolean>>;
  readonly agents: Readonly<Record<string, RoleAgent>>;
  /** The sign-in or key picked for a role on a CLI, under "role cli". */
  readonly picks: Readonly<Record<string, string>>;
  readonly rubric: boolean | null;
  readonly sameSolver: boolean;
  readonly statePack?: string;
  readonly evalPlanId?: string;
  readonly teamDraft?: { commit: string; overrides: EvalTeamOverrides };
}

/** A form nobody has touched. */
function untouched(form: EvalForm, seed?: EvalVariation): Kept {
  const skill = seed?.type === "mac" ? "" : seed?.folder ?? "";
  const folder = form.folders.includes(skill) ? skill : "";
  const extra = !folder && form.cut ? skill : "";
  return { id: crypto.randomUUID(), buildId: crypto.randomUUID(), builds: false, folder, extra, values: {}, agents: {}, picks: {}, rubric: null, sameSolver: !seed };
}

/** Keep *kept* in the tab; with storage off the form holds it only while it is open. */
function storeSlot<T extends { readonly id: string }>(slot: string, kept: T): T {
  try {
    window.sessionStorage.setItem(slot, JSON.stringify(kept));
  } catch {
    return kept;
  }
  return kept;
}

// Review note: a form kept before builds had their own id gets one here, which `change` stores when Build eval
// is picked. A build can't be pressed before that, so a second press sends the same id.
/** What the tab kept of this form, or a form nobody has touched. */
function restoreSlot<T extends { readonly id: string }>(slot: string, fresh: () => T): T {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(slot) ?? "null") as Partial<T> | null;
    if (saved && typeof saved.id === "string") return { ...fresh(), ...saved };
  } catch {
    return fresh();
  }
  return storeSlot(slot, fresh());
}

/** Format a mapped team timeout duration without dropping sub-minute seconds. */
function formatTeamDuration(seconds: number): string {
  const mins = Math.floor(seconds / 60);
  const rem = seconds % 60;
  if (mins === 0) return `${rem}s`;
  return rem === 0 ? `${mins} min` : `${mins}m ${rem}s`;
}

const NETWORK_WORDS = new Map<string, string>([
  ["open", "Open"],
  ["allowlist", "Allowlist"],
]);

/** Shared role-draft subset persisted in both fresh and build-from-map forms. */
interface RoleDraft {
  readonly agents: Readonly<Record<string, RoleAgent>>;
  readonly picks: Readonly<Record<string, string>>;
  readonly sameSolver: boolean;
}

/** What a person changed on a build-from-map form, isolated per parent map in this tab. */
interface BuildKept extends RoleDraft {
  /** The child eval's idempotent action UUID: resending this form starts one eval. */
  readonly id: string;
  readonly values: Readonly<Record<string, string | boolean>>;
}

/** A build-from-map form nobody has touched. */
function untouchedBuild(): BuildKept {
  return { id: crypto.randomUUID(), values: {}, agents: {}, picks: {}, sameSolver: true };
}

/** Resolve active roles with defaults, solver-same-as-builder, and credential sign-ins. */
function resolveRoles({
  allRoles,
  maps,
  reviewed,
  draft,
  agentSetting,
  credentials,
  lane,
  workflowName,
}: {
  allRoles: readonly EvalFormRole[];
  maps: boolean;
  reviewed: boolean;
  draft: RoleDraft;
  agentSetting: RefinementSetting | undefined;
  credentials: RefinementCredentials;
  lane: string;
  workflowName: string;
}) {
  const builder = allRoles.find((role) => role.role === "builder");
  return allRoles
    .filter((role) => (maps ? role.role === "builder" : role.role !== "review" || reviewed))
    .map((role) => {
      /** What a role holds: what was picked here, else what it starts with. */
      const own = (each: EvalFormRole) =>
        draft.agents[each.role] ?? firstAgent(each, agentSetting, picksFor(credentials, "eval-creator", each.role));
      const builds = builder ? own(builder) : null;
      const sameable = role.role === "solver" && builds !== null && role.clis.some((cli) => cli.value === builds.cli);
      const same = sameable && draft.sameSolver;
      const agent = same ? builds! : own(role);
      const key = `${same ? "builder" : role.role} ${agent.cli}`;
      const cliName = role.clis.find((cli) => cli.value === agent.cli)?.label ?? agent.cli;
      const signIn = signInOf(credentials, { role: role.role, cli: agent.cli, cliName, lane, workflowName });
      // Review note: a model pick and a manual pick live in different fields, and a withdrawn model pick
      // is not skipped for the manual one: that would hide the account the owner picked the model under.
      /** A pick kept in the tab, kept even when it is no longer offered, so it never falls back to a default. */
      let credential = agent.credentialId || draft.picks[key] || "";
      if (same && !credential) {
        // The solver that is the builder signs in as the builder does: what is picked, else what is
        // saved for it. Settings save none for the solver, so sending none leaves both on the default.
        const theirs = signInOf(credentials, { role: "builder", cli: agent.cli, cliName, lane, workflowName });
        credential = theirs?.saved?.problem ? "" : (theirs?.saved?.credential?.credential_id ?? "");
      }
      const offered = same
        ? signInOf(credentials, { role: "builder", cli: agent.cli, cliName, lane, workflowName })?.offered
        : signIn?.offered;
      const gone = Boolean(credential && !offered?.some((each) => each.credential_id === credential));
      return { role, sameable, same, agent, key, signIn, credential, gone };
    });
}

type ResolvedRole = ReturnType<typeof resolveRoles>[number];

/** Describe any missing CLI, model, or sign-in across active roles. */
function missingRoles(roles: readonly ResolvedRole[]): string[] {
  return roles.flatMap(({ role, same, agent, signIn, credential, gone }) => {
    if (same) return [];
    const named = role.label.toLowerCase();
    if (!agent.cli || !agent.model) return [`a CLI and a model for the ${named}`];
    return gone || (!credential && signIn?.problem) ? [`a key or sign-in for the ${named}`] : [];
  });
}

/** Serialize resolved roles for eval start / build requests. */
function rolesPayload(roles: readonly ResolvedRole[]) {
  return Object.fromEntries(
    roles.map(({ role, agent, credential }) => [
      role.role,
      { cli: agent.cli, model: agent.model ?? "", effort: agent.effort, ...(credential ? { credential_id: credential } : {}) },
    ]),
  );
}

/** Shared Agents card rendering CLI, model, effort, and credential choices for each role. */
function AgentsSection({
  id,
  userId,
  roles,
  draft,
  agentSetting,
  onChange,
}: {
  id: string;
  userId: string;
  roles: readonly ResolvedRole[];
  draft: RoleDraft;
  agentSetting: RefinementSetting | undefined;
  onChange: (patch: Partial<RoleDraft>) => void;
}) {
  return (
    <section aria-labelledby={id} className="@container surface-card space-y-1 p-4">
      <h2 id={id} className="text-[12.5px] font-medium">Agents</h2>
      <div aria-hidden="true" className={`hidden pb-1 font-mono text-[10.5px] text-faint @[52rem]:grid ${ROLE_ROW_GRID}`}>
        <span>Role</span>
        <span>CLI</span>
        <div className="@container min-w-0">
          <div className={`grid min-w-0 gap-2 ${MODEL_EFFORT_GRID}`}>
            <span>Model</span>
            <span>Effort</span>
          </div>
        </div>
        <span>Sign-in or key</span>
      </div>
      <div className="divide-y divide-border">
        {roles.map(({ role, sameable, same, agent, key, signIn, credential, gone }) => (
          <div key={role.role}>
            {sameable ? (
              <label className="flex items-center gap-2 pt-2.5 text-[12.5px]">
                <input type="checkbox" checked={same} onChange={(event) => onChange({ sameSolver: event.target.checked })} />
                Solver: same as builder
              </label>
            ) : null}
            {same ? null : (
              <EvalRoleField
                userId={userId}
                setting={setupOf(role, agentSetting)}
                agent={agent}
                onAgent={(next) => onChange({ agents: { ...draft.agents, [role.role]: next } })}
                onCli={(cli) => onChange({ agents: { ...draft.agents, [role.role]: onCli(role, cli) } })}
                signIn={signIn}
                picked={credential}
                gone={gone}
                onPick={(pickedId) => onChange({
                  picks: { ...draft.picks, [key]: pickedId },
                  ...(agent.credentialId ? { agents: { ...draft.agents, [role.role]: { ...agent, credentialId: undefined } } } : {}),
                })}
                help={role.role === "judge" ? JUDGE_HELP : undefined}
              />
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

/** The page that starts an eval of one round, or builds from a completed map, for its workflow's owner. */
export function EvalFormView({ workflowId, draftWorkflowId, roundId, variation, mapEvalId }: {
  variation?: string;
  workflowId: string;
  /** The workflow ID as written in the link that opened the draft. */
  draftWorkflowId: string;
  roundId: string;
  /** Parent map-only eval ID from `?map=`, or empty string for a malformed/forged query value. */
  mapEvalId?: string;
}) {
  return (
    <WorkflowFolder workflowId={workflowId}>
      {(folder, userId, failed) => (
        <div className="mx-auto w-full max-w-5xl">
          {failed}
          {folder.owner_id === userId ? (
            <SwitchedOn plugin="eval-creator">
              {mapEvalId === undefined ? (
                <EvalLoad
                  key={JSON.stringify([userId, draftWorkflowId, roundId, variation])}
                  variation={variation}
                  userId={userId}
                  workflowId={workflowId}
                  draftWorkflowId={draftWorkflowId}
                  roundId={roundId}
                  workflowName={folder.name}
                />
              ) : mapEvalId === "" ? (
                <div className="p-4">
                  <Failure text="This map was not found." />
                </div>
              ) : (
                <BuildFromMapLoad
                  key={`${userId} ${draftWorkflowId} ${roundId} ${mapEvalId}`}
                  userId={userId}
                  workflowId={workflowId}
                  draftWorkflowId={draftWorkflowId}
                  roundId={roundId}
                  workflowName={folder.name}
                  mapEvalId={mapEvalId}
                />
              )}
            </SwitchedOn>
          ) : (
            <div className="p-4">
              <Failure text="This refinement was not found." />
            </div>
          )}
        </div>
      )}
    </WorkflowFolder>
  );
}

interface Place {
  readonly userId: string;
  readonly workflowId: string;
  readonly draftWorkflowId: string;
  readonly variation?: string;
  readonly roundId: string;
  readonly workflowName: string;
}

/** The form once what it starts from is read, or why it can't be shown. */
function EvalLoad(place: Place) {
  const { userId, workflowId, draftWorkflowId, roundId, workflowName } = place;
  const variation = useEvalVariation(userId, place.variation);
  const formKey = refinementKeys.evalForm(userId, workflowId, roundId);
  const form = useQuery({ queryKey: formKey, queryFn: ({ signal }) => fetchEvalForm(workflowId, roundId, signal) });
  // The round says which lane it is of, whose settings and saved sign-ins the form starts from.
  const round = useQuery({
    queryKey: refinementKeys.round(userId, workflowId, roundId),
    queryFn: ({ signal }) => fetchRoundPlan(workflowId, roundId, signal),
    staleTime: Infinity,
  });
  const lane = round.data?.lane ?? "";
  useObserveQueryRefusals();
  const client = useQueryClient();
  const settingsKey = [...refinementKeys.settings(userId, workflowId), lane];
  const refused = Boolean(round.data) && isKeyAccessRefused(client, settingsKey);
  const settings = useQuery({
    queryKey: settingsKey,
    notifyOnChangeProps: refused ? "all" : undefined,
    queryFn: ({ signal }) => fetchRefinementSettings(workflowId, lane || undefined, signal),
    enabled: Boolean(round.data),
  });
  const credentials = useRefinementCredentials(userId, workflowId, lane || undefined, Boolean(round.data));
  useLiveSubjects([liveSubject.refinementRound(workflowId, roundId), liveSubject.refinementEvals(userId)], formKey);
  useLiveSubjects([liveSubject.refinement(workflowId), liveSubject.refinementModels(userId)], refinementKeys.settings(userId, workflowId));

  const seed = place.variation === undefined ? undefined : variation.data;
  if (place.variation !== undefined) {
    if (!isVariationSource(place.variation) || variation.isError ||
      (seed && (seed.workflow !== workflowId || seed.round !== roundId))) {
      return <div className="p-4"><Failure text="This variation is unavailable." /></div>;
    }
    if (!seed || !variation.isFetchedAfterMount) {
      return <p role="status" className="p-4 font-mono text-[11px] text-faint">Loading variation…</p>;
    }
  }
  const status = form.error instanceof DatasetRequestError ? form.error.status : undefined;
  if (status === 404) return <div className="p-4"><Failure text="This refinement was not found." /></div>;
  // Without any one of these the form would start from other defaults than the person's.
  if (!form.data || !round.data || !settings.data || refused || !credentials.data) {
    const failed = [form, round, settings, credentials].find((read) => read.isError) ?? (refused ? settings : undefined);
    const why = failed?.error instanceof DatasetRequestError ? failed.error.status : undefined;
    return (
      <div className="p-4">
        {failed ? (
          <Failure text={why === 503 ? UNAVAILABLE : "Could not load this form."} onRetry={() => void failed.refetch()} />
        ) : (
          <p role="status" className="font-mono text-[11px] text-faint">Loading form…</p>
        )}
      </div>
    );
  }
  const level = lane ? settings.data.lane : settings.data.workflow;
  return (
    <Form
      userId={userId}
      workflowId={workflowId}
      draftWorkflowId={draftWorkflowId}
      roundId={roundId}
      workflowName={workflowName}
      lane={lane}
      planLabel={planTitle(round.data)}
      form={form.data}
      seed={seed}
      agentSetting={agentSettingOf(level)}
      credentials={credentials.data}
    />
  );
}

/** Load the build-from-map contract and workflow defaults before showing locked inputs and build fields. */
function BuildFromMapLoad(place: Place & { readonly mapEvalId: string }) {
  const { userId, workflowId, draftWorkflowId, roundId, workflowName, mapEvalId } = place;
  const buildFormKey = refinementKeys.evalBuildForm(userId, mapEvalId);
  const buildForm = useQuery({
    queryKey: buildFormKey,
    queryFn: ({ signal }) => fetchEvalBuildForm(mapEvalId, signal),
  });
  const round = useQuery({
    queryKey: refinementKeys.round(userId, workflowId, roundId),
    queryFn: ({ signal }) => fetchRoundPlan(workflowId, roundId, signal),
    staleTime: Infinity,
  });
  const lane = round.data?.lane ?? "";
  useObserveQueryRefusals();
  const client = useQueryClient();
  const settingsKey = [...refinementKeys.settings(userId, workflowId), lane];
  const refused = Boolean(round.data) && isKeyAccessRefused(client, settingsKey);
  const settings = useQuery({
    queryKey: settingsKey,
    notifyOnChangeProps: refused ? "all" : undefined,
    queryFn: ({ signal }) => fetchRefinementSettings(workflowId, lane || undefined, signal),
    enabled: Boolean(round.data),
  });
  const credentials = useRefinementCredentials(userId, workflowId, lane || undefined, Boolean(round.data));
  useLiveSubjects([liveSubject.refinementRound(workflowId, roundId), liveSubject.refinementEvals(userId)], buildFormKey);
  useLiveSubjects([liveSubject.refinement(workflowId), liveSubject.refinementModels(userId)], refinementKeys.settings(userId, workflowId));

  const mapStatus = buildForm.error instanceof DatasetRequestError ? buildForm.error.status : undefined;
  if (mapStatus === 404) return <div className="p-4"><Failure text="This map was not found." /></div>;
  const roundStatus = round.error instanceof DatasetRequestError ? round.error.status : undefined;
  if (roundStatus === 404) return <div className="p-4"><Failure text="This refinement was not found." /></div>;
  if (!buildForm.data || !round.data || !settings.data || refused || !credentials.data) {
    const failed = [buildForm, round, settings, credentials].find((read) => read.isError) ?? (refused ? settings : undefined);
    const why = failed?.error instanceof DatasetRequestError ? failed.error.status : undefined;
    return (
      <div className="p-4">
        {failed ? (
          <Failure text={why === 503 ? UNAVAILABLE : "Could not load this form."} onRetry={() => void failed.refetch()} />
        ) : (
          <p role="status" className="font-mono text-[11px] text-faint">Loading form…</p>
        )}
      </div>
    );
  }
  const wrongScope =
    buildForm.data.round !== roundId ||
    !buildForm.data.workflow ||
    canonicalUuid(buildForm.data.workflow) !== canonicalUuid(workflowId);
  if (wrongScope) {
    return (
      <div className="p-4">
        <Failure text="This map does not belong to this refinement round." />
      </div>
    );
  }
  const level = lane ? settings.data.lane : settings.data.workflow;
  return (
    <BuildFromMapForm
      userId={userId}
      workflowId={workflowId}
      draftWorkflowId={draftWorkflowId}
      roundId={roundId}
      workflowName={workflowName}
      mapEvalId={mapEvalId}
      lane={lane}
      planLabel={planTitle(round.data)}
      buildForm={buildForm.data}
      agentSetting={agentSettingOf(level)}
      credentials={credentials.data}
    />
  );
}

const BUILD_UNCONFIRMED =
  "We couldn't confirm the start. Press Build from this map again: it won't start a second eval.";

/** Build a child team eval from a completed map: locked mapped inputs, editable build fields and roles. */
function BuildFromMapForm({
  userId,
  workflowId,
  draftWorkflowId,
  roundId,
  workflowName,
  mapEvalId,
  lane,
  planLabel,
  buildForm,
  agentSetting,
  credentials,
}: Place & {
  mapEvalId: string;
  lane: string;
  planLabel: string;
  buildForm: EvalBuildForm;
  agentSetting: RefinementSetting | undefined;
  credentials: RefinementCredentials;
}) {
  const slot = `ge.eval-build-form.v1:${userId}:${draftWorkflowId}:${roundId}:${mapEvalId}`;
  const lockedId = useId();
  const agentsId = useId();
  const shapeId = useId();
  const [kept, setKept] = useState(() => restoreSlot(slot, untouchedBuild));
  const change = (patch: Partial<BuildKept>) => setKept((was) => storeSlot(slot, { ...was, ...patch }));
  const router = useRouter();
  const client = useQueryClient();
  const build = useMutation({
    mutationFn: (sent: EvalBuildRequest) => buildEvalFromMap(mapEvalId, sent),
    onSuccess: (childEvalId, sent) => {
      const id = crypto.randomUUID();
      const renewed = (was: BuildKept) => (was.id === sent.id ? { ...was, id } : was);
      setKept(renewed);
      storeSlot(slot, renewed(restoreSlot(slot, untouchedBuild)));
      void client.invalidateQueries({ queryKey: refinementKeys.evals(userId) });
      router.push(evalHref(childEvalId));
    },
    onError: () => {
      void client.invalidateQueries({ queryKey: refinementKeys.evalBuildForm(userId, mapEvalId) });
      // The live reads stop while a request is out, so a key withdrawn meanwhile may still be listed.
      void client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId) });
    },
  });
  const starting = build.isPending || build.isSuccess;
  /** Change what is kept. A refusal shown was about the earlier request, so it goes;
   *  a press still out, or one that may have gone through, keeps its notice and holds the button. */
  const edit = (patch: Partial<BuildKept>) => {
    if (pressRefused(build.error)) build.reset();
    change(patch);
  };

  const valueOf = (name: string) => kept.values[name] ?? (buildForm.fields.find((field) => field.name === name)?.default ?? "");
  const reviewed = REVIEWED.some((name) => valueOf(name) !== false);
  const roles = resolveRoles({
    allRoles: buildForm.roles,
    maps: false,
    reviewed,
    draft: kept,
    agentSetting,
    credentials,
    lane,
    workflowName,
  });
  const missing = missingRoles(roles);
  const typed = buildForm.fields.some((field) => field.type === "number" && Boolean(kept.values[field.name]));
  useLeaveGuard(typed, LEAVE);

  /** Build the strict build-from-map payload: only action UUID, roles, and changed build_form.fields. */
  function sent(): EvalBuildRequest {
    const editable: Record<string, number | boolean> = {};
    for (const field of buildForm.fields) {
      const value = kept.values[field.name];
      if (value === undefined || value === "") continue;
      editable[field.name] = field.type === "number" ? Number(value) : Boolean(value);
    }
    return { id: kept.id, roles: rolesPayload(roles), ...editable };
  }

  const control = (field: EvalField, hideHelp = false) => (
    <FieldControl
      key={field.name}
      field={field}
      value={valueOf(field.name)}
      hideHelp={hideHelp}
      onValue={(value) => edit({ values: { ...kept.values, [field.name]: value } })}
    />
  );
  const limits = buildForm.fields.filter((field) => field.name.endsWith("_timeout_minutes"));
  const limitHint = stageLimitsHint(buildForm, limits);
  const gates = buildForm.fields.filter((field) => field.type === "boolean");
  const rest = buildForm.fields.filter((field) => !limits.includes(field) && !gates.includes(field));
  const startable = buildForm.actions.some((action) => action.id === "start");

  const error = build.error;
  let failed: string | null = null;
  if (error) {
    const status = error instanceof DatasetRequestError ? error.status : undefined;
    if (status === 404) failed = "This map was not found.";
    else failed = pressRefused(error) ? pressFailure(error, "eval") : BUILD_UNCONFIRMED;
  }

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (startable && !missing.length && !starting) build.mutate(sent());
      }}
    >
      <header className="space-y-1.5 border-b border-border px-4 py-3">
        <WorkflowCrumbs
          items={[
            { label: "Workflows", href: tasksSectionHref("workflows") },
            { label: workflowName, href: workflowHref(workflowId) },
            { label: planLabel, href: workflowRoundHref(workflowId, roundId) },
          ]}
        />
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="min-w-0 flex-1 break-words text-[15px] font-medium">Build from this map</h1>
          <Link className="button-secondary" href={evalHref(mapEvalId)}>
            Saved map
          </Link>
          {startable ? (
            <button
              type="button"
              className="button-secondary"
              disabled={starting}
              onClick={() => {
                build.reset();
                setKept(storeSlot(slot, untouchedBuild()));
              }}
            >
              Start over
            </button>
          ) : null}
        </div>
      </header>
      <div className="space-y-4 p-4">
        {buildForm.mapped ? <LockedMappedInputs id={lockedId} mapped={buildForm.mapped} /> : null}
        {buildForm.refused ? (
          <div role="alert" className="surface-card space-y-2 p-4 text-[12.5px]">
            <p className="break-words text-err">{buildForm.refused.summary}</p>
            <p className="flex flex-wrap gap-3 text-[12px]">
              <Link className="text-accent underline" href={evalHref(mapEvalId)}>Back to saved map</Link>
              <Link className="text-accent underline" href={workflowRoundHref(workflowId, roundId)}>Open round plan</Link>
            </p>
          </div>
        ) : null}
        {startable ? (
          <>
            <AgentsSection
              id={agentsId}
              userId={userId}
              roles={roles}
              draft={kept}
              agentSetting={agentSetting}
              onChange={edit}
            />
            <section aria-labelledby={shapeId} className="surface-card space-y-3 p-4">
              <h2 id={shapeId} className="text-[12.5px] font-medium">Shape &amp; gates</h2>
              {rest.length ? (
                <div className="grid gap-3 sm:grid-cols-2">
                  {rest.map((field) => control(field))}
                </div>
              ) : null}
              {gates.length ? (
                <fieldset className="flex flex-wrap gap-4">
                  <legend className="mb-1 text-[12px] text-muted">Gates</legend>
                  {gates.map((field) => control(field))}
                </fieldset>
              ) : null}
              {limits.length ? (
                <details>
                  <summary className="cursor-pointer text-[12px] text-muted">Time limits</summary>
                  <div className="space-y-1 py-2 text-[11.5px] text-muted">
                    <p>Blank: no limit of its own. The whole eval stops at 4 hours.</p>
                    {limitHint.hint ? <p>{limitHint.hint}</p> : null}
                  </div>
                  <div className="grid gap-3 sm:grid-cols-2">
                    {limits.map((field) => control(field, limitHint.hoisted && STAGE_LIMITS.includes(field.name)))}
                  </div>
                </details>
              ) : null}
            </section>
            <div className="space-y-2">
              <MachineCost id="eval-build-cost" what="This eval" />
              {failed ? <p role="alert" className="text-[12px] text-err"><CreditRefusalText text={failed} /></p> : null}
              <div className="flex flex-wrap items-center gap-3">
                <button
                  type="submit"
                  className="button-primary"
                  disabled={missing.length > 0 || starting}
                  aria-describedby="eval-build-cost"
                >
                  {starting ? "Starting…" : "Build from this map"}
                </button>
                {missing.length ? <p className="text-[11.5px] text-warn">Choose {listed(missing)}.</p> : null}
              </div>
            </div>
          </>
        ) : null}
      </div>
    </form>
  );
}

/** Read-only source inputs carried from the parent map; plain text only, never editable or raw JSON. */
function LockedMappedInputs({ id, mapped }: { id: string; mapped: EvalBuildMapped }) {
  const networkLabel = mapped.network === null ? "Default" : (NETWORK_WORDS.get(mapped.network) ?? mapped.network);
  return (
    <section aria-labelledby={id} className="surface-card space-y-3 p-4 text-[12px]">
      <h2 id={id} className="text-[12.5px] font-medium">Locked from saved map</h2>
      <dl className="grid gap-x-4 gap-y-2 sm:grid-cols-2">
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Source</dt>
          <dd className="break-all">
            {mapped.repository} · commit <span className="font-mono">{mapped.commit.slice(0, 7)}</span>
          </dd>
        </div>
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Folder</dt>
          <dd className="break-all font-mono">{mapped.folder}</dd>
        </div>
        {mapped.must_do ? (
          <div className="min-w-0 space-y-0.5 sm:col-span-2">
            <dt className="text-muted">Evaluation objective</dt>
            <dd className="whitespace-pre-wrap break-words">{mapped.must_do}</dd>
          </div>
        ) : null}
        {mapped.scenarios ? (
          <div className="min-w-0 space-y-0.5">
            <dt className="text-muted">Scenarios</dt>
            <dd className="whitespace-pre-wrap break-words">{mapped.scenarios}</dd>
          </div>
        ) : null}
        {mapped.success_criteria ? (
          <div className="min-w-0 space-y-0.5">
            <dt className="text-muted">What success looks like</dt>
            <dd className="whitespace-pre-wrap break-words">{mapped.success_criteria}</dd>
          </div>
        ) : null}
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Approved refinement rubric</dt>
          <dd>{mapped.use_refinement_rubric ? "Used" : "Not used"}</dd>
        </div>
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Team time limit</dt>
          <dd>{formatTeamDuration(mapped.team_timeout_seconds)}</dd>
        </div>
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Network</dt>
          <dd>{networkLabel}</dd>
        </div>
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">MCP servers</dt>
          <dd className="break-words">{mapped.mcps.length > 0 ? mapped.mcps.join(", ") : "None"}</dd>
        </div>
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Team members</dt>
          <dd className="break-words">{mapped.members.length > 0 ? mapped.members.join(", ") : "None"}</dd>
        </div>
        <div className="min-w-0 space-y-0.5">
          <dt className="text-muted">Recorded runs</dt>
          <dd className="break-all font-mono">{mapped.runs.length > 0 ? mapped.runs.join(", ") : "None"}</dd>
        </div>
      </dl>
    </section>
  );
}

// Review note: appCli knows each CLI the service offers a role (codex, claude-code, agy), so here, in
// firstAgent and in Team two unknown names are never compared as equal.
/** The models a role on *cli* can take: its default, then those the workflow's settings list for that CLI. */
function setupOf(role: EvalFormRole, saved: RefinementSetting | undefined): RefinementSetting {
  return {
    name: role.role,
    type: "agent",
    label: role.label,
    help: "",
    choices: role.clis.map((cli) => {
      const listed = saved?.choices.find((choice) => appCli(choice.value) === appCli(cli.value))?.models ?? [];
      const own = cli.model && !listed.some((model) => model.value === cli.model) ? [{ value: cli.model, efforts: cli.efforts }] : [];
      return { value: cli.value, label: cli.label, models: [...own, ...listed] };
    }),
    value: null,
    instead: null,
    set: false,
    inheritedFrom: "",
    withheld: null,
    text: null,
    placeholder: null,
    defaultText: null,
  };
}

/** *cli* with the model and effort a role takes on it unless others are picked. */
function onCli(role: EvalFormRole, cli: string): RoleAgent {
  const offered = role.clis.find((each) => each.value === cli);
  return { cli: offered?.value ?? "", model: offered?.model ?? null, effort: offered?.effort ?? "" };
}

/** The agent saved for the lane or workflow (the builder's alone), then the role's pick under Settings, Plugins,
 * then its default, on the workflow's model if that names none. The judge has no default and starts unpicked. */
function firstAgent(role: EvalFormRole, saved: RefinementSetting | undefined, picks: readonly PluginPick[]): RoleAgent {
  const pick = saved?.value as AgentPick | undefined;
  const theirs = pick && role.clis.find((each) => appCli(each.value) === appCli(pick.cli));
  const builds = role.role === "builder" && theirs ? { cli: theirs.value, model: pick.model || theirs.model, effort: pick.effort } : null;
  if (builds && saved?.inheritedFrom !== "default") return builds;
  // Review note: a pick names its CLI as the app does (`claude-code`), and only the service's own name needs `appCli`.
  for (const { agent } of picks) {
    const cli = role.clis.find((each) => appCli(each.value) === agent.cli);
    if (cli) return { cli: cli.value, model: agent.model || cli.model, effort: agent.effort };
  }
  if (builds) return builds;
  const start = onCli(role, role.default ?? "");
  return { ...start, model: start.model ?? (theirs?.value === start.cli ? pick?.model || null : null) };
}

/** "a skill, a CLI and a model for the judge and a key or sign-in for the review". */
function listed(items: readonly string[]): string {
  return items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`;
}

/** Offer saved settings through the current field controls, leaving unavailable choices at their defaults. */
function variationValues(form: EvalForm, seed: EvalVariation): Record<string, string | boolean> {
  const values: Record<string, string | boolean> = {};
  for (const field of form.fields) {
    const value = seed[field.name as keyof EvalVariation];
    if (value == null || (field.choices && !field.choices.some((choice) => choice.value === value))) continue;
    values[field.name] = typeof value === "boolean" ? value : Array.isArray(value) ? value.join(", ") : String(value);
  }
  return values;
}

/** The form: what is picked and typed, what is still missing, and the start. */
function Form({ userId, workflowId, draftWorkflowId, roundId, workflowName, lane, planLabel, form, seed, agentSetting, credentials }: Place & {
  seed?: EvalVariation;
  lane: string;
  planLabel: string;
  form: EvalForm;
  /** The workflow's agent setting, at the round's level. */
  agentSetting: RefinementSetting | undefined;
  credentials: RefinementCredentials;
}) {
  const slot = `ge.eval-form.v1:${userId}:${draftWorkflowId}:${roundId}` + (seed ? `:variation:${seed.variation_of}` : "");
  const briefId = useId();
  const agentsId = useId();
  const shapeId = useId();
  const [kept, setKept] = useState(() => restoreSlot(slot, () => untouched(form, seed)));
  // Review note: React may run this updater twice, and `restoreSlot` as an initializer. The updater writes the
  // same text to the same key again, and a second `restoreSlot` reads what the first one stored.
  /** Change what is kept. */
  const change = (patch: Partial<Kept>) => setKept((was) => storeSlot(slot, { ...was, ...patch }));
  const router = useRouter();
  const client = useQueryClient();
  const start = useMutation({
    mutationFn: (sent: EvalStartRequest) => startEval(workflowId, roundId, sent),
    onSuccess: (evalId, sent) => {
      // The next start is another eval, so the id this press sent is renewed, and only that one:
      // what was typed since stays, as does the id of a form opened again and started over.
      const id = crypto.randomUUID();
      /** *was* with a new id in place of the one this press sent. */
      const renewed = (was: Kept) => {
        if (was.buildId === sent.id) return { ...was, buildId: id };
        return was.id === sent.id ? { ...was, id } : was;
      };
      setKept(renewed);
      storeSlot(slot, renewed(restoreSlot(slot, () => untouched(form, seed))));
      void client.invalidateQueries({ queryKey: refinementKeys.evals(userId) });
      router.push(evalHref(evalId));
    },
    onError: () => {
      void client.invalidateQueries({ queryKey: refinementKeys.evalForm(userId, workflowId, roundId) });
      // The live reads stop while a request is out, so a key withdrawn meanwhile may still be listed.
      void client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId) });
    },
  });
  // A start is under way until the eval's page has opened, which takes this form down; Back mounts a new one.
  const starting = start.isPending || start.isSuccess;
  /** Change what is kept. A refusal shown was about the earlier request, so it goes;
   *  a press still out, or one that may have gone through, keeps its notice and holds the button. */
  const edit = (patch: Partial<Kept>) => {
    if (pressRefused(start.error)) start.reset();
    change(patch);
  };

  const values = seed ? { ...variationValues(form, seed), ...kept.values } : kept.values;
  const hasTeam = Boolean(form.team && !form.team.reason);
  // With no skill folder to test, only a team's eval can be started, so the form starts on it.
  const teamOnly = hasTeam && !form.folders.length && !form.cut;
  /** What a field holds: what was typed or picked, else what the form offers. */
  const valueOf = (name: string) =>
    values[name] ?? (name === "type" && teamOnly ? "mac" : (form.fields.find((field) => field.name === name)?.default ?? ""));
  // Review note: the service sends both gate fields with every form, so a missing one can't hold the review on.
  const reviewed = REVIEWED.some((name) => valueOf(name) !== false);
  const only = form.folders.length === 1 && !form.cut ? form.folders[0] : "";
  const picked = form.folders.includes(kept.folder) ? kept.folder : only;
  /** The team, when the type picked is a team's eval, which is started with the team's folder. */
  const team = hasTeam && valueOf("type") === "mac" ? form.team : undefined;
  const packs = team ? form.state_packs : undefined;
  const pack = packs?.find((item) => item.id === kept.statePack);
  const evalPlans = form.eval_plans;
  const evalPlan = evalPlans?.find((item) => item.id === kept.evalPlanId);
  /** The action the service offers under *id*. */
  const offer = (id: string) => form.actions.find((action) => action.id === id);
  /** The build a team can have instead of a map, when the service offers both. */
  const build = team && offer("map_workflow") ? offer("build_eval") : undefined;
  const building = Boolean(build) && kept.builds;
  // Review note: a service that offers no build only maps, and a build is never taken from what it leaves out.
  // `team.map_only` says nothing more: every service version has sent true.
  const maps = Boolean(team) && !building;
  const commit = form.source.commit;
  const savedTeam = kept.teamDraft;
  const draft = maps && savedTeam?.commit === commit ? savedTeam?.overrides : undefined;
  const visible = form.fields.filter(
    (field) =>
      (!field.only_with || valueOf(field.only_with.field) === field.only_with.value) &&
      (!maps || mapUses(field.name)) &&
      // The engine ignores the solver's limit for a team.
      !(team && field.name === "solver_timeout_minutes"),
  );
  const teamLimit = maps && commit ? visible.find((field) => field.name === TEAM_TIMEOUT) : undefined;
  const timing = teamTiming(draft, teamLimit, valueOf(TEAM_TIMEOUT));
  const overrides = draft ? timing.overrides : undefined;
  const needsLimit = Boolean(team) && form.runs.length === 1 && form.runs[0].needs_time_limit;
  const limit = teamLimit ? timing.overrides?.timeout_sec : valueOf(TEAM_TIMEOUT);
  const folder = team ? (team.folder ?? "") : (form.cut && kept.extra.trim()) || picked;
  const rubric = form.rubric.available && (kept.rubric ?? seed?.use_refinement_rubric ?? form.rubric.default);

  /** What a build takes for a role, or undefined when no build is picked. */
  const taken = (name: string) => (building ? build?.input.find((each) => each.name === name) : undefined);
  /** Where a role's pick is kept: apart for a build that limits its CLIs, so a map's pick is there again. */
  const place = (name: string) => (taken(name)?.choices ? `build ${name}` : name);
  /** The roles this eval runs, each with the CLIs it may use. */
  const offered = form.roles
    .filter((role) => (maps ? role.role === "builder" : (!building || taken(role.role)) && (role.role !== "review" || reviewed)))
    .map((role) => {
      const choices = taken(role.role)?.choices;
      return choices ? { ...role, clis: role.clis.filter((cli) => choices.includes(cli.value)) } : role;
    });
  const builder = offered.find((role) => role.role === "builder");
  const roles = offered
    .map((role) => {
      /** What a role holds: what was picked here, else what it starts with. */
      const own = (each: EvalFormRole) => {
        const chosen = kept.agents[place(each.role)];
        if (chosen) return chosen;
        const mapped = kept.agents[each.role];
        if (mapped && each.clis.some((cli) => cli.value === mapped.cli)) return mapped;
        if (seed) return onCli(each, "");
        return firstAgent(each, agentSetting, picksFor(credentials, "eval-creator", each.role));
      };
      const builds = builder ? own(builder) : null;
      const sameable = role.role === "solver" && builds !== null && role.clis.some((cli) => cli.value === builds.cli);
      const same = sameable && kept.sameSolver;
      const agent = same ? builds! : own(role);
      const key = `${same ? "builder" : role.role} ${agent.cli}`;
      const cliName = role.clis.find((cli) => cli.value === agent.cli)?.label ?? agent.cli;
      const signIn = signInOf(credentials, { role: role.role, cli: agent.cli, cliName, lane, workflowName });
      // Review note: a model pick and a manual pick live in different fields, and a withdrawn model pick
      // is not skipped for the manual one: that would hide the account the owner picked the model under.
      /** A pick kept in the tab, kept even when it is no longer offered, so it never falls back to a default. */
      let credential = agent.credentialId || kept.picks[key] || "";
      if (same && !credential) {
        // The solver that is the builder signs in as the builder does: what is picked, else what is
        // saved for it. Settings save none for the solver, so sending none leaves both on the default.
        const theirs = signInOf(credentials, { role: "builder", cli: agent.cli, cliName, lane, workflowName });
        credential = theirs?.saved?.problem ? "" : (theirs?.saved?.credential?.credential_id ?? "");
      }
      const offered = same
        ? signInOf(credentials, { role: "builder", cli: agent.cli, cliName, lane, workflowName })?.offered
        : signIn?.offered;
      const gone = Boolean(credential && !offered?.some((each) => each.credential_id === credential));
      return { role, sameable, same, agent, key, signIn, credential, gone };
    });

  // Review note: a model marked "not offered" does not hold Start, as on the settings page: a list can be
  // behind, and what a key can run is checked when the job is admitted.
  const missing = [
    ...(folder ? [] : ["a skill"]),
    ...missingRoles(roles),
    ...(needsLimit && timing.valid && !limit ? ["a team time limit"] : []),
  ];
  const typed = Boolean(kept.teamDraft || (kept.extra.trim() && kept.extra !== seed?.folder)) || form.fields.some((field) => (field.type === "long_text" || field.type === "number") && Boolean(kept.values[field.name]));
  useLeaveGuard(typed, LEAVE);

  /** Build the request from visible edits and seeded variation values, skipping empty strings and unset fields. */
  function sent(): EvalStartRequest {
    const submitted: Record<string, string | number | boolean> = {};
    for (const field of visible) {
      if (overrides && field.name === TEAM_TIMEOUT) continue;
      const value = values[field.name];
      if (value === undefined || value === "") continue;
      submitted[field.name] = field.type === "number" ? Number(value) : value;
    }
    // The form may stand on the team without anyone having picked it.
    if (team) submitted.type = "mac";
    return {
      id: building ? kept.buildId : kept.id,
      // An empty commit is never sent: the service refuses an unpublished build, so its form has no Start.
      commit: commit ?? "",
      folder,
      roles: rolesPayload(roles),
      use_refinement_rubric: rubric,
      ...(team ? { map_only: maps } : {}),
      ...(seed ? { variation_of: seed.variation_of } : {}),
      ...(pack ? { state_pack: pack.id, base: pack.base } : {}),
      ...(evalPlan ? { eval_plan_id: evalPlan.id, eval_plan_revision: evalPlan.revision } : {}),
      ...(overrides ? { team_overrides: overrides } : {}),
      values: submitted,
    };
  }

  /** A field's own control, by the type its record names. */
  const control = (field: EvalField, hideHelp = false) => (
    <FieldControl
      key={field.name}
      field={field}
      value={valueOf(field.name)}
      hideHelp={hideHelp}
      onValue={(value) => edit({ values: { ...kept.values, [field.name]: value } })}
    />
  );
  const texts = visible.filter((field) => field.type === "long_text");
  const pairTexts = texts.filter((field) => BRIEF_PAIR.includes(field.name));
  const soloTexts = texts.filter((field) => !BRIEF_PAIR.includes(field.name));
  const legacyLimit = teamLimit ? (
    <div className="space-y-1">
      {control(teamLimit)}
      {timing.minuteProblem ? <p role="alert" className="text-[12px] text-err">{timing.minuteProblem}</p> : null}
    </div>
  ) : null;
  const limits = visible.filter((field) => field.name.endsWith("_timeout_minutes") && field !== teamLimit && !(needsLimit && field.name === TEAM_TIMEOUT));
  const limitHint = stageLimitsHint(form, limits);
  const gates = visible.filter((field) => field.type === "boolean");
  const rest = visible.filter((field) => field !== teamLimit && !texts.includes(field) && !limits.includes(field) && !gates.includes(field));
  const countsText = prefillSummary(form.counts);
  const sections = sectionLine(form.rubric.sections);
  const hasSource = Boolean(form.source.repository && form.source.commit);
  const startable = form.actions.some((action) => action.id === "start");
  const canStart = startable && !missing.length && !starting && timing.valid;
  const button = building ? BUILD : maps ? MAP : "Start eval";
  const error = start.error;
  const mapped = start.variables?.map_only;
  /** What the button that was pressed is called, whatever the form has changed to since. */
  const pressed = mapped === undefined ? "Start" : mapped ? MAP : BUILD;
  const teamProblems = error instanceof EvalTeamStartError
    && start.variables?.commit === commit
    && JSON.stringify(start.variables.team_overrides) === JSON.stringify(overrides)
    ? error.problems : undefined;
  let failed: string | null = null;
  if (error) {
    const status = error instanceof DatasetRequestError ? error.status : undefined;
    if (status === 404) failed = "This refinement was not found.";
    // A press the app says it never sent has its own words; past that, no answer may mean it was made.
    else failed = pressRefused(error) ? pressFailure(error, "eval") : unconfirmed(pressed);
  }

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (canStart) start.mutate(sent());
      }}
    >
      <header className="space-y-1.5 border-b border-border px-4 py-3">
        <WorkflowCrumbs
          items={[
            { label: "Workflows", href: tasksSectionHref("workflows") },
            { label: workflowName, href: workflowHref(workflowId) },
            { label: planLabel, href: workflowRoundHref(workflowId, roundId) },
          ]}
        />
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="min-w-0 flex-1 break-words text-[15px] font-medium">{seed ? "Make variation" : "Make an eval"}</h1>
          <button
            type="button"
            className="button-secondary"
            disabled={starting}
            onClick={() => {
              start.reset();
              setKept(storeSlot(slot, untouched(form, seed)));
            }}
          >
            Start over
          </button>
        </div>
      </header>
      <div className="space-y-4 p-4">
        {seed ? (
          <div className="flex flex-wrap items-center gap-3 text-[12.5px]">
            <VariationSource source={seed.eval} preview />
            {seed.variation_of !== seed.eval ? <VariationSource source={seed.variation_of} preview /> : null}
            {seed.commit ? <span className="text-muted">Original commit {seed.commit.slice(0, 7)}</span> : null}
          </div>
        ) : null}
        {hasSource || countsText ? (
          <p className="break-words text-[12.5px]">
            {hasSource ? (
              <>
                <span className="text-muted">Source</span> {form.source.repository} · commit{" "}
                <span className="font-mono">{form.source.commit!.slice(0, 7)}</span>
              </>
            ) : null}
            {hasSource && countsText ? <span className="text-faint"> · </span> : null}
            {countsText ? <span className="text-muted">{countsText}</span> : null}
          </p>
        ) : null}
        {form.newer_round ? (
          <p className="text-[12px] text-warn">
            There is a newer refinement of this lane.{" "}
            <Link className="underline" href={workflowRoundHref(workflowId, form.newer_round)}>Open its plan</Link>. This form starts the one you opened.
          </p>
        ) : null}
        {form.running.length ? (
          <p className="text-[12px] text-warn">
            An eval of this refinement is running. <Link className="underline" href={evalHref(form.running[0])}>Open it</Link>
          </p>
        ) : null}
        <section aria-labelledby={briefId} className="surface-card space-y-3 p-4">
          <h2 id={briefId} className="text-[12.5px] font-medium">Evaluation brief</h2>
          {team ? null : (
            <Skills form={form} folder={picked} extra={kept.extra} onFolder={(next) => edit({ folder: next, extra: "" })} onExtra={(extra) => edit({ extra, folder: "" })} />
          )}
          {soloTexts.map((field) => control(field))}
          {pairTexts.length ? (
            <div className="grid gap-3 sm:grid-cols-2">
              {pairTexts.map((field) => control(field))}
            </div>
          ) : null}
          <div className="space-y-1">
            <label className="flex items-start gap-2 text-[12.5px]">
              <input type="checkbox" checked={rubric} disabled={!form.rubric.available} onChange={(event) => edit({ rubric: event.target.checked })} />
              Use the approved refinement as the rubric
            </label>
            {form.rubric.available ? null : (
              <p className="text-[11.5px] text-muted">Not available: the approved plan has no numbered list of changes.</p>
            )}
            {sections ? <p className="text-[11.5px] text-muted">{sections}</p> : null}
          </div>
        </section>
        <section aria-labelledby={agentsId} className="@container surface-card space-y-1 p-4">
          <h2 id={agentsId} className="text-[12.5px] font-medium">Agents</h2>
          <div aria-hidden="true" className={`hidden pb-1 font-mono text-[10.5px] text-faint @[52rem]:grid ${ROLE_ROW_GRID}`}>
            <span>Role</span>
            <span>CLI</span>
            <div className="@container min-w-0">
              <div className={`grid min-w-0 gap-2 ${MODEL_EFFORT_GRID}`}>
                <span>Model</span>
                <span>Effort</span>
              </div>
            </div>
            <span>Sign-in or key</span>
          </div>
          <div className="divide-y divide-border">
            {roles.map(({ role, sameable, same, agent, key, signIn, credential, gone }) => (
              <div key={role.role}>
                {sameable ? (
                  <label className="flex items-center gap-2 pt-2.5 text-[12.5px]">
                    <input type="checkbox" checked={same} onChange={(event) => edit({ sameSolver: event.target.checked })} />
                    Solver: same as builder
                  </label>
                ) : null}
                {same ? null : (
                  <EvalRoleField
                    userId={userId}
                    setting={setupOf(role, agentSetting)}
                    agent={agent}
                    onAgent={(next) => edit({ agents: { ...kept.agents, [place(role.role)]: next } })}
                    onCli={(cli) => edit({ agents: { ...kept.agents, [place(role.role)]: onCli(role, cli) } })}
                    signIn={signIn}
                    picked={credential}
                    gone={gone}
                    onPick={(id) => edit({
                      picks: { ...kept.picks, [key]: id },
                      ...(agent.credentialId ? { agents: { ...kept.agents, [place(role.role)]: { ...agent, credentialId: undefined } } } : {}),
                    })}
                    help={role.role === "judge" ? JUDGE_HELP : undefined}
                  />
                )}
              </div>
            ))}
          </div>
        </section>
        <section aria-labelledby={shapeId} className="surface-card space-y-3 p-4">
          <h2 id={shapeId} className="text-[12.5px] font-medium">Shape &amp; gates</h2>
          {team ? <Team team={team} clis={form.roles.flatMap((role) => role.clis)} /> : null}
          {team?.run_issue ? <p className="text-[11.5px] text-warn">{team.run_issue.summary}</p> : null}
          {build ? (
            <TeamEvals
              builds={building}
              disabled={starting}
              onBuilds={(next) => {
                // Review note: switching map/build moves to the other request id, so the notice of the one
                // left behind goes with it. A later review asked to keep an unconfirmed notice here.
                start.reset();
                change({ builds: next });
              }}
            />
          ) : null}
          {packs?.length ? (
            <div className="space-y-1.5">
              <label className="grid min-w-0 gap-1 text-[12px] text-muted">
                Starting state
                <select
                  className="input w-full min-w-0 text-[12px]"
                  value={pack?.id ?? ""}
                  onChange={(event) => edit({ statePack: event.target.value })}
                >
                  <option value="">No state pack</option>
                  {packs.map((offer) => (
                    <option key={offer.id} value={offer.id}>
                      {offer.name}{offer.name === offer.id ? "" : ` (${offer.id})`} · {offer.base}
                    </option>
                  ))}
                </select>
              </label>
              {pack ? (
                <div className="grid gap-1 text-[12px] [overflow-wrap:anywhere] sm:grid-cols-2">
                  <p><span className="text-muted">Sanitized state pack</span> {pack.name}</p>
                  <p><span className="text-muted">Base environment</span> {pack.base}</p>
                  <p><span className="text-muted">Work repository</span> {pack.work_repo} · <code>{pack.initial_checkout.slice(0, 7)}</code></p>
                  <p><span className="text-muted">Captured</span> <time dateTime={pack.captured_at}>{pack.captured_at}</time></p>
                  <p><span className="text-muted">Lane / run</span> {pack.lane} / {pack.run}</p>
                </div>
              ) : null}
            </div>
          ) : null}
          {evalPlans?.length ? (
            <div className="space-y-1.5">
              <label className="grid min-w-0 gap-1 text-[12px] text-muted">
                Saved eval plan
                <select
                  className="input w-full min-w-0 text-[12px]"
                  value={evalPlan?.id ?? ""}
                  onChange={(event) => edit({ evalPlanId: event.target.value })}
                >
                  <option value="">No saved eval plan</option>
                  {evalPlans.map((offer) => (
                    <option key={offer.id} value={offer.id}>
                      {offer.name}{offer.name === offer.id ? "" : ` (${offer.id})`}{offer.base_gym ? ` · ${offer.base_gym}` : ""}
                    </option>
                  ))}
                </select>
              </label>
              {evalPlan ? (
                <div className="grid gap-1 text-[12px] [overflow-wrap:anywhere] sm:grid-cols-2">
                  <p><span className="text-muted">Saved eval plan</span> {evalPlan.name}</p>
                  <p><span className="text-muted">Revision</span> <code>{evalPlan.revision.slice(0, 12)}</code></p>
                  {evalPlan.base_gym ? <p><span className="text-muted">Base gym</span> {evalPlan.base_gym}</p> : null}
                  {evalPlan.state_pack_id ? <p><span className="text-muted">Linked state pack</span> {evalPlan.state_pack_id}</p> : null}
                  <p>
                    <span className="text-muted">Scope</span>{" "}
                    {countLabel(evalPlan.in_scope_count, "in-scope component")} · {countLabel(evalPlan.gap_count, "gap")}
                  </p>
                </div>
              ) : null}
            </div>
          ) : null}
          {maps && commit ? (
            <TeamEditor
              key={`${kept.id} ${commit}`}
              userId={userId}
              workflowId={workflowId}
              roundId={roundId}
              commit={commit}
              disabled={starting}
              draft={draft}
              timing={timing}
              legacyLimit={legacyLimit}
              startProblems={teamProblems}
              onEdit={(patch) => edit({ teamDraft: { commit, overrides: { ...draft, ...patch } } })}
            />
          ) : null}
          <div className="grid gap-3 sm:grid-cols-2">
            {rest.map((field) => control(field))}
            {form.team?.reason ? <p className="text-[11.5px] text-muted sm:col-span-2">{form.team.reason.summary}</p> : null}
          </div>
          {gates.length ? (
            <fieldset className="flex flex-wrap gap-4">
              <legend className="mb-1 text-[12px] text-muted">Gates</legend>
              {gates.map((field) => control(field))}
            </fieldset>
          ) : null}
          {/* Review note: the page's notes are kept on purpose. The ticket asks why a switch is off, and the
              4 hours is a limit a person would otherwise meet by surprise. */}
          <details>
            <summary className="cursor-pointer text-[12px] text-muted">Time limits</summary>
            <div className="space-y-1 py-2 text-[11.5px] text-muted">
              <p>Blank: no limit of its own. The whole eval stops at 4 hours.</p>
              {limits.some((field) => field.name === "map_timeout_minutes") ? (
                <p>The mapping deadline is different: blank inherits the builder and review limit, and 0 means none.</p>
              ) : null}
              {limitHint.hint ? <p>{limitHint.hint}</p> : null}
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              {limits.map((field) => control(field, limitHint.hoisted && STAGE_LIMITS.includes(field.name)))}
            </div>
          </details>
        </section>
        {form.refused ? <p className="text-[12.5px] text-err">{form.refused.summary}</p> : null}
        {startable ? (
          <div className="space-y-2">
            <MachineCost id="eval-cost" what={building ? "This map and build" : "This eval"} />
            {failed ? <p role="alert" className="text-[12px] text-err"><CreditRefusalText text={failed} /></p> : null}
            <div className="flex flex-wrap items-center gap-3">
              <button type="submit" className="button-primary" disabled={!canStart} aria-describedby="eval-cost">
                {starting ? "Starting…" : button}
              </button>
              {missing.length ? <p className="text-[11.5px] text-warn">Choose {listed(missing)}.</p> : null}
            </div>
          </div>
        ) : null}
      </div>
    </form>
  );
}

/** Whether a team's eval stops at the map or builds from it. */
function TeamEvals({ builds, disabled, onBuilds }: { builds: boolean; disabled: boolean; onBuilds: (builds: boolean) => void }) {
  const id = useId();
  return (
    <fieldset className="space-y-2" disabled={disabled}>
      <legend className="text-[12.5px]">What should this eval do?</legend>
      {TEAM_EVALS.map((choice) => (
        <div key={choice.label}>
          <label className="flex items-center gap-1.5 text-[12.5px]">
            <input
              type="radio"
              name={id}
              checked={builds === choice.builds}
              aria-describedby={`${id}-${choice.builds}`}
              onChange={() => onBuilds(choice.builds)}
            />
            {choice.label}
          </label>
          <p id={`${id}-${choice.builds}`} className="pl-5 text-[11.5px] text-muted">{choice.says}</p>
        </div>
      ))}
    </fieldset>
  );
}

/** Who is in the team whose workflow the eval maps. */
function Team({ team, clis }: { team: EvalTeam; clis: EvalFormRole["clis"] }) {
  return (
    <fieldset className="space-y-1">
      <legend className="text-[12.5px]">
        Team
        {team.folder && team.folder !== "." ? <> in <span className="font-mono">{team.folder}</span></> : null}
      </legend>
      <ul className="space-y-0.5 text-[12px]">
        {team.members.map((member, place) => (
          <li key={place} className="break-words">
            <span className="font-mono">{member.name}</span>
            {[clis.find((cli) => appCli(cli.value) === appCli(member.cli))?.label ?? member.cli, member.model, member.effort, member.role, member.start === "now" ? "starts at once" : "starts on a message"]
              .filter(Boolean)
              .map((part) => ` · ${part}`)
              .join("")}
          </li>
        ))}
      </ul>
    </fieldset>
  );
}

/** Which of the changed skills the eval tests, by plugin. */
function Skills({ form, folder, extra, onFolder, onExtra }: {
  form: EvalForm;
  folder: string;
  extra: string;
  onFolder: (folder: string) => void;
  onExtra: (folder: string) => void;
}) {
  if (!form.folders.length && !form.cut) return <p className="text-[12.5px] text-muted">This refinement changed no skill or plugin.</p>;
  /** A folder's plugin, "" for one that is under none, and its own name. */
  const named = (path: string) => {
    const [above, below] = path.includes("/skills/") ? path.split("/skills/") : ["", path.replace(/^skills\//, "")];
    return { plugin: above.split("/").at(-1) ?? "", name: below };
  };
  const plugins = [...new Set(form.folders.map((path) => named(path).plugin))];
  return (
    <fieldset className="space-y-2">
      <legend className="text-[12.5px]">Which skill should this eval test?</legend>
      {form.folders.length > 1 ? (
        <p className="text-[11.5px] text-muted">This refinement changed {form.folders.length} folders. An eval covers one of them.</p>
      ) : null}
      {plugins.map((plugin) => (
        <div key={plugin} className="flex flex-wrap items-center gap-x-4 gap-y-1">
          {plugin ? <span className="font-mono text-[11px] text-faint">{plugin}</span> : null}
          {form.folders.filter((path) => named(path).plugin === plugin).map((path) => (
            <label key={path} className="flex items-center gap-1.5 text-[12.5px]">
              <input type="radio" name="folder" value={path} checked={!extra && folder === path} onChange={() => onFolder(path)} />
              {named(path).name}
            </label>
          ))}
        </div>
      ))}
      {form.cut ? (
        <div className="space-y-1">
          <p className="text-[11.5px] text-muted">This change is too large to list every skill.</p>
          <label className="grid gap-1 font-mono text-[10.5px] text-faint">
            Another folder in the repository
            <input className="input text-[12px]" value={extra} onChange={(event) => onExtra(event.target.value)} />
          </label>
        </div>
      ) : null}
    </fieldset>
  );
}

/** One field of the form, drawn by its type, with its placeholder or help text. */
function FieldControl({ field, value, hideHelp = false, onValue }: {
  field: EvalField;
  value: string | number | boolean;
  hideHelp?: boolean;
  onValue: (value: string | boolean) => void;
}) {
  if (field.type === "boolean") {
    return (
      <label className="flex items-center gap-1.5 text-[12.5px]">
        <input type="checkbox" checked={value === true} onChange={(event) => onValue(event.target.checked)} />
        {field.label}
      </label>
    );
  }
  const shared = { value: String(value), "aria-label": field.label };
  let control;
  const shownHelp = hideHelp ? "" : field.help;
  if (field.type === "long_text") {
    control = (
      <textarea
        {...shared}
        placeholder={field.placeholder || undefined}
        className="input min-h-16 w-full text-[12px]"
        onChange={(event) => onValue(event.target.value)}
      />
    );
  } else if (field.type === "choice") {
    control = (
      <select {...shared} className="input w-full text-[12px]" onChange={(event) => onValue(event.target.value)}>
        {field.default === null ? <option value="">Default</option> : null}
        {field.choices?.map((choice) => (
          <option key={choice.value} value={choice.value}>{choice.label}</option>
        ))}
      </select>
    );
  } else {
    control = (
      <input
        {...shared}
        type="number"
        className="input w-full text-[12px]"
        min={field.minimum}
        max={field.maximum}
        placeholder={field.name === "max_tasks" ? "Auto" : undefined}
        onChange={(event) => onValue(event.target.value)}
      />
    );
  }
  return (
    <div className="grid content-start gap-1">
      <span className="text-[12px] text-muted">{field.label}</span>
      {control}
      {shownHelp ? <span className="text-[11px] text-faint">{shownHelp}</span> : null}
    </div>
  );
}
