"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { Chip } from "@/components/ui/chip";
import { counted, Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EvalBuildForm,
  type EvalMap,
  fetchEvalBuildForm,
  fetchEvalMap,
  refinementKeys,
} from "@/data/refinement-client";

import { plain } from "../../evals-list";
import { evalFormHref } from "../../workflows/workflow-addresses";

/** The sections in the local page's words, drawn in this order; an unknown one follows, as it is.
 *  Maps, so a code such as `toString` is unknown here too. */
const SECTION_WORDS = new Map([
  ["lifecycle", "Workflow steps"], ["seats", "Participants"], ["messaging", "Communication"],
  ["processes", "Background processes"], ["hooks", "Hooks"], ["installs", "Installs"], ["access", "Access"],
  ["applications", "Applications"], ["state", "State"], ["files", "Files"], ["observation", "Observation"],
  ["failure_modes", "Failure modes"], ["brief_fit", "Brief fit"],
]);
const SUPPORT_WORDS = new Map([
  ["adapter_required", "Needs adapter"], ["infrastructure_required", "Needs infrastructure"],
  ["unknown", "Unknown"], ["workflow", "Workflow"], ["harness", "Harness"], ["git_history", "Needs Git history"],
]);
const BASIS_WORDS = new Map([["observed", "Observed"], ["configured", "Configured"], ["inferred", "Inferred"]]);

/** A fact needs work when the workflow or the harness does not already give it. */
const needsWork = (fact: EvalMap["facts"][number]) => fact.support !== "workflow" && fact.support !== "harness";

/** An eval's map, read under the eval's key so its notice reads it again. */
export function WorkflowMap({ userId, evalId, canBuildFromMap = false }: {
  userId: string;
  evalId: string;
  /** True only for a completed map-only eval that may offer Build from this map. */
  canBuildFromMap?: boolean;
}) {
  const read = useQuery({
    queryKey: [...refinementKeys.eval(userId, evalId), "map"],
    queryFn: ({ signal }) => fetchEvalMap(evalId, signal),
  });
  const buildForm = useQuery({
    queryKey: refinementKeys.evalBuildForm(userId, evalId),
    queryFn: ({ signal }) => fetchEvalBuildForm(evalId, signal),
    enabled: canBuildFromMap && Boolean(read.data),
  });
  const buildError =
    buildForm.isError && !(buildForm.error instanceof DatasetRequestError && buildForm.error.status === 404);
  return (
    <>
      {read.isError ? <Failure text="Could not load the map." onRetry={() => void read.refetch()} /> : null}
      {read.isPending ? <p role="status" className="font-mono text-[11px] text-faint">Loading map…</p> : null}
      {read.data ? (
        <MapView
          evalId={evalId}
          map={read.data}
          buildForm={canBuildFromMap ? buildForm.data : undefined}
          buildError={canBuildFromMap && buildError ? () => void buildForm.refetch() : undefined}
        />
      ) : null}
    </>
  );
}

/** Where the run started, the gym, what needs work, and the rest in closed sections. Every text is the mapper's. */
function MapView({ evalId, map, buildForm, buildError }: {
  evalId: string;
  map: EvalMap;
  buildForm?: EvalBuildForm;
  buildError?: () => void;
}) {
  const { files, members, facts, open_questions: questions } = map;
  const needs = facts.filter(needsWork);
  const unknown = facts.map((fact) => fact.section).filter((section) => !SECTION_WORDS.has(section));
  const sections = [...SECTION_WORDS.keys(), ...new Set(unknown)];
  const canStart = Boolean(
    buildForm?.actions.some((action) => action.id === "start") && buildForm.workflow && buildForm.round,
  );
  return (
    <section aria-label="Workflow map" className="surface-card space-y-2 px-4 py-3 text-[12px]">
      <div className="flex flex-wrap items-center gap-2">
        <p className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          <span>{`${counted(members.length, "member")} · ${counted(map.events, "event")} · ${files.cited} of ${files.total} entry files cited`}</span>
          {map.needs_git_history ? <Chip tone="warn">Needs Git history</Chip> : null}
        </p>
        {canStart && buildForm?.workflow ? (
          <Link className="button-primary" href={evalFormHref(buildForm.workflow, buildForm.round, evalId)}>
            Build from this map
          </Link>
        ) : null}
      </div>
      {buildForm?.refused ? <p className="break-words text-warn">{buildForm.refused.summary}</p> : null}
      {buildError ? (
        <Failure text="Could not check whether this map can be built from." onRetry={buildError} />
      ) : null}
      <Start start={map.start} />
      {map.gym ? <Gym gym={map.gym} /> : null}
      {map.outlook ? <Outlook outlook={map.outlook} /> : null}
      {needs.length > 0 ? (
        <Fold title={`Needs work (${needs.length})`} open>
          <Facts facts={needs} />
        </Fold>
      ) : null}
      {questions.length > 0 ? (
        <Fold title={`Open questions (${questions.length})`} open>
          <Lines lines={questions} />
        </Fold>
      ) : null}
      {files.uncovered.length > 0 ? (
        <Fold title={`Not covered (${files.uncovered.length})`} open>
          <Lines lines={files.uncovered} />
        </Fold>
      ) : null}
      {sections.map((section) => {
        const rows = facts.filter((fact) => fact.section === section);
        return rows.length > 0 ? (
          <Fold key={section} title={`${SECTION_WORDS.get(section) ?? section} (${rows.length})`}>
            <Facts facts={rows} />
          </Fold>
        ) : null;
      })}
      {members.length > 0 ? (
        <Fold title={`Members (${members.length})`}>
          <Lines lines={members.map((member) => [member.name, member.cli, member.model].filter(Boolean).join(" · "))} />
        </Fold>
      ) : null}
      {files.left_out.length > 0 ? (
        <Fold title={`Left out (${counted(files.left_out.length, "file")})`}>
          <Lines lines={files.left_out.map((file) => `${file.path}: ${file.reason}`)} />
        </Fold>
      ) : null}
    </section>
  );
}

const TRIAL_REASONS = new Map([
  ["box_off", "The live trial is switched off."],
  ["git_history", "The build stops at the missing Git history."],
  ["retry", "A retry keeps the live trial off."],
  ["unknown_runtime", "The runtime availability was not recorded."],
]);

/** The service's saved setup needs and live trial outlook. */
function Outlook({ outlook }: { outlook: NonNullable<EvalMap["outlook"]> }) {
  const { needs, trial } = outlook;
  const reason = trial.why_not === null ? null : (TRIAL_REASONS.get(trial.why_not) ?? trial.why_not);
  let status = "will not run";
  if (trial.runs) status = "will run if the build passes its checks";
  else if (trial.why_not === "unknown_runtime") status = "unknown";
  return (
    <div className="space-y-1">
      <h3 className="font-medium">Setup outlook</h3>
      {!outlook.mapped ? <p>Workflow not mapped yet.</p> : null}
      {needs.length > 0 ? (
        <ul aria-label="Missing setup" className="space-y-0.5">
          {needs.map((need, at) => (
            <li key={`${at} ${need.name}`} className="break-all">
              <span>{need.name}</span> · <span>{SUPPORT_WORDS.get(need.support) ?? need.support}</span>
            </li>
          ))}
        </ul>
      ) : null}
      <p className={`break-words ${trial.runs ? "text-ok" : "text-warn"}`}>
        {`Live trial: ${status} · ${counted(trial.minutes, "minute")}.`}
        {reason ? ` ${reason}` : null}
      </p>
    </div>
  );
}

/** The commits the run is replayed between, and the message that opened it. */
function Start({ start }: { start: EvalMap["start"] }) {
  const { repository, start_commit: first, final_commit: last, compared_commit: compared, opening } = start;
  const from = [repository, first].filter(Boolean).join(" at ");
  const commits = [
    from && `Starts from ${from}`,
    compared && `compared with ${compared}`,
    last && last !== compared && `ends at ${last}`,
  ].filter(Boolean).join(", ");
  return (
    <>
      {commits ? <p className="break-words">{commits}</p> : null}
      {/* Review finding shown invalid: an opening is made only with a member, so "to" never ends bare. */}
      {opening ? (
        <p className="whitespace-pre-wrap break-words">{`Opening message to ${opening.members.join(", ")}: “${opening.message}”`}</p>
      ) : null}
      {opening?.source ? <p className="break-words text-muted">{`Inferred from ${opening.source}`}</p> : null}
    </>
  );
}

/** The reusable environment the mapper chose, why, and what it answered for the person. */
function Gym({ gym }: { gym: NonNullable<EvalMap["gym"]> }) {
  return (
    <div className="space-y-0.5">
      {/* Review finding shown invalid: an empty `why` leaves one space a browser doesn't draw. */}
      <p className="break-words">{`${gym.id === null ? "Gym: none fits yet" : `Gym: ${gym.id}`}. ${gym.why}`}</p>
      {gym.runner_up !== null ? <p className="text-muted">{`Next best: ${gym.runner_up}`}</p> : null}
      {gym.borrow.length > 0 ? <p className="break-words text-muted">{`Could borrow from: ${gym.borrow.join(", ")}`}</p> : null}
      {gym.answers.length > 0 ? (
        <Fold title={`Gym answers (${gym.answers.length})`}>
          <Lines lines={gym.answers.map((each) => `${plain(each.name)}: ${each.answer}`)} />
        </Fold>
      ) : null}
    </div>
  );
}

/** A titled part that opens and closes; it starts open where it needs work. */
function Fold({ title, open = false, children }: { title: string; open?: boolean; children: ReactNode }) {
  return (
    <details open={open}>
      <summary className="cursor-pointer font-medium">{title}</summary>
      <div className="space-y-2 pt-1 pl-3">{children}</div>
    </details>
  );
}

/** Lines of the mapper's text, one below another. */
function Lines({ lines }: { lines: readonly string[] }) {
  return (
    <ul className="space-y-0.5">
      {lines.map((line, at) => (
        // Two lines may read the same.
        <li key={`${at} ${line}`} className="whitespace-pre-wrap break-words">{line}</li>
      ))}
    </ul>
  );
}

/** Facts as stacked blocks: what it is, whether it needs work, what it does and where it was found. */
function Facts({ facts }: { facts: EvalMap["facts"] }) {
  return (
    <ul className="space-y-2">
      {facts.map((fact, at) => (
        // A fact has no id of its own.
        <li key={`${at} ${fact.subject}`} className="space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <span className="min-w-0 font-medium break-words">{fact.subject}</span>
            <Chip tone={needsWork(fact) ? "warn" : "neutral"}>{SUPPORT_WORDS.get(fact.support) ?? fact.support}</Chip>
          </div>
          <p className="whitespace-pre-wrap break-words text-muted">{fact.detail}</p>
          <Found basis={BASIS_WORDS.get(fact.basis) ?? fact.basis} places={fact.found_in} />
        </li>
      ))}
    </ul>
  );
}

/** How a fact is known, and the places it cites, closed. */
function Found({ basis, places }: { basis: string; places: readonly string[] }) {
  if (places.length === 0) return <p className="text-faint">{basis}</p>;
  return (
    <details>
      <summary className="cursor-pointer text-faint">{`${basis}, found in ${counted(places.length, "place")}`}</summary>
      <ul className="pl-3 font-mono text-[11px] break-all text-muted">
        {places.map((place, at) => (
          <li key={`${at} ${place}`}>{place}</li>
        ))}
      </ul>
    </details>
  );
}
