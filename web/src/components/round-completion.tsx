"use client";

import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent, useMemo, useRef, useState } from "react";

import { RunNowToggle } from "@/components/campaign-board/run-now-toggle";
import { JudgeControls, useJudgeSetup } from "@/components/run-setup";
import { effortLabel } from "@/lib/effort-label";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  CAMPAIGN_LAUNCH_TASKS,
  CampaignHeldError,
  isConvertedRound,
  type ConvertedRound,
} from "@/data/campaigns-client";
import { useStartCampaign } from "@/data/campaigns-hooks";
import {
  type CompletionJudge,
  type DatasetLeaderboardContributor,
  type DatasetLeaderboardMissingTask,
  type DatasetLeaderboardProgress,
  type DatasetLeaderboardProgressConfiguration,
  type LeaderboardConfiguration,
  type RoundAgentCredential,
  type RoundCompletion,
  type RoundRegrade,
  type RoundTarget,
  fetchRoundCompletion,
  fetchRoundGap,
} from "@/data/dataset-client";
import { queryKeys, usePickerRoster } from "@/data/hooks";
import {
  customBenchmarkSource,
  datasetSource,
  submitRunGroupBody,
} from "@/data/run-groups-client";
import {
  judgeConfigurationRefusal,
  judgeSelectionEnvironment,
} from "@/data/run-setup";
import { retryTrialGrading } from "@/data/trial-stream";
import { CONVERT_OWN_ROUTE, CONVERT_SELF_HOSTED } from "@/lib/campaign-copy";
import { KIND_LABEL } from "@/lib/credential-catalog";
import { cardRowKey, listingStalledMessage } from "@/lib/harness-versions";
import { useIdentity } from "@/lib/identity";
import {
  frozenSuffix,
  judgesText,
  optionsText,
} from "@/lib/leaderboard-format";
import { configurationModelLabel, isSelfHostedAlias } from "@/lib/self-hosted";

/** A round's model identity as a panel shows it; a progress read adds its routes. */
type RoundConfiguration = LeaderboardConfiguration &
  Partial<Pick<DatasetLeaderboardProgressConfiguration, "credentialSource">>;

/** Each contributor with their task count, largest share first, as the API orders them. */
export function contributorsText(
  contributors: readonly DatasetLeaderboardContributor[],
): string {
  return (
    contributors
      .map((share) => `${share.name} · ${share.taskCount}`)
      .join(", ") || "—"
  );
}

type CompletionPlan = {
  readonly missingTaskCount: number;
  readonly requests: readonly Record<string, unknown>[];
  readonly regrades: readonly RoundRegrade[];
  readonly harnessVersions?: readonly string[];
  readonly harnessVersion?: string | null;
  readonly campaignId?: string;
  readonly configuration?: DatasetLeaderboardProgressConfiguration;
  readonly missingTasks?: readonly DatasetLeaderboardMissingTask[];
  readonly agentCredentials?: readonly RoundAgentCredential[];
};

type CompleteRoundState =
  | { readonly step: "idle" | "preparing" | "launching" }
  | {
      readonly step: "confirm";
      // Null while the round's own judge route refuses this caller (`refusal`).
      readonly plan: CompletionPlan | null;
      readonly refusal?: string;
      readonly changed?: boolean;
    }
  | {
      readonly step: "launched";
      readonly plan: CompletionPlan;
      readonly groupIds: readonly string[];
      readonly regradeFailures: readonly string[];
    }
  | {
      readonly step: "refused" | "failed";
      readonly message: string;
      readonly campaignId?: string;
    };

/** "N task(s)" for a confirm or success line. */
function taskCount(count: number): string {
  return `${count} task${count === 1 ? "" : "s"}`;
}

/** Tasks one run-group request selects; the server leaves out tasks still running. */
function requestTaskCount(request: Readonly<Record<string, unknown>>): number {
  const selection = request.selection as { task_ids?: unknown } | undefined;
  return Array.isArray(selection?.task_ids) ? selection.task_ids.length : 0;
}

/** What a completion started: re-runs plus accepted regrades, never the plan's count. */
function launchedText(plan: CompletionPlan, regradeFailures: number): string {
  const reruns = plan.requests.reduce(
    (sum, request) => sum + requestTaskCount(request),
    0,
  );
  const regrades = plan.regrades.length - regradeFailures;
  const parts = [
    reruns ? `${reruns} re-run${reruns === 1 ? "" : "s"}` : null,
    regrades ? `${regrades} regrade${regrades === 1 ? "" : "s"}` : null,
  ].filter((part) => part !== null);
  return parts.length
    ? `Launched ${parts.join(" and ")} for this round.`
    : "Nothing launched for this round.";
}

/** The plan's pre-filled cap as field text; blank means every task at once. */
function planCap(plan: CompletionPlan): string {
  const run = plan.requests[0]?.run as Record<string, unknown> | undefined;
  return typeof run?.max_concurrency === "number"
    ? String(run.max_concurrency)
    : "";
}

/** The credential the plan's agent runs on, or "" for no agent credential (the owner's keys or a self-hosted model). */
// Review finding shown invalid: the server names a credential exactly when it offers
// choices (`_agent_credential`), so "" never sits beside a select it would mislabel.
function planCredential(plan: CompletionPlan): string {
  const run = plan.requests[0]?.run as Record<string, unknown> | undefined;
  return typeof run?.credential_id === "string" ? run.credential_id : "";
}

/** Whether a plan runs a self-hosted model, which the owner's keys do not pay for. */
function planSelfHosted(plan: CompletionPlan): boolean {
  const run = plan.requests[0]?.run as
    { targets?: { provider_model_id?: string }[] } | undefined;
  return (
    run?.targets?.some((target) =>
      isSelfHostedAlias(target.provider_model_id ?? ""),
    ) ?? false
  );
}

/** Whether a plan spends the owner's keys: a gateway run naming no credential, on no self-hosted model. */
function planOnOwnerKeys(plan: CompletionPlan): boolean {
  const run = plan.requests[0]?.run as Record<string, unknown> | undefined;
  return (
    run?.gateway === "litellm" && !run.credential_id && !planSelfHosted(plan)
  );
}

/** The confirm sentence's closing: nothing for a convert or a self-hosted plan, else who pays. */
// Review finding shown invalid: flattening these ternaries, here and in convertRefusal, is the
// change asked for, so each helper has one caller, and the flag says whether it is a convert.
function payerSuffix(plan: CompletionPlan | null, converting: boolean): string {
  if (converting || (plan !== null && planSelfHosted(plan))) return ".";
  if (plan !== null && planOnOwnerKeys(plan)) return " on the owner's keys.";
  return " on your own credential.";
}

/** Why a plan cannot become a campaign, or null when it can. */
function convertRefusal(plan: CompletionPlan | null): string | null {
  if (plan === null) return null;
  if (plan.campaignId)
    return "Join that campaign instead: one round fills one campaign.";
  if (!plan.requests[0]?.run)
    return "Every missing task only needs a regrade, so complete this round instead.";
  if (planSelfHosted(plan)) return CONVERT_SELF_HOSTED;
  if (planOnOwnerKeys(plan)) return CONVERT_OWN_ROUTE;
  return null;
}

/** Field text as the number a run field takes; blank is `null`. */
function fieldNumber(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}

/** Why a typed cap cannot be a run's limit; blank means every task at once. */
function capRefusalFor(limit: number | null): string | null {
  return limit !== null && (!Number.isSafeInteger(limit) || limit < 1)
    ? "Enter a positive whole number, or leave it blank to run every task at once."
    : null;
}

/** A server-built request with the run fields the confirm changed. */
function withRunFields(
  request: Record<string, unknown>,
  changed: Record<string, number | null>,
): Record<string, unknown> {
  return {
    ...request,
    run: { ...(request.run as Record<string, unknown>), ...changed },
  };
}

/** Holds a launch while the plan's credential has no model list at the plan's CLI release:
 *  reading the card row asks the main VM for the list and re-reads when it is stored. */
function CredentialListingHold({
  id,
  devUserId,
  harness,
  harnessVersion,
  credentialId,
  onCleared,
}: {
  /** This confirm's harness, release and credential, as the parent names them. */
  id: string;
  devUserId: string;
  harness: string;
  harnessVersion: string;
  credentialId: string;
  /** Told `id` once the launch need not wait, and null while it must or once this closes. */
  onCleared: (id: string | null) => void;
}) {
  const picks = useMemo(
    () => [{ harness, harnessVersion, credentialId }],
    [harness, harnessVersion, credentialId],
  );
  const { rows, rowErrors } = usePickerRoster(devUserId, picks);
  const queryClient = useQueryClient();
  // A row cached before this confirm opened may predate the credential or its listing,
  // and the roster hook does not re-read a cached row, so each confirm reads it once.
  const [fresh, setFresh] = useState(false);
  useEffect(() => {
    let open = true;
    const queryKey = queryKeys.agentModels(
      devUserId,
      harness,
      harnessVersion,
      false,
      credentialId,
    );
    void queryClient
      .refetchQueries({ queryKey, exact: true }, { cancelRefetch: false })
      .finally(() => {
        if (open) setFresh(true);
      });
    return () => {
      open = false;
    };
  }, [queryClient, devUserId, harness, harnessVersion, credentialId]);
  const key = cardRowKey({ harness, harnessVersion });
  const row = rows.get(key);
  const choices = row?.credentialChoices ?? [];
  // A row offering one credential carries its list on the row; one offering several
  // carries each on its choice and says nothing about a credential it does not offer.
  const catalog =
    choices.length > 0
      ? choices.find((choice) => choice.credentialId === credentialId)
          ?.modelCatalog
      : row?.modelCatalog;
  const listing = Boolean(catalog?.userListed) && catalog?.reason === "listing";
  const stalled = listing && Boolean(row?.listingWait?.stalled);
  // The first read is what asks for the list, so the launch waits for it; a failed
  // read or a stalled wait holds nothing, since the launch's own check still answers.
  // Review 1780: no deadline bounds this read; a request settles or the browser ends
  // it, and either way the hold lifts (the failed-read test), so no timer is added.
  const reading = !fresh || (row === undefined && !rowErrors.has(key));
  const held = (listing && !stalled) || reading;
  useEffect(() => {
    onCleared(held ? null : id);
    return () => onCleared(null);
  }, [held, id, onCleared]);
  if (reading)
    return (
      <p
        role="status"
        className="text-faint"
      >{`Checking this credential's ${harness} models…`}</p>
    );
  if (!listing) return null;
  return (
    <p role="status" className="text-warn">
      {stalled
        ? listingStalledMessage(harness)
        : `${harness} ${harnessVersion} models for this credential are being listed; the launch unlocks when the list arrives.`}
    </p>
  );
}

/** Complete a round's missing tasks with its model locked; the judge may change (it is
 *  not part of the round's identity), and a pooled round offers its group's CLI versions. */
function CompleteRoundAction({
  target,
  configuration,
  missingTaskTotal,
  missingTasks,
  runsHref,
  convertible = false,
  onBusyChange,
}: {
  target: RoundTarget;
  configuration: RoundConfiguration;
  missingTaskTotal: number;
  /** The tasks the confirm lists; a plan's own list is used when left out. */
  missingTasks?: readonly DatasetLeaderboardMissingTask[];
  runsHref: (groupId: string) => string;
  /** A Library round, or a published benchmark's Standard row or model group, which may
   *  become a campaign. */
  convertible?: boolean;
  /** Told when the action starts or stops holding its round (`useHeldRound`). */
  onBusyChange?: (busy: boolean) => void;
}) {
  const [state, setState] = useState<CompleteRoundState>({ step: "idle" });
  // Held from opening the confirm until Cancel or Done, whatever the launch's outcome.
  const holding = state.step !== "idle";
  const reportHolding = useEffectEvent((busy: boolean) => onBusyChange?.(busy));
  useEffect(() => {
    reportHolding(holding);
    return () => reportHolding(false);
  }, [holding]);
  // Which action opened the confirm: its plan, judge and version are the same for both.
  const [mode, setMode] = useState<"complete" | "convert">("complete");
  const converting =
    convertible && mode === "convert" && isConvertedRound(target)
      ? target
      : null;
  const [cap, setCap] = useState("");
  const [choosingJudge, setChoosingJudge] = useState(false);
  const [judge, setJudge] = useState<CompletionJudge | null>(null);
  const [judgeRefusal, setJudgeRefusal] = useState<string | null>(null);
  const [harnessVersion, setHarnessVersion] = useState<string | null>(null);
  // The agent's picked credential; null takes the one the server picks.
  const [agentCredential, setAgentCredential] = useState<string | null>(null);
  // Which fields the caller typed in; an untouched one shows each plan's default.
  const edited = useRef({ cap: false });
  const [replanning, setReplanning] = useState(false);
  // The confirm whose planned credential's list is stored (`CredentialListingHold`);
  // any other confirm holds its launch, from its first render.
  const [cleared, setCleared] = useState<string | null>(null);
  // Counts plan reads; only the newest re-plan may write, and a launch or Cancel drops it.
  const planRead = useRef(0);
  const { identity } = useIdentity();
  /** The plan under `chosen`, `version` and `credential`, the current picks unless given. */
  const fetchPlan = (
    chosen: CompletionJudge | null,
    version: string | null = harnessVersion,
    credential: string | null = agentCredential,
  ) => fetchRoundCompletion(target, chosen, version, credential);
  /** The step a plan opens; a refusal only the round's judge route causes keeps the
   * confirm open, so the caller can pick a judge they can run. */
  const planned = (completion: RoundCompletion): CompleteRoundState => {
    if (completion.kind === "ready")
      return { step: "confirm", plan: completion };
    if (completion.judgeReplaceable)
      return { step: "confirm", plan: null, refusal: completion.reason };
    return {
      step: "refused",
      message: completion.reason,
      campaignId: completion.campaignId,
    };
  };
  /** Pre-set the cap from a ready plan when untouched, or always with `all`. */
  const prefill = (completion: RoundCompletion, all = false) => {
    if (completion.kind !== "ready") return;
    if (all || !edited.current.cap) setCap(planCap(completion));
  };
  /** Drop the judge, version and credential picks after a refusal another judge cannot
   * fix: they would refuse every later plan, so the next asks anew. */
  const dropPicks = (completion: RoundCompletion) => {
    if (completion.kind !== "refused" || completion.judgeReplaceable) return;
    setHarnessVersion(null);
    setAgentCredential(null);
    setJudge(null);
    setChoosingJudge(false);
  };
  /** Read the plan on the picks the panel holds, and open the confirm or say why it
   * cannot open; `open` clears a pick a refused launch left behind before this runs. */
  const prepare = async (chosen: CompletionJudge | null) => {
    planRead.current += 1;
    setState({ step: "preparing" });
    edited.current = { cap: false };
    try {
      const completion = await fetchPlan(
        chosen,
        harnessVersion,
        agentCredential,
      );
      prefill(completion);
      dropPicks(completion);
      if (completion.kind === "refused" && completion.judgeReplaceable)
        setChoosingJudge(true);
      setState(planned(completion));
    } catch (error) {
      setState({ step: "failed", message: errorMessage(error) });
    }
  };
  /** Re-plan inside the open confirm on a judge, version or credential change; leaving
   * the confirm would unmount the picker and drop the pick. */
  const replan = async (
    chosen: CompletionJudge | null,
    version: string | null = harnessVersion,
    credential: string | null = agentCredential,
  ) => {
    const read = (planRead.current += 1);
    setReplanning(true);
    try {
      const completion = await fetchPlan(chosen, version, credential);
      if (read !== planRead.current) return;
      prefill(completion, state.step === "confirm" && state.plan === null);
      // A refusal that only asks for another judge keeps the pick.
      dropPicks(completion);
      setState(planned(completion));
    } catch (error) {
      if (read !== planRead.current) return;
      // The picks stay for the retry the failed step's own button makes; leaving the
      // step drops them (`cancel`), so a pick that throws cannot trap the next plan.
      setState({ step: "failed", message: errorMessage(error) });
    } finally {
      if (read === planRead.current) setReplanning(false);
    }
  };
  /** Re-plan, since a contributor may have filled tasks, then launch what the confirm showed.
   * Review 1444: it re-plans on the shown version, as only the select sets
   * `harnessVersion` and a reset closes the confirm or empties its plan; any other change
   * reopens the confirm as "The round changed" and launches nothing. */
  const launch = async (confirmed: CompletionPlan, limit: number | null) => {
    planRead.current += 1;
    setReplanning(false);
    setState({ step: "launching" });
    const groupIds: string[] = [];
    try {
      const plan = await fetchPlan(judge);
      if (plan.kind !== "ready") {
        dropPicks(plan);
        setState(planned(plan));
        return;
      }
      if (
        JSON.stringify(plan.requests) !== JSON.stringify(confirmed.requests) ||
        JSON.stringify(plan.regrades) !== JSON.stringify(confirmed.regrades)
      ) {
        // Untouched fields take the new plan's defaults, or a stale one would post as an override.
        prefill(plan);
        setState({ step: "confirm", plan, changed: true });
        return;
      }
      // Unchanged fields post the server's body byte for byte.
      const changed: Record<string, number | null> = {};
      if (limit !== fieldNumber(planCap(plan))) changed.max_concurrency = limit;
      for (const request of plan.requests) {
        const body = Object.keys(changed).length
          ? withRunFields(request, changed)
          : request;
        groupIds.push((await submitRunGroupBody(body)).groupId);
      }
      // A regrade the server refuses (no retained evidence) is named, not hidden.
      const regradeFailures: string[] = [];
      const named = missingTasks ?? plan.missingTasks ?? [];
      for (const regrade of plan.regrades) {
        try {
          // The plan regrades only a task whose round is on its latest version.
          await retryTrialGrading(regrade.trialId, {
            ...(judge
              ? {
                  env: { ...judge.env },
                  judgeCredentialId: judge.credentialId ?? undefined,
                }
              : {}),
          });
        } catch (error) {
          regradeFailures.push(
            `${taskName(named, regrade.taskId)}: ${errorMessage(error)}`,
          );
        }
      }
      setState({ step: "launched", plan, groupIds, regradeFailures });
    } catch (error) {
      const launched = groupIds.length
        ? ` (${groupIds.length} of ${confirmed.requests.length} groups launched)`
        : "";
      setState({
        step: "failed",
        message: `${errorMessage(error)}${launched}`,
      });
    }
  };
  /** Close the confirm, a launch's status or a failed plan, dropping any re-plan still
   * answering and every pick, as a fresh open would. */
  const cancel = () => {
    planRead.current += 1;
    setReplanning(false);
    setJudge(null);
    setChoosingJudge(false);
    setHarnessVersion(null);
    setAgentCredential(null);
    setState({ step: "idle" });
  };
  if (state.step === "confirm") {
    const plan = state.plan;
    const shown = plan?.configuration ?? configuration;
    const tasks = taskCount(plan?.missingTaskCount ?? missingTaskTotal);
    const listed = missingTasks ?? plan?.missingTasks ?? [];
    const versions = plan?.harnessVersions ?? [];
    const agentChoices = plan?.agentCredentials ?? [];
    const limit = fieldNumber(cap);
    const capRefusal = capRefusalFor(limit);
    const regraded = new Set(plan?.regrades.map((regrade) => regrade.taskId));
    const credentialId = plan ? planCredential(plan) : "";
    const release = plan?.harnessVersion ?? shown.harnessVersion;
    const holdId =
      credentialId && release
        ? `${shown.harness}@${release}:${credentialId}`
        : null;
    const listing = holdId !== null && cleared !== holdId;
    return (
      <section
        role="group"
        aria-label={
          converting ? "Convert round to campaign" : "Confirm round completion"
        }
        className="mt-2 grid gap-3 rounded-[var(--radius)] border border-border p-3"
      >
        <p>
          {state.changed ? "The round changed since you opened this. " : ""}
          {converting
            ? "The campaign locks the round's model"
            : `Launches the ${tasks} this round is missing with its model locked`}
          {` (${shown.harness} ${shown.harnessVersion}, ${effortLabel(shown)})`}
          {payerSuffix(plan, converting !== null)}
        </p>
        <dl aria-label="Round model (locked)" className="grid gap-1 text-faint">
          <dt className="font-mono text-[10.5px]">model · locked</dt>
          <dd>
            {configurationModelLabel(shown.modelProvider, shown.modelName)}
            {shown.modelQuantization ? ` · ${shown.modelQuantization}` : ""}
            {frozenSuffix(shown)}
            {` · ${shown.harness} ${shown.harnessVersion} · ${effortLabel(shown)}`}
            {shown.credentialSource ? ` · ${shown.credentialSource}` : ""}
          </dd>
        </dl>
        {versions.length > 1 && plan ? (
          <label className="flex flex-wrap items-center gap-2">
            {`${shown.harness} version`}
            <select
              aria-label="CLI version"
              className="input"
              value={plan.harnessVersion ?? ""}
              disabled={replanning}
              onChange={(event) => {
                setHarnessVersion(event.target.value);
                void replan(judge, event.target.value);
              }}
            >
              {versions.map((version) => (
                <option key={version} value={version}>
                  {version}
                </option>
              ))}
            </select>
            <span className="text-faint">
              Any version this group admits fills the round.
            </span>
          </label>
        ) : null}
        {agentChoices.length > 1 && plan ? (
          <label className="flex flex-wrap items-center gap-2">
            agent credential
            <select
              aria-label="Agent credential"
              className="input"
              value={planCredential(plan)}
              disabled={replanning}
              onChange={
                /** Re-plan the round's work on this key or sign-in. */ (
                  event,
                ) => {
                  setAgentCredential(event.target.value);
                  void replan(judge, harnessVersion, event.target.value);
                }
              }
            >
              {agentChoices.map((choice) => (
                <option key={choice.id} value={choice.id}>
                  {`${choice.label} (${choice.provider} · ${KIND_LABEL[choice.kind]})`}
                </option>
              ))}
            </select>
            <span className="text-faint">
              The agent runs on this key or sign-in; any of them fills the
              round.
            </span>
          </label>
        ) : null}
        {holdId !== null && release ? (
          <CredentialListingHold
            key={holdId}
            id={holdId}
            devUserId={identity.userId}
            harness={shown.harness}
            harnessVersion={release}
            credentialId={credentialId}
            onCleared={setCleared}
          />
        ) : null}
        {plan?.campaignId ? (
          <p>
            {converting
              ? "A campaign already holds some of this round's tasks."
              : "A campaign is running some of this round's tasks, so they are left out."}{" "}
            <Link className="underline" href={`/campaigns/${plan.campaignId}`}>
              Open campaign
            </Link>
          </p>
        ) : null}
        <ul aria-label="Tasks to complete" className="grid gap-1">
          {listed.map((task) => (
            <li key={task.taskId} className="flex items-center gap-2">
              {plan && !converting ? (
                <Chip tone={regraded.has(task.taskId) ? "accent" : "neutral"}>
                  {regraded.has(task.taskId) ? "regrade" : "re-run"}
                </Chip>
              ) : null}
              <Link className="underline" href={`/tasks/${task.taskId}`}>
                {task.name}
              </Link>
            </li>
          ))}
        </ul>
        <fieldset className="grid gap-2" aria-label="Completion judge">
          <label className="flex items-center gap-2">
            <input
              type="radio"
              name="completion-judge"
              checked={!choosingJudge}
              onChange={() => {
                setChoosingJudge(false);
                setJudge(null);
                setJudgeRefusal(null);
                void replan(null);
              }}
            />
            {`Keep the round's judge (${judgesText(configuration.judges)})`}
          </label>
          {state.refusal ? (
            <p
              role="alert"
              className="text-err"
            >{`${state.refusal}, or choose another judge.`}</p>
          ) : null}
          <label className="flex items-center gap-2">
            <input
              type="radio"
              name="completion-judge"
              checked={choosingJudge}
              onChange={() => setChoosingJudge(true)}
            />
            Choose another judge
          </label>
          {choosingJudge ? (
            <CompletionJudgePicker
              devUserId={identity.userId}
              onChange={
                /** Show the picker's refusal, and re-plan on a new usable judge. */ (
                  chosen,
                  refusal,
                ) => {
                  setJudgeRefusal(refusal);
                  if (
                    refusal === null &&
                    chosen &&
                    JSON.stringify(chosen) !== JSON.stringify(judge)
                  ) {
                    setJudge(chosen);
                    void replan(chosen);
                  }
                }
              }
            />
          ) : null}
        </fieldset>
        {converting ? (
          <ConvertRound
            target={converting}
            plan={plan}
            blocked={
              replanning ||
              listing ||
              (choosingJudge && (judge === null || judgeRefusal !== null))
            }
            onCancel={cancel}
          />
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            {plan?.requests.length ? (
              <label className="flex items-center gap-1">
                At most
                <input
                  type="number"
                  min={1}
                  step={1}
                  value={cap}
                  placeholder="all"
                  aria-label="Tasks at a time"
                  className="input w-16"
                  onChange={(event) => {
                    edited.current.cap = true;
                    setCap(event.target.value);
                  }}
                />
                at a time
              </label>
            ) : null}
            <Button
              variant="primary"
              size="sm"
              disabled={
                plan === null ||
                replanning ||
                listing ||
                capRefusal !== null ||
                (choosingJudge && (judge === null || judgeRefusal !== null))
              }
              onClick={() => plan && void launch(plan, limit)}
            >
              {`Launch ${tasks}`}
            </Button>
            <Button size="sm" onClick={cancel}>
              Cancel
            </Button>
          </div>
        )}
        {choosingJudge && judgeRefusal ? (
          <p role="alert" className="text-err">
            {judgeRefusal}
          </p>
        ) : null}
        {capRefusal && !converting ? (
          <p role="alert" className="text-err">
            {capRefusal}
          </p>
        ) : null}
      </section>
    );
  }
  if (state.step === "launched") {
    return (
      <div role="status" className="mt-2 grid gap-1">
        <div className="flex flex-wrap items-center gap-3 text-ok">
          <span>{launchedText(state.plan, state.regradeFailures.length)}</span>
          {state.groupIds.map((groupId) => (
            <Link key={groupId} className="underline" href={runsHref(groupId)}>
              Open run group
            </Link>
          ))}
          <Button size="sm" onClick={cancel}>
            Done
          </Button>
        </div>
        {state.regradeFailures.map((failure) => (
          <p
            key={failure}
            role="alert"
            className="text-err"
          >{`Regrade refused for ${failure}`}</p>
        ))}
      </div>
    );
  }
  const busy = state.step === "preparing" || state.step === "launching";
  /** Open the confirm for `next`: both actions read the same plan. */
  const open = (next: "complete" | "convert") => {
    setMode(next);
    if (state.step !== "failed") {
      // Each new plan starts from the round's defaults, so a stale or refused pick
      // cannot stick; only the retry of a failed plan keeps what that plan was sent with.
      setJudge(null);
      setChoosingJudge(false);
      setHarnessVersion(null);
      setAgentCredential(null);
    }
    void prepare(judge);
  };
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <Button
        variant="primary"
        disabled={busy}
        onClick={() => open("complete")}
      >
        {state.step === "preparing" && mode === "complete"
          ? "Preparing…"
          : state.step === "launching"
            ? "Launching…"
            : `Complete this round (${taskCount(missingTaskTotal)})`}
      </Button>
      {convertible && isConvertedRound(target) ? (
        <Button disabled={busy} onClick={() => open("convert")}>
          {state.step === "preparing" && mode === "convert"
            ? "Preparing…"
            : "Convert to Campaign"}
        </Button>
      ) : null}
      {state.step === "refused" || state.step === "failed" ? (
        <p role="alert" className="text-err">
          {state.message}
          {state.step === "refused" && state.campaignId ? (
            <>
              {" "}
              <Link
                className="underline"
                href={`/campaigns/${state.campaignId}`}
              >
                Open campaign
              </Link>
            </>
          ) : null}
        </p>
      ) : null}
      {state.step === "refused" || state.step === "failed" ? (
        <Button size="sm" onClick={cancel}>
          Done
        </Button>
      ) : null}
    </div>
  );
}

/** The bottom of a confirm opened to convert: how many missing tasks to pledge, Run
 *  immediately, and the start, which posts the plan's own run with the round named. */
function ConvertRound({
  target,
  plan,
  blocked,
  onCancel,
}: {
  target: ConvertedRound;
  /** Null while the round's judge route refuses the caller and no judge is picked. */
  plan: CompletionPlan | null;
  /** A re-plan is answering, or a judge is still being picked. */
  blocked: boolean;
  onCancel: () => void;
}) {
  const { identity } = useIdentity();
  const startCampaign = useStartCampaign(identity.userId);
  const missing = plan?.missingTaskCount ?? 0;
  // One start is one launch; the round's further tasks are joined from the campaign.
  const most = Math.min(missing, CAMPAIGN_LAUNCH_TASKS);
  const [count, setCount] = useState<string | null>(null);
  const [runNow, setRunNow] = useState(false);
  // Untouched, the field follows the plan's cap, so a re-plan's new default shows.
  const [cap, setCap] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [stopped, setStopped] = useState<{
    readonly message: string;
    readonly campaignId?: string;
  } | null>(null);
  // One key per open confirm, so a second click replays the first start.
  const key = useRef(`convert:${crypto.randomUUID()}`);
  const run = plan?.requests[0]?.run as Record<string, unknown> | undefined;
  const pledged = fieldNumber(count ?? String(most));
  const plannedCap = plan ? planCap(plan) : "";
  const limit = fieldNumber(cap ?? plannedCap);
  const capChanged = limit !== fieldNumber(plannedCap);
  const capRefusal = capRefusalFor(limit);
  const refusal = convertRefusal(plan);
  const countRefusal =
    pledged === null ||
    !Number.isSafeInteger(pledged) ||
    pledged < 1 ||
    pledged > most
      ? `Enter a whole number from 1 to ${most}.`
      : null;
  /** Start the campaign as one launch; the server claims `pledged` of the round's missing
   *  tasks by id, since a saved comparison's tasks are not the benchmark's ordinals. */
  const start = async () => {
    if (!plan || !run || pledged === null) return;
    setStarting(true);
    setStopped(null);
    try {
      const stop = await startCampaign({
        target: {
          source:
            target.kind === "dataset"
              ? datasetSource(target.datasetId)
              : customBenchmarkSource(
                  target.kind === "standard"
                    ? target.benchmarkId
                    : target.ownerId,
                ),
        },
        fromOrdinal: 0,
        toOrdinal: most - 1,
        maxTasks: pledged,
        round: target,
        idempotencyKey: key.current,
        // An unchanged cap posts the plan's run byte for byte; blank posts null, which
        // `RunGroupLaunchRequest` reads as no cap, as Complete this round sends it.
        run: {
          wire: capChanged
            ? (withRunFields(plan.requests[0]!, { max_concurrency: limit })
                .run as Record<string, unknown>)
            : run,
        },
        ...(runNow ? { runImmediately: true } : {}),
      });
      if (stop)
        setStopped({ message: stop.message, campaignId: stop.campaignId });
    } catch (cause) {
      setStopped({
        message: errorMessage(cause),
        ...(cause instanceof CampaignHeldError && cause.campaignId
          ? { campaignId: cause.campaignId }
          : {}),
      });
    } finally {
      setStarting(false);
    }
  };
  return (
    <div className="grid gap-2">
      {refusal ? (
        <p role="alert" className="text-err">
          {refusal}
        </p>
      ) : null}
      {plan && !refusal ? (
        <>
          <label className="flex flex-wrap items-center gap-1">
            Pledge
            <input
              type="number"
              min={1}
              max={most}
              step={1}
              value={count ?? String(most)}
              aria-label="Tasks to pledge"
              className="input w-20"
              onChange={
                /** Keep the typed count; `countRefusal` judges it. */ (
                  event,
                ) => setCount(event.target.value)
              }
            />
            {`of the ${taskCount(missing)} this round is missing`}
          </label>
          {/* Review finding shown invalid: a typed cap outlives a re-plan here as it does on
              Complete this round (`edited.current.cap`), since it is the user's own choice;
              both forms word and name the field the same ("At most … at a time"). */}
          <label className="flex items-center gap-1">
            At most
            <input
              type="number"
              min={1}
              step={1}
              value={cap ?? plannedCap}
              placeholder="all"
              aria-label="Tasks at a time"
              className="input w-16"
              onChange={
                /** Keep the typed cap; `capRefusal` judges it. */ (event) =>
                  setCap(event.target.value)
              }
            />
            at a time
          </label>
        </>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          variant="primary"
          size="sm"
          disabled={
            plan === null ||
            refusal !== null ||
            countRefusal !== null ||
            capRefusal !== null ||
            blocked ||
            starting
          }
          onClick={
            /** Start the converted campaign with this pledge. */ () =>
              void start()
          }
        >
          {starting ? "Starting…" : "Start campaign"}
        </Button>
        {/* Review finding shown invalid: a hidden toggle keeps its press, as the old checkbox in
            the same condition did, and Start campaign is disabled whenever it is hidden. */}
        {plan && !refusal ? (
          <RunNowToggle
            size="sm"
            pressed={runNow}
            disabled={starting}
            onChange={setRunNow}
          />
        ) : null}
        <Button size="sm" disabled={starting} onClick={onCancel}>
          Cancel
        </Button>
      </div>
      {plan && !refusal && countRefusal ? (
        <p role="alert" className="text-err">
          {countRefusal}
        </p>
      ) : null}
      {plan && !refusal && capRefusal ? (
        <p role="alert" className="text-err">
          {capRefusal}
        </p>
      ) : null}
      {stopped ? (
        <p role="alert" className="text-err">
          {stopped.message}
          {stopped.campaignId ? (
            <>
              {" "}
              <Link
                className="underline"
                href={`/campaigns/${stopped.campaignId}`}
              >
                Open campaign
              </Link>
            </>
          ) : null}
        </p>
      ) : null}
    </div>
  );
}

/** A missing task's name from the listed tasks, or its id when off the list. */
function taskName(
  tasks: readonly DatasetLeaderboardMissingTask[],
  taskId: string,
): string {
  return tasks.find((task) => task.taskId === taskId)?.name ?? taskId;
}

/** The launcher's judge picker; mounted only while choosing, so the panel does
 *  not fetch the vault and judge catalog by default. */
function CompletionJudgePicker({
  devUserId,
  onChange,
}: {
  devUserId: string;
  onChange: (judge: CompletionJudge | null, refusal: string | null) => void;
}) {
  const judge = useJudgeSetup(devUserId);
  const env = judgeSelectionEnvironment(
    judge.judgeSources,
    judge.judgeBackend,
    judge.judgeModel,
    judge.judgeEffort,
    judge.judgeCredentialId,
  );
  const refusal =
    judge.judgeCatalogRefusal ??
    (judge.judgeBackend
      ? judgeConfigurationRefusal(
          judge.judgeSources,
          judge.judgeBackend,
          judge.judgeModel,
          judge.judgeEffort,
          judge.judgeCredentialId,
        )
      : "Pick a judge.");
  const chosen = env
    ? { env, credentialId: judge.judgeCredentialId || null }
    : null;
  const chosenKey = JSON.stringify(chosen);
  useEffect(() => {
    onChange(chosen, refusal);
    // The pick is reported by value; `onChange` is a fresh closure every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chosenKey, refusal]);
  return (
    <div className="grid gap-2 sm:grid-cols-2">
      <JudgeControls
        judgeCredentialId={judge.judgeCredentialId}
        onPickJudgeCredential={judge.setJudgeCredentialId}
        judgeBackend={judge.judgeBackend}
        onPickJudgeBackend={judge.pickJudgeBackend}
        judgeModel={judge.judgeModel}
        onPickJudgeModel={judge.pickJudgeModel}
        judgeEffort={judge.judgeEffort}
        onPickJudgeEffort={judge.setJudgeEffort}
        judgeChoices={judge.judgeChoices}
        judgeSources={judge.judgeSources}
        judgeCatalogLoading={judge.judgeCatalogLoading}
        judgeCatalogError={judge.judgeCatalogError}
        onRetryJudgeCatalog={() => void judge.retryJudgeCatalog()}
        judgeCredentialsLoading={judge.judgeCredentialsLoading}
        judgeCredentialsError={judge.judgeCredentialsError}
        onRetryJudgeCredentials={() => void judge.retryJudgeCredentials()}
      />
    </div>
  );
}

/** A thrown value's message, for an inline alert. */
function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** The round's credential routes; the agent's only when every trial used the same one. */
function routesText(
  configuration: DatasetLeaderboardProgress["configuration"],
): string {
  const judge = configuration.judges[0];
  const provider = judge?.credentialProvider
    ? ` (${judge.credentialProvider})`
    : "";
  return [
    configuration.credentialSource
      ? `Credential route: ${configuration.credentialSource}`
      : "",
    judge?.credentialSource
      ? `Judge route: ${judge.credentialSource}${provider}`
      : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

/** The round's model, harness, reasoning and number on one line. */
function setupLine(
  configuration: RoundConfiguration,
  roundNumber: number,
): string {
  return (
    `${configurationModelLabel(configuration.modelProvider, configuration.modelName)}` +
    (configuration.modelQuantization
      ? ` · ${configuration.modelQuantization}`
      : "") +
    frozenSuffix(configuration) +
    ` · ${configuration.harness} ${configuration.harnessVersion}` +
    ` · ${effortLabel(configuration)} · round #${roundNumber}`
  );
}

/** One page of missing tasks with its pager. */
function MissingTaskList({
  tasks,
  total,
  offset,
  limit,
  onOffsetChange,
}: {
  tasks: readonly DatasetLeaderboardMissingTask[];
  total: number;
  offset: number;
  limit: number;
  onOffsetChange: (offset: number) => void;
}) {
  const shown = tasks.length;
  const first = shown === 0 ? 0 : offset + 1;
  const last = offset + shown;
  return (
    <>
      <ul className="mt-2 space-y-1 pl-4">
        {tasks.map((task) => (
          <li key={task.taskId}>
            <Link className="underline" href={`/tasks/${task.taskId}`}>
              {task.name}
            </Link>
            {` v${task.taskVersion}`}
          </li>
        ))}
      </ul>
      <nav
        aria-label="Missing task pages"
        className="mt-3 flex items-center gap-2 text-faint"
      >
        <span>
          {shown === 0
            ? `0 of ${total} missing tasks`
            : `${first}–${last} of ${total} missing tasks`}
        </span>
        <Button
          size="sm"
          disabled={offset === 0}
          onClick={() => onOffsetChange(Math.max(0, offset - limit))}
        >
          Previous missing tasks
        </Button>
        <Button
          size="sm"
          disabled={shown === 0 || last >= total}
          onClick={() => onOffsetChange(offset + limit)}
        >
          Next missing tasks
        </Button>
      </nav>
    </>
  );
}

/** Previous and next between a view's incomplete rounds. */
function RoundPager({
  offset,
  total,
  onOffsetChange,
  heldGone = false,
}: {
  offset: number;
  total: number;
  onOffsetChange: (offset: number) => void;
  heldGone?: boolean;
}) {
  const prevOffset = heldGone
    ? Math.min(offset - 1, Math.max(0, total - 1))
    : Math.max(0, offset - 1);
  const nextDisabled = heldGone ? offset >= total : offset + 1 >= total;
  const nextOffset = heldGone ? offset : offset + 1;
  const shownOffset = total > 0 ? Math.min(offset, total - 1) : 0;
  return (
    <nav
      aria-label="Incomplete round pages"
      className="mt-3 flex items-center justify-end gap-2 text-faint"
    >
      <span>
        {total === 0
          ? "0 incomplete rounds"
          : `${shownOffset + 1} of ${total} incomplete rounds`}
      </span>
      <Button
        size="sm"
        disabled={offset === 0 || total === 0}
        onClick={() => onOffsetChange(prevOffset)}
      >
        Previous incomplete round
      </Button>
      <Button
        size="sm"
        disabled={nextDisabled}
        onClick={() => onOffsetChange(nextOffset)}
      >
        Next incomplete round
      </Button>
    </nav>
  );
}

/** The round a panel shows while its Complete-round action holds `held` (`onBusyChange`):
 *  the live copy when a re-read still lists that round, else the copy held at opening. */
export function heldRound<Round>(
  rounds: readonly Round[],
  held: Round | null,
  identity: (round: Round) => string,
) {
  if (held === null) return null;
  const heldKey = identity(held);
  const index = rounds.findIndex((round) => identity(round) === heldKey);
  return { round: rounds[index] ?? held, index };
}

/** `heldRound` over this panel's own hold, preserving its last live index while held. */
function useHeldRound<Round>(
  rounds: readonly Round[],
  identity: (round: Round) => string,
) {
  const [held, setHeld] = useState<{ round: Round; index: number } | null>(
    null,
  );
  const matched =
    held === null ? null : heldRound(rounds, held.round, identity);
  if (
    held !== null &&
    matched !== null &&
    matched.index >= 0 &&
    matched.index !== held.index
  ) {
    setHeld({ round: matched.round, index: matched.index });
  }
  const resolved =
    matched === null || held === null
      ? null
      : {
          ...matched,
          vacated: matched.index >= 0 ? matched.index : held.index,
        };
  return {
    held: resolved,
    /** Hold a round and its current list index, or release. */
    hold: (round: Round | null, index = 0) =>
      setHeld(round === null ? null : { round, index }),
  };
}

/** Keys the action by a Library round's identity: the action stays mounted when its round moves
 *  and remounts for another round; a round sent with no key is told apart by its position. */
export function progressActionKey(
  progress: DatasetLeaderboardProgress,
  offset: number,
): string {
  return JSON.stringify([
    progress.configuration.digest,
    progress.roundKey ?? offset,
  ]);
}

/** One public incomplete round: its setup, routes, missing tasks and the action to finish it. */
export function IncompleteRoundProgress({
  datasetId,
  progress,
  incompleteRoundTotal,
  incompleteRoundOffset,
  onIncompleteOffsetChange,
  onMissingOffsetChange,
  onBusyChange,
  heldGone = false,
}: {
  datasetId: string;
  progress: DatasetLeaderboardProgress;
  incompleteRoundTotal: number;
  incompleteRoundOffset: number;
  onIncompleteOffsetChange: (offset: number) => void;
  onMissingOffsetChange: (offset: number) => void;
  /** Told when the round's action starts or stops holding it (`useHeldRound`). */
  onBusyChange?: (busy: boolean) => void;
  /** True when live updates completed or dropped the held round from the server list. */
  heldGone?: boolean;
}) {
  const missingCount = progress.missingTaskTotal;
  const configuration = progress.configuration;
  const routes = routesText(configuration);
  return (
    <section aria-label="Incomplete benchmark round">
      <h3 className="mb-2 text-faint">
        {incompleteRoundOffset === 0
          ? "Closest incomplete round"
          : "Incomplete round"}
      </h3>
      <p>
        {progress.coveredTaskCount}/{progress.taskCount} tasks complete ·{" "}
        {missingCount} remaining
        {progress.olderVersionTaskCount > 0
          ? ` · ${progress.olderVersionTaskCount} counted from an older task version`
          : ""}
      </p>
      {progress.scoreSoFar != null ? (
        <p className="mt-1 text-muted">
          Mean so far {progress.scoreSoFar.toFixed(4)}
        </p>
      ) : null}
      <CompleteRoundAction
        key={progressActionKey(progress, incompleteRoundOffset)}
        onBusyChange={onBusyChange}
        target={{
          kind: "dataset",
          datasetId,
          configDigest: configuration.digest,
          incompleteOffset: incompleteRoundOffset,
          ...(progress.roundKey ? { roundKey: progress.roundKey } : {}),
        }}
        configuration={configuration}
        missingTaskTotal={progress.missingTaskTotal}
        missingTasks={progress.missingTasks}
        runsHref={(groupId) =>
          `/benchmarks/${datasetId}?view=runs&group=${groupId}`
        }
        convertible
      />
      <p className="mt-1 text-faint">{`Contributors: ${contributorsText(progress.contributors)}`}</p>
      <p className="mt-1 text-faint">
        {setupLine(configuration, progress.roundNumber)}
      </p>
      {routes ? <p className="mt-1 text-faint">{routes}</p> : null}
      <p className="mt-1 text-faint">
        {`Judge: ${judgesText(configuration.judges)} · Options: ${optionsText(configuration.agentOptions)}`}
      </p>
      <details className="mt-2" open={missingCount <= 10}>
        <summary className="cursor-pointer text-accent">
          {missingCount} missing task{missingCount === 1 ? "" : "s"}
        </summary>
        <MissingTaskList
          tasks={progress.missingTasks}
          total={missingCount}
          offset={progress.missingTaskOffset}
          limit={progress.missingTaskLimit}
          onOffsetChange={onMissingOffsetChange}
        />
      </details>
      <RoundPager
        offset={incompleteRoundOffset}
        total={incompleteRoundTotal}
        heldGone={heldGone}
        onOffsetChange={onIncompleteOffsetChange}
      />
    </section>
  );
}

/** The fields of a leaderboard row an incomplete round is read from. */
export interface RoundRow {
  readonly configuration: LeaderboardConfiguration;
  readonly completed_rounds: number;
  readonly covered_tasks: number;
  readonly next_round_covered_tasks: number;
  readonly next_round_score?: number | null;
  readonly task_count: number;
  readonly mean_score: number | null;
  readonly evidence: readonly {
    readonly round_number: number;
    readonly score: number;
  }[];
}

/** One row's partly covered next round, and the completion target that fills it. */
export interface RowRound {
  readonly key: string;
  readonly target: Exclude<RoundTarget, { kind: "dataset" }>;
  /** A model group's name; a Standard row has none. */
  readonly label: string | null;
  readonly configuration: LeaderboardConfiguration;
  readonly roundNumber: number;
  readonly coveredTaskCount: number;
  readonly taskCount: number;
  readonly scoreSoFar: number | null;
}

/** Each row's next round while some but not all tasks cover it, most covered first;
 *  `targetFor` names the completion that fills it. */
export function incompleteRowRounds<Row extends RoundRow>(
  rows: readonly Row[],
  targetFor: (row: Row, roundNumber: number) => RowRound["target"],
  labelFor: (row: Row) => string | null = () => null,
): RowRound[] {
  return rows
    .flatMap((row) => {
      const roundNumber = row.completed_rounds + 1;
      const covered = row.completed_rounds
        ? row.next_round_covered_tasks
        : row.covered_tasks;
      if (covered <= 0 || covered >= row.task_count) return [];
      const scores = row.evidence
        .filter((item) => item.round_number === roundNumber)
        .map((item) => item.score);
      const target = targetFor(row, roundNumber);
      // Split pages have no inline evidence, so their stored aggregate supplies the mean.
      const nextMean =
        row.next_round_score ??
        (scores.length
          ? scores.reduce((sum, score) => sum + score, 0) / scores.length
          : null);
      return [
        {
          key: JSON.stringify(target),
          target,
          label: labelFor(row),
          configuration: row.configuration,
          roundNumber,
          coveredTaskCount: covered,
          taskCount: row.task_count,
          // A row with no complete round has a mean over its first attempts; a later
          // round's mean uses only that round's grades.
          scoreSoFar: row.completed_rounds === 0 ? row.mean_score : nextMean,
        },
      ];
    })
    .sort(
      (left, right) =>
        right.coveredTaskCount - left.coveredTaskCount ||
        left.roundNumber - right.roundNumber,
    );
}

/** The incomplete rounds of a page whose rows are scored live by the server: the
 *  closest first, its action, and its missing tasks read only when opened. */
export function RowRoundProgress({
  rounds,
  runsHref,
  canLaunch = true,
  convertible = false,
}: {
  rounds: readonly RowRound[];
  runsHref: (groupId: string) => string;
  /** False for a reader `POST /run-groups` refuses: a view-only share or archived benchmark. */
  canLaunch?: boolean;
  /** A published benchmark's rows, whose rounds may become campaigns. */
  convertible?: boolean;
}) {
  const [position, setPosition] = useState({ key: "", offset: 0 });
  const { held, hold } = useHeldRound(rounds, (round) => round.key);
  const pagedWhileHeld = useRef(false);
  const roundsKey = rounds.map((round) => round.key).join("|");
  const heldGone = held !== null && held.index < 0;
  let offset = 0;
  if (held) {
    offset = held.vacated;
  } else if (position.key === roundsKey) {
    offset = Math.min(position.offset, Math.max(0, rounds.length - 1));
  }
  const round = held?.round ?? rounds[offset];
  if (!round) return null;
  const missingCount = round.taskCount - round.coveredTaskCount;
  return (
    <section aria-label="Incomplete benchmark round" className="mt-4">
      <h3 className="mb-2 text-faint">
        {offset === 0 ? "Closest incomplete round" : "Incomplete round"}
        {round.label ? ` · ${round.label}` : ""}
      </h3>
      <p>
        {round.coveredTaskCount}/{round.taskCount} tasks complete ·{" "}
        {missingCount} remaining
      </p>
      {round.scoreSoFar != null ? (
        <p className="mt-1 text-muted">
          Mean so far {round.scoreSoFar.toFixed(4)}
        </p>
      ) : null}
      {canLaunch ? (
        <CompleteRoundAction
          key={`action:${round.key}`}
          target={round.target}
          configuration={round.configuration}
          missingTaskTotal={missingCount}
          runsHref={runsHref}
          convertible={convertible}
          onBusyChange={(busy) => {
            if (busy) {
              pagedWhileHeld.current = false;
              hold(round, offset);
              return;
            }
            const paged = pagedWhileHeld.current;
            pagedWhileHeld.current = false;
            if (!paged && heldGone && held) {
              setPosition({
                key: roundsKey,
                offset: Math.min(held.vacated, Math.max(0, rounds.length - 1)),
              });
            }
            hold(null);
          }}
        />
      ) : null}
      <p className="mt-1 text-faint">
        {setupLine(round.configuration, round.roundNumber)}
      </p>
      <p className="mt-1 text-faint">
        {`Judge: ${judgesText(round.configuration.judges)} · Options: ${optionsText(round.configuration.agentOptions)}`}
      </p>
      <RoundGapDetails
        key={`gap:${round.key}`}
        target={round.target}
        missingCount={missingCount}
      />
      <RoundPager
        offset={offset}
        total={rounds.length}
        heldGone={heldGone}
        onOffsetChange={(next) => {
          pagedWhileHeld.current = true;
          hold(null);
          setPosition({ key: roundsKey, offset: next });
        }}
      />
    </section>
  );
}

/** A row round's missing tasks, contributors and routes, read when the list opens. */
function RoundGapDetails({
  target,
  missingCount,
}: {
  target: RowRound["target"];
  missingCount: number;
}) {
  const [opened, setOpened] = useState(false);
  const [missingOffset, setMissingOffset] = useState(0);
  const [read, setRead] = useState<
    | { readonly offset: number; readonly progress: DatasetLeaderboardProgress }
    | { readonly offset: number; readonly message: string }
    | null
  >(null);
  // The page rebuilds `target` on every render; reading by its value keeps one read.
  const targetKey = JSON.stringify(target);
  const stable = useMemo(
    () => JSON.parse(targetKey) as RowRound["target"],
    [targetKey],
  );
  useEffect(() => {
    if (!opened) return;
    let current = true;
    fetchRoundGap(stable, missingOffset).then(
      (answer) => {
        if (!current) return;
        setRead(
          "refused" in answer
            ? { offset: missingOffset, message: answer.refused }
            : { offset: missingOffset, progress: answer },
        );
      },
      (error: unknown) => {
        if (current)
          setRead({ offset: missingOffset, message: errorMessage(error) });
      },
    );
    return () => {
      current = false;
    };
  }, [opened, missingOffset, stable]);
  const settled = read !== null && read.offset === missingOffset ? read : null;
  const routes =
    settled && "progress" in settled
      ? routesText(settled.progress.configuration)
      : "";
  return (
    <details
      className="mt-2"
      onToggle={(event) => setOpened(event.currentTarget.open)}
    >
      <summary className="cursor-pointer text-accent">
        {missingCount} missing task{missingCount === 1 ? "" : "s"}
      </summary>
      {!opened ? null : settled === null ? (
        <p role="status" className="mt-2 text-faint">
          Loading missing tasks…
        </p>
      ) : "message" in settled ? (
        <p role="alert" className="mt-2 text-err">
          {settled.message}
        </p>
      ) : (
        <>
          <p className="mt-2 text-faint">{`Contributors: ${contributorsText(settled.progress.contributors)}`}</p>
          {routes ? <p className="mt-1 text-faint">{routes}</p> : null}
          <MissingTaskList
            tasks={settled.progress.missingTasks}
            total={settled.progress.missingTaskTotal}
            offset={settled.progress.missingTaskOffset}
            limit={settled.progress.missingTaskLimit}
            onOffsetChange={setMissingOffset}
          />
        </>
      )}
    </details>
  );
}
