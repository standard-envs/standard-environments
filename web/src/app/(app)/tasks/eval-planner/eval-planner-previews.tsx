"use client";

import { hashKey, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Markdown } from "@/components/ui/markdown";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  assertEvalPlanId,
  evalPlanBriefStageSchema,
  fetchEvalPlannerCatalog,
  previewEvalPlanBrief,
  previewEvalPlanGym,
  previewEvalPlanScaffold,
  type EvalPlanBrief,
  type EvalPlanPreview,
  type EvalPlannerOptions,
  type PreviewEvalPlanFilesInput,
} from "@/data/eval-planner-client";
import { cn } from "@/lib/utils";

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

/** World-mode overrides for scaffold and gym previews; empty string omits `world`. */
const WORLD_OPTIONS = [
  ["", "Default"],
  ["captured", "Captured"],
  ["invented", "Invented"],
] as const;

type WorldChoice = (typeof WORLD_OPTIONS)[number][0];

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

/** Extract sorted unique gym template ids from the shared catalog response. */
function catalogGymIds(catalog: Record<string, unknown> | undefined): string[] {
  const gyms = catalog?.gyms;
  if (!Array.isArray(gyms)) return [];
  const ids = new Set<string>();
  for (const entry of gyms) {
    if (entry && typeof entry === "object" && !Array.isArray(entry)) {
      const id = (entry as Record<string, unknown>).id;
      if (typeof id === "string" && id.trim()) ids.add(id.trim());
    }
  }
  return [...ids].sort();
}

/** Build the optional scaffold/gym request payload, returning undefined when defaults apply. */
function filePreviewInput(gymId: string, world: WorldChoice): PreviewEvalPlanFilesInput | undefined {
  const trimmed = gymId.trim();
  if (!trimmed && !world) return undefined;
  return {
    ...(trimmed ? { gym_id: trimmed } : {}),
    ...(world ? { world } : {}),
  };
}

/** Derive a safe download filename from a preview path or identifier. */
function safeDownloadName(raw: string, fallback: string): string {
  const leaf = raw.split(/[\\/]/).filter(Boolean).pop() ?? "";
  const cleaned = leaf.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
  return cleaned || fallback;
}

/** Write text to the browser clipboard and report whether the write succeeded. */
async function writeClipboard(text: string): Promise<boolean> {
  if (!navigator.clipboard?.writeText) return false;
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** Trigger a local browser download for a rendered text preview. */
function downloadText(filename: string, text: string, mimeType: string) {
  const url = URL.createObjectURL(new Blob([text], { type: mimeType }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  // Some browsers read the blob after click() returns; revoking synchronously can cancel it.
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** One toggle in a group: pressed marks the current choice. */
function Choice({ pressed, label, onPick, section = false }: {
  pressed: boolean; label: string; onPick: () => void;
  /** A choice that swaps the content below is a section name, drawn bold. */
  section?: boolean;
}) {
  // A pressed pill takes the accent fill; an open one keeps the panel fill, so the current choice reads on its own.
  const tone = pressed ? "border-accent bg-accent-dim text-accent" : "border-border bg-panel text-muted";
  return (
    <button type="button" aria-pressed={pressed} onClick={onPick} className={cn("rounded-full border px-2 py-0.5", section && "font-bold", tone)}>
      {label}
    </button>
  );
}

/** Copy and download controls bound to the current preview text and filename. */
function ExportActions({
  copyLabel,
  downloadLabel,
  text,
  filename,
  mimeType,
  copyKey,
}: {
  copyLabel: string;
  downloadLabel: string;
  text: string;
  filename: string;
  mimeType: string;
  copyKey: string;
}) {
  const [copyState, setCopyState] = useState<{ key: string; text: string; ok: boolean } | null>(null);
  const current = copyState?.key === copyKey && copyState.text === text ? copyState : null;
  const isCopied = current?.ok === true;
  const copyFailed = current?.ok === false;

  /** Copy the displayed preview text and update inline status without timers. */
  async function handleCopy() {
    const ok = await writeClipboard(text);
    setCopyState({ key: copyKey, text, ok });
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" onClick={() => void handleCopy()} className="text-accent">
        {isCopied ? "Copied" : copyLabel}
      </button>
      <button type="button" onClick={() => downloadText(filename, text, mimeType)} className="text-accent">
        {downloadLabel}
      </button>
      {copyFailed ? <span role="alert" className="text-err">Could not copy to clipboard.</span> : null}
    </div>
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

/** Files in name order, with copy/download actions and the chosen file in a plain box. */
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
      {chosen !== "" ? (
        <ExportActions
          copyLabel="Copy file"
          downloadLabel="Download file"
          text={text}
          filename={safeDownloadName(chosen, "preview.txt")}
          mimeType="text/plain;charset=utf-8"
          copyKey={chosen}
        />
      ) : null}
      <pre className="text-text">{text}</pre>
      <ContractTiles contract={preview.contract} />
    </div>
  );
}

/** A brief's markdown with copy/download actions and images left as text so nothing is fetched. */
function BriefView({ data, planId, stage }: { data: EvalPlanBrief; planId: string; stage: string }) {
  const markdown = typeof data.brief.markdown === "string" ? data.brief.markdown : "";
  return (
    <div>
      <ExportActions
        copyLabel="Copy brief"
        downloadLabel="Download brief"
        text={markdown}
        filename={safeDownloadName(`${planId}-${stage}-brief.md`, "brief.md")}
        mimeType="text/markdown;charset=utf-8"
        copyKey={`${planId}:${stage}`}
      />
      <Markdown images={false}>{markdown}</Markdown>
    </div>
  );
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

/** Read-only brief, scaffold and gym previews for one owned plan. */
export function EvalPlannerPreviews({ userId, planId, planVersion, initialStage = "scaffold_gaps" }: {
  userId: string; planId: string; planVersion?: number; initialStage?: typeof evalPlanBriefStageSchema._output;
}) {
  const [mode, setMode] = useState<(typeof MODES)[number]>("brief");
  const [stage, setStage] = useState(initialStage);
  const [gymId, setGymId] = useState("");
  const [world, setWorld] = useState<WorldChoice>("");
  const version = planVersion ?? null;
  let planError = "";
  try {
    assertEvalPlanId(planId);
  } catch (error) {
    planError = error instanceof Error ? error.message : "invalid plan id";
  }
  const open = planError === "";
  const fileMode = mode === "scaffold" || mode === "gym";
  const fileInput = filePreviewInput(gymId, world);
  // A file choice is keyed by the same key as the preview it was made in, so no other preview can show it.
  const scope = ["eval-plan-preview", userId, planId, version];
  const scaffoldKey = [...scope, "scaffold", gymId || null, world || null];
  const gymKey = [...scope, "gym", gymId || null, world || null];
  const options = (signal: AbortSignal): EvalPlannerOptions => ({ signal });
  const catalogQuery = useQuery({
    queryKey: ["eval-planner-catalog-gyms", userId],
    enabled: open && fileMode,
    ...ON_DEMAND,
    queryFn: ({ signal }) => fetchEvalPlannerCatalog(options(signal)),
  });
  const gymOptions = catalogGymIds(catalogQuery.data?.catalog);
  const visibleGymOptions = gymId && !gymOptions.includes(gymId) ? [gymId, ...gymOptions] : gymOptions;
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
    queryFn: ({ signal }) => previewEvalPlanScaffold(planId, fileInput, options(signal)),
  });
  const gymQuery = useQuery({
    queryKey: gymKey,
    enabled: open && mode === "gym",
    ...ON_DEMAND,
    queryFn: ({ signal }) => previewEvalPlanGym(planId, fileInput, options(signal)),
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
          <Choice key={item} section pressed={item === mode} label={MODE_LABELS.get(item) ?? item} onPick={() => setMode(item)} />
        ))}
      </div>
      {planError !== "" ? <p className="text-err">{planError}</p> : null}
      {mode === "brief" && planError === "" ? (
        <div role="group" aria-label="Brief stage">
          {evalPlanBriefStageSchema.options.map((item) => (
            <Choice key={item} section pressed={item === stage} label={stageLabel(item)} onPick={() => setStage(item)} />
          ))}
        </div>
      ) : null}
      {fileMode && planError === "" ? (
        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-1.5 text-muted">
            <span>Gym template</span>
            <select
              aria-label="Gym template"
              className="input text-text"
              value={gymId}
              onChange={(event) => setGymId(event.target.value)}
            >
              <option value="">Default (plan base gym)</option>
              {visibleGymOptions.map((id) => (
                <option key={id} value={id}>{id}</option>
              ))}
            </select>
          </label>
          <div role="group" aria-label="World mode" className="flex items-center gap-1">
            {WORLD_OPTIONS.map(([value, label]) => (
              <Choice key={value || "default"} pressed={world === value} label={label} onPick={() => setWorld(value)} />
            ))}
          </div>
          {catalogQuery.isError && !catalogQuery.isFetching ? (
            <div className="flex items-center gap-2">
              <span role="alert" className="text-err">{failureText(catalogQuery.error)}</span>
              <button type="button" onClick={() => void catalogQuery.refetch()} className="text-accent">Retry gyms</button>
            </div>
          ) : null}
        </div>
      ) : null}
      {active && active.data ? (
        <button
          type="button"
          onClick={() => {
            void active.refetch();
            if (fileMode) void catalogQuery.refetch();
          }}
          className="text-accent"
        >
          Refresh
        </button>
      ) : null}
      {/* A retried first load is pending again; `isFetching` would also hide this notice while offline. */}
      {active && active.isPending && active.fetchStatus !== "idle" ? <p className="text-faint">Loading preview.</p> : null}
      {active && active.isError && !active.isFetching ? (
        <Failure
          error={active.error}
          onRetry={() => {
            void active.refetch();
            if (fileMode) void catalogQuery.refetch();
          }}
        />
      ) : null}
      {mode === "brief" && briefQuery.data ? <BriefView data={briefQuery.data} planId={planId} stage={stage} /> : null}
      {mode === "scaffold" && scaffoldQuery.data ? <FilesView key={hashKey(scaffoldKey)} preview={scaffoldQuery.data} /> : null}
      {mode === "gym" && gymQuery.data ? <FilesView key={hashKey(gymKey)} preview={gymQuery.data} /> : null}
    </section>
  );
}
