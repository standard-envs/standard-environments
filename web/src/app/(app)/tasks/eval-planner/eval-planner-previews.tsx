"use client";

import { hashKey, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Markdown } from "@/components/ui/markdown";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  assertEvalPlanId,
  evalPlanBriefStageSchema,
  previewEvalPlanBrief,
  previewEvalPlanGym,
  previewEvalPlanScaffold,
  type EvalPlanBrief,
  type EvalPlanPreview,
  type EvalPlannerOptions,
} from "@/data/eval-planner-client";

/** A preview rereads when its key changes or the viewer asks, never on a mode switch, focus or reconnect. */
const ON_DEMAND = { retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, staleTime: Infinity } as const;

/** The three read-only views, in selector order. */
const MODES = ["brief", "scaffold", "gym"] as const;

/** What each mode's button says. */
const MODE_LABELS = new Map<string, string>([
  ["brief", "Brief"],
  ["scaffold", "Scaffold preview"],
  ["gym", "Gym preview"],
]);

/** A stage id as words, so the button reads the same as the brief it asks for. */
function stageLabel(stage: string): string {
  return stage.replaceAll("_", " ");
}

/** UTF-8 bytes of one rendered file. */
function byteCount(text: string): number {
  return new TextEncoder().encode(text).length;
}

/** The notice a 503 gets; every other refusal shows its own message. */
function failureText(error: unknown): string {
  if (error instanceof DatasetRequestError && error.status === 503) {
    return "Refinement is unavailable. Try again later.";
  }
  return error instanceof Error ? error.message : "Preview failed.";
}

/** One toggle in a group: pressed marks the current choice. */
function Choice({ pressed, label, onPick }: { pressed: boolean; label: string; onPick: () => void }) {
  // A pressed pill takes the accent fill; an open one keeps the panel fill, so the current choice reads on its own.
  const tone = pressed ? "border-accent bg-accent-dim text-accent" : "border-border bg-panel text-muted";
  return (
    <button type="button" aria-pressed={pressed} onClick={onPick} className={`rounded-full border px-2 py-0.5 ${tone}`}>
      {label}
    </button>
  );
}

/** The contract's own keys, each as a tile. A missing key reads as absent. */
function ContractTiles({ contract }: { contract: Record<string, unknown> }) {
  const entries = new Map(Object.entries(contract).filter(([key]) => Object.hasOwn(contract, key)));
  return (
    <TileGrid>
      {[...entries].map(([key, value]) => (
        <Tile key={key}>
          <span className="text-text">{key}</span>
          <span className="text-faint">{typeof value === "string" ? value : JSON.stringify(value)}</span>
        </Tile>
      ))}
    </TileGrid>
  );
}

/** Files in name order, with the chosen one's text in a plain box. */
function FilesView({ preview }: { preview: EvalPlanPreview }) {
  const files = new Map(Object.entries(preview.files).filter(([name]) => Object.hasOwn(preview.files, name)));
  const names = [...files.keys()].sort();
  const first = names[0] ?? "";
  const [chosen, setChosen] = useState(first);
  // A refresh can drop the chosen file, so the choice itself moves to the first file and stays there.
  if (chosen !== first && !names.includes(chosen)) setChosen(first);
  const text = files.get(chosen) ?? "";
  return (
    <div>
      <div role="group" aria-label="Files">
        {names.map((name) => (
          <Choice key={name} pressed={name === chosen} label={`${name} ${byteCount(files.get(name) ?? "")} B`} onPick={() => setChosen(name)} />
        ))}
      </div>
      <pre className="text-text">{text}</pre>
      <ContractTiles contract={preview.contract} />
    </div>
  );
}

/** A brief's markdown, with images left as text so nothing is fetched. */
function BriefView({ data }: { data: EvalPlanBrief }) {
  const markdown = typeof data.brief.markdown === "string" ? data.brief.markdown : "";
  return <Markdown images={false}>{markdown}</Markdown>;
}

/** A failed load beside whatever is already on screen, with one retry. */
function Failure({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <div>
      <p className="text-err">{failureText(error)}</p>
      <button type="button" onClick={onRetry} className="text-accent">Retry</button>
    </div>
  );
}

/**
 * Read-only brief, scaffold and gym previews for one owned plan.
 * Nothing mounts it yet: the Hub section that will is a separate ticket.
 */
export function EvalPlannerPreviews({ userId, planId, planVersion }: { userId: string; planId: string; planVersion?: number }) {
  const [mode, setMode] = useState<(typeof MODES)[number]>("brief");
  const [stage, setStage] = useState<typeof evalPlanBriefStageSchema._output>("scaffold_gaps");
  const version = planVersion ?? null;
  let planError = "";
  try {
    assertEvalPlanId(planId);
  } catch (error) {
    planError = error instanceof Error ? error.message : "invalid plan id";
  }
  const open = planError === "";
  // A file choice is keyed by the same key as the preview it was made in, so no other preview can show it.
  const scope = ["eval-plan-preview", userId, planId, version];
  const scaffoldKey = [...scope, "scaffold"];
  const gymKey = [...scope, "gym"];
  const options = (signal: AbortSignal): EvalPlannerOptions => ({ signal });
  const briefQuery = useQuery({
    queryKey: [...scope, "brief", stage],
    enabled: open && mode === "brief",
    ...ON_DEMAND,
    queryFn: ({ signal }) => previewEvalPlanBrief(planId, { stage }, options(signal)),
  });
  const scaffoldQuery = useQuery({
    queryKey: scaffoldKey,
    enabled: open && mode === "scaffold",
    ...ON_DEMAND,
    queryFn: ({ signal }) => previewEvalPlanScaffold(planId, undefined, options(signal)),
  });
  const gymQuery = useQuery({
    queryKey: gymKey,
    enabled: open && mode === "gym",
    ...ON_DEMAND,
    queryFn: ({ signal }) => previewEvalPlanGym(planId, undefined, options(signal)),
  });
  const active = new Map<string, typeof briefQuery | typeof scaffoldQuery>([
    ["brief", briefQuery],
    ["scaffold", scaffoldQuery],
    ["gym", gymQuery],
  ]).get(mode);
  return (
    <section>
      <div role="group" aria-label="Preview">
        {MODES.map((item) => (
          <Choice key={item} pressed={item === mode} label={MODE_LABELS.get(item) ?? item} onPick={() => setMode(item)} />
        ))}
      </div>
      {planError !== "" ? <p className="text-err">{planError}</p> : null}
      {mode === "brief" && planError === "" ? (
        <div role="group" aria-label="Brief stage">
          {evalPlanBriefStageSchema.options.map((item) => (
            <Choice key={item} pressed={item === stage} label={stageLabel(item)} onPick={() => setStage(item)} />
          ))}
        </div>
      ) : null}
      {active && active.data ? (
        <button type="button" onClick={() => void active.refetch()} className="text-accent">Refresh</button>
      ) : null}
      {/* A retried first load is pending again; `isFetching` would also hide this notice while offline. */}
      {active && active.isPending && active.fetchStatus !== "idle" ? <p className="text-faint">Loading preview.</p> : null}
      {active && active.isError && !active.isFetching ? <Failure error={active.error} onRetry={() => void active.refetch()} /> : null}
      {mode === "brief" && briefQuery.data ? <BriefView data={briefQuery.data} /> : null}
      {mode === "scaffold" && scaffoldQuery.data ? <FilesView key={hashKey(scaffoldKey)} preview={scaffoldQuery.data} /> : null}
      {mode === "gym" && gymQuery.data ? <FilesView key={hashKey(gymKey)} preview={gymQuery.data} /> : null}
    </section>
  );
}
