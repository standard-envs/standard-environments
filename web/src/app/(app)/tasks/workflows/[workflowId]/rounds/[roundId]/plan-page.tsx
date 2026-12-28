"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useId, useState } from "react";

import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { counted, Failure, UNAVAILABLE, useSwitchedOn } from "@/components/workflow-refinement";
import { RoundChip, RoundSteps } from "@/components/workflow-round";
import { DatasetRequestError } from "@/data/dataset-client";
import { fetchRoundPlan, type PlanVersion, refinementKeys, type RoundPlan, withoutPresses } from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useTypedComments } from "@/lib/plan-draft";
import { formatRelative, formatViewerTimestamp } from "@/lib/utils";
import { keyRefusal } from "@/lib/zero-revocation-gate";

import { tasksSectionHref } from "../../../../tasks-sections";
import { workflowHref, workflowLaneHref } from "../../../workflow-addresses";
import { WorkflowFolder } from "../../workflow-page";
import { PlanActions, ReasonLine } from "./plan-actions";
import { PlanBuild } from "./plan-build";
import type { CommentMode, CommentPlace } from "./plan-comment";
import { PlanGroup, planTitle } from "./plan-group";
import { PlanPoints } from "./plan-points";

/** Where each version came from, in words. */
function sourceWords(source: string, owned: boolean): string {
  if (source === "edit") return owned ? "Your edit" : "Edit";
  return { draft: "First draft", revised: "Revised", approved: "Approved" }[source] ?? source;
}

/** Round statuses under which a planner has the plan. */
const AT_PLANNING: ReadonlySet<string> = new Set(["starting", "plan_queued", "planning"]);

/** The page of one round's plan: its text point by point, its versions, and the comments on it. */
export function PlanPageView({ workflowId, roundId, fromRefinements = false }: {
  workflowId: string;
  roundId: string;
  fromRefinements?: boolean;
}) {
  return (
    <WorkflowFolder workflowId={workflowId}>
      {(folder, userId, failed) => (
        <RoundView
          // Review finding shown invalid: round ids are random, so two workflows don't share one, and
          // neither this key nor the kept words' key needs the workflow in it.
          key={`${userId} ${roundId}`}
          place={{ userId, workflowId, roundId }}
          workflowName={folder.name}
          owned={folder.owner_id === userId}
          failed={failed}
          fromRefinements={fromRefinements}
        />
      )}
    </WorkflowFolder>
  );
}

/** The round as it was last read, or why there is nothing to show. */
function RoundView({
  place,
  workflowName,
  owned,
  failed,
  fromRefinements,
}: {
  place: Omit<CommentPlace, "approved">;
  workflowName: string;
  owned: boolean;
  failed: React.ReactNode;
  fromRefinements: boolean;
}) {
  const { userId, workflowId, roundId } = place;
  const client = useQueryClient();
  const key = refinementKeys.round(userId, workflowId, roundId);
  const refused = keyRefusal(client, key);
  const starts = useSwitchedOn("workflow-refinement", owned);
  const round = useQuery({
    queryKey: key,
    // A successful read lifts a refusal even when its data matches a late comment reply.
    notifyOnChangeProps: refused ? "all" : undefined,
    queryFn: ({ signal }) => fetchRoundPlan(workflowId, roundId, signal),
    // Review note: comments and edits go too, as decided: they are only for a revision or a build, which are jobs.
    select: starts ? undefined : withoutPresses,
    // A round's document holds every version's text, so only its own notices read it again. A page opened
    // again subscribes anew, and a newly ready stream re-reads what it newly hears.
    staleTime: Infinity,
  });
  useLiveSubjects([liveSubject.refinementRound(workflowId, roundId)], key);
  /** Read the round again. */
  const retry = () => void round.refetch();
  const error = round.error ?? refused;
  const status = error instanceof DatasetRequestError ? error.status : undefined;
  const data = refused ? undefined : round.data;

  let body;
  if (status === 404) body = <Failure text="This plan was not found." />;
  else if (!data) {
    body = error ? (
      <Failure text={status === 503 ? UNAVAILABLE : "Could not load this plan."} onRetry={retry} />
    ) : (
      <p role="status" className="font-mono text-[11px] text-faint">Loading plan…</p>
    );
  } else {
    body = <Plan place={{ ...place, approved: data.approved !== null }} data={data} owned={owned} />;
  }

  const crumbs = [
    { label: "Workflows", href: tasksSectionHref("workflows") },
    { label: workflowName, href: workflowHref(workflowId) },
    ...(data?.lane?.trim() ? [{ label: data.lane, href: workflowLaneHref(workflowId, data.lane) }] : []),
  ];

  return (
    <div className="mx-auto w-full max-w-5xl">
      <header className="space-y-1.5 border-b border-border px-4 py-3">
        <WorkflowCrumbs items={crumbs} />
        <div className="flex flex-wrap items-center gap-2">
          {fromRefinements ? (
            <Link className="button-secondary" href={tasksSectionHref("refinements")} prefetch={false}>
              Back to the list
            </Link>
          ) : null}
          <h1 className="min-w-0 break-words text-[15px] font-medium">
            {planTitle(data)}
          </h1>
          {/* A revision that did not finish says so below; the round's own status would say otherwise. */}
          {data && data.problem === null ? <RoundChip status={data.status} /> : null}
        </div>
      </header>
      <div className="space-y-3 p-4">
        {failed}
        {data && round.isError ? <Failure text="Could not refresh this plan." onRetry={retry} /> : null}
        {data ? <RoundDetails data={data} /> : null}
        {data ? <PlanGroup workflowId={workflowId} round={data} /> : null}
        {body}
      </div>
    </div>
  );
}

/** The selected round's saved facts, including its steps until the Build card shows them. */
function RoundDetails({ data }: { data: RoundPlan }) {
  const facts = [
    ["Plan ID", data.id],
    ["Saved repository", data.repository?.full_name],
    ["Folder", data.repository?.folder],
    ["Commit", data.repository?.commit.slice(0, 7)],
    ["Work run", data.workRun],
    ["Session tree", data.tree],
    ["Input run", data.inputRun],
  ];
  return (
    <section aria-label="Round details" className="surface-card space-y-2 p-4">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        {data.title && <h2 className="break-words text-sm font-semibold text-ink">{data.title}</h2>}
        {data.number !== undefined && <span className="section-label">Round {data.number}</span>}
        {data.createdAt && (
          <time className="text-[11px] text-muted" dateTime={data.createdAt}>Started {formatViewerTimestamp(data.createdAt)}</time>
        )}
      </div>
      {data.goal && <p className="whitespace-pre-wrap break-words text-[12.5px] text-ink">{data.goal}</p>}
      <dl className="flex flex-wrap gap-x-5 gap-y-1 text-[11px]">
        {facts.map(([label, value]) => value && (
          <div key={label} className="min-w-0">
            <dt className="text-muted">{label}</dt>
            <dd className="break-all font-mono">{value}</dd>
          </div>
        ))}
      </dl>
      {data.planVersionSummary && <p className="text-[12.5px] text-muted">{data.planVersionSummary}</p>}
      {data.approved === null && <RoundSteps stages={data.stages} />}
    </section>
  );
}

/** A round's plan, or what stands in its place while there is none. */
function Plan({ place, data, owned }: { place: CommentPlace; data: RoundPlan; owned: boolean }) {
  const newest = data.versions.at(-1);
  if (!newest) {
    if (AT_PLANNING.has(data.status)) return <p className="text-[12.5px] text-muted">The plan appears here when it is written.</p>;
    if (data.status === "plan_failed" && data.failure !== null) return <ReasonLine reason={data.failure} owned={owned} />;
    return <p className="text-[12.5px] text-muted">This round has no plan.</p>;
  }
  return <Versions place={place} data={data} owned={owned} newest={newest} />;
}

/** The plan's versions, the one shown, what it is compared with, and the comments. */
function Versions({ place, data, owned, newest }: { place: CommentPlace; data: RoundPlan; owned: boolean; newest: PlanVersion }) {
  // Null follows the newest version and the one before the shown one.
  const [picked, setPicked] = useState<number | null>(null);
  const [against, setAgainst] = useState<number | "nothing" | null>(null);
  const typed = useTypedComments(place.userId, place.roundId);
  const shown = data.versions.find((version) => version.version === picked) ?? newest;
  // Only a version with text can be compared with; a kept-back one says why when it is shown.
  const earlier = data.versions.filter((version) => version.version < shown.version && version.text !== null);
  const older = against === "nothing" ? undefined : (earlier.find((version) => version.version === against) ?? earlier.at(-1));
  const latest = shown === newest;
  const index = latest && shown.text !== null ? data.reportIndex : undefined;
  let mode: CommentMode = "read";
  if (latest && data.commentAction) mode = data.commentAction.enabled ? "write" : "closed";
  const unsent = data.comments.filter((comment) => comment.state === "draft");

  return (
    <>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-[11.5px]">
        <p className="font-mono text-[10.5px] text-faint">
          Version {shown.version} of {data.versions.length} · {sourceWords(shown.source, owned)}
          {shown.at ? ` · ${formatRelative(shown.at)}` : ""}
        </p>
        {data.versions.length > 1 ? (
          <label className="flex items-center gap-1.5">
            Show
            <select
              className="input text-[11.5px]"
              aria-label="Show version"
              value={shown.version}
              onChange={(event) => setPicked(Number(event.target.value) === newest.version ? null : Number(event.target.value))}
            >
              {data.versions.map((version) => (
                <option key={version.version} value={version.version}>Version {version.version}</option>
              ))}
            </select>
          </label>
        ) : null}
        {earlier.length > 0 ? (
          <label className="flex items-center gap-1.5">
            Compare with
            <select
              className="input text-[11.5px]"
              aria-label="Compare with"
              value={older?.version ?? "nothing"}
              onChange={(event) => setAgainst(event.target.value === "nothing" ? "nothing" : Number(event.target.value))}
            >
              <option value="nothing">Nothing</option>
              {earlier.map((version) => (
                <option key={version.version} value={version.version}>Version {version.version}</option>
              ))}
            </select>
          </label>
        ) : null}
      </div>
      {shown.text !== null ? (
        <SavedMarkdown key={`${shown.version} ${owned}`} version={shown.version} text={shown.text} />
      ) : null}
      {AT_PLANNING.has(data.status) ? <p className="text-[12.5px] text-muted">Being revised.</p> : null}
      {data.problem !== null ? <ReasonLine reason={data.problem} owned={owned} /> : null}
      {data.approved !== null && data.planVersionSummary === undefined ? (
        <p className="text-[12.5px] text-muted">Version {data.approved} is approved.</p>
      ) : null}
      {data.approved !== null ? <PlanBuild place={place} data={data} owned={owned} /> : null}
      {mode === "write" && unsent.length > 0 ? (
        <p className="text-[12.5px]">
          {/* Review note: the first draft is enough. The service holds a point's name back from no ordinary
              heading, so each draft has its box, and points of one name share one draft and one box. */}
          <button
            type="button"
            className="text-accent underline underline-offset-2"
            onClick={() => document.getElementById(`draft-${unsent[0].id}`)?.focus()}
          >
            {counted(unsent.length, "comment")} saved, not sent.
          </button>
        </p>
      ) : null}
      {!latest && data.commentAction ? (
        <p className="flex flex-wrap items-center gap-2 text-[12.5px]">
          {/* Review note: not a caption. The ticket asks that acting on an older version be refused clearly. */}
          {data.approved === null ? "Act on the newest version." : null}
          <button type="button" className="button-secondary" onClick={() => setPicked(null)}>
            Comment on the newest version
          </button>
        </p>
      ) : null}
      <PlanActions
        place={place}
        data={data}
        newest={newest}
        latest={latest}
        typed={typed}
        onCompare={(version) => {
          setPicked(null);
          setAgainst(version);
        }}
      >
        {index && (
          <p className="font-mono text-[11px] text-muted">
            Report index · {index.entries} {index.entries === 1 ? "entry" : "entries"} · {counted(index.items, "item")} · {index.missing} missing
          </p>
        )}
        {shown.text === null ? (
          <p className="text-[12.5px] text-muted">{shown.withheld ?? "Plan text unavailable."}</p>
        ) : (
          <PlanPoints
            place={place}
            shown={{ ...shown, text: shown.text }}
            older={older}
            comments={data.comments}
            mode={mode}
            newest={latest}
            typed={typed}
          />
        )}
      </PlanActions>
    </>
  );
}

/** Open the selected version's saved text beside the plan reader. */
function SavedMarkdown({ version, text }: { version: number; text: string }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const bytes = new TextEncoder().encode(text).length;

  return (
    <div className="space-y-2">
      <button
        type="button"
        className="button-secondary"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen(!open)}
      >
        Saved Markdown · {version}.md ({counted(bytes, "byte")})
      </button>
      <div id={id} role="region" aria-label="Saved Markdown source" hidden={!open}>
        {open ? (
          <pre className="surface-card whitespace-pre-wrap p-3 font-mono text-[12px] [overflow-wrap:anywhere]">{text}</pre>
        ) : null}
      </div>
    </div>
  );
}
