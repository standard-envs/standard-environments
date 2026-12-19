"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { saveBlob } from "@/lib/download";
import { jsonl, partition, selectExamples, type Filters, type Attempt } from "./records";
import { loadExport, verifyExport, type Scope, type Source, type Snapshot } from "./source";

const initial: Filters = { format: "SFT", minimum: 0, model: "", harness: "", all: false };
const field = "input mt-1 block w-full min-w-0";
const grid = "grid grid-cols-1 gap-3 sm:grid-cols-2";
const warning = "rounded border border-border p-3 text-warn";

/** Display the actual source of each preview row. */
function Evidence({ row, label }: { row: Attempt; label: string }) {
  return <div className="min-w-0 rounded bg-elev p-3">
    <div className="flex items-center justify-between">
      <strong>{label}</strong><span className="font-mono text-ok">{row.reward}</span>
    </div>
    <a href={"/trials/" + row.trial} target="_blank" rel="noreferrer" className="break-all text-accent underline">
      {row.harness} · {row.model} · {row.trial.slice(0, 8)}
    </a>
    <p className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words">{row.messages.at(-1)?.content}</p>
    <details className="mt-2">
      <summary className="cursor-pointer text-accent">Inspect conversation</summary>
      <div className="mt-2 max-h-96 space-y-2 overflow-auto">
        {row.messages.map((message, index) => <div key={index} className="border-t border-border py-1">
          <span className="text-xs font-semibold text-muted">{message.role} {message.tool_call_id}</span>
          {message.content && <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all">{message.content}</pre>}
          {message.tool_calls?.map((call) => <details key={call.id}>
            <summary className="cursor-pointer break-all text-accent">{call.function.name}</summary>
            <pre className="whitespace-pre-wrap break-all">{JSON.stringify(JSON.parse(call.function.arguments), null, 2)}</pre>
          </details>)}
        </div>)}
      </div>
    </details>
  </div>;
}

/** A modal export session keeps the reviewed evidence in this component only. */
export function TrainingExport({ scope, close }: { scope: Scope; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const operation = useRef<AbortController | null>(null);
  const [target, setTarget] = useState(scope.selected?.length ? "selected" : "all");
  const [source, setSource] = useState<Source>({ kind: "all", id: "" });
  const [permission, setPermission] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [filters, setFilters] = useState(initial);
  const [context, setContext] = useState("");
  const [validation, setValidation] = useState(false);
  const [removed, setRemoved] = useState(new Set<string>());
  const [confirmed, setConfirmed] = useState(false);
  useEffect(() => {
    const current = dialog.current!;
    current.showModal();
    return () => {
      operation.current?.abort();
      current.close();
    };
  }, []);
  const ids = target === "selected" ? scope.selected : target === "page" ? scope.page : undefined;
  const selection = useMemo(() => selectExamples(snapshot?.attempts ?? [], filters), [snapshot, filters]);
  const rows = partition(selection.examples.filter((row) => !removed.has(row.sources[0].trial)), validation);
  const issues = [...snapshot?.issues ?? [], ...selection.issues];
  const families = new Set(rows.map((r) => r.sources[0].family));
  const hasValidation = rows.some((r) => r.split === "validation");
  const dpo = filters.format === "DPO";
  const dataSize = new Blob([jsonl(rows)]).size;
  const sizes = rows.flatMap((row) => row.sources.map((a) => Math.ceil(JSON.stringify(a.messages).length / 4)));
  const over = sizes.filter((size) => Number(context) > 0 && size > Number(context)).length;
  const filtered = selection.issues.length;
  const excluded = (snapshot?.trials ?? 0) - (snapshot?.attempts.length ?? 0);

  /** Changing a filter requires a new review, while removals stay in effect. */
  function update(change: Partial<Filters>) {
    setFilters({ ...filters, ...change });
    setConfirmed(false);
  }

  /** A new scope discards the old preview and its approval. */
  function reset() {
    setSnapshot(undefined);
    setPermission(false);
    setValidation(false);
    setRemoved(new Set());
    setFilters({ ...initial, format: filters.format });
    setError("");
    setConfirmed(false);
  }

  /** Load once on request and keep source selection fixed until the user goes back. */
  async function preview() {
    const controller = new AbortController();
    operation.current = controller;
    setError("");
    setBusy("Reading graded attempts…");
    try {
      const result = await loadExport(scope, ids, source, controller.signal, (count) => {
        setBusy(`Checked ${count} graded ${count === 1 ? "trial" : "trials"}…`);
      });
      if (!controller.signal.aborted) setSnapshot(result);
    } catch {
      setError("Could not load this selection. Check source access, the ID and whether grades have settled.");
    } finally {
      setBusy("");
    }
  }

  /** Verify all exported sources immediately before creating the local file. */
  async function download(kind: "train" | "validation" | "manifest") {
    const controller = new AbortController();
    operation.current = controller;
    setBusy("Checking access and grades…");
    const selected = rows.filter((r) => kind === "manifest" || r.split === kind);
    try {
      if (!await verifyExport(scope, selected.flatMap((r) => r.sources), source, controller.signal)) {
        throw new Error("Stale selection");
      }
      controller.signal.throwIfAborted();
      const name = scope.name.replace(/[^a-z0-9._-]+/gi, "-") + "-" + filters.format;
      if (kind === "manifest") {
        const lines = new Map<string, number>();
        const entries = selected.map(({ split, sources }) => ({
          split, line: lines.set(split, (lines.get(split) ?? 0) + 1).get(split), family: sources[0].family,
          trials: sources.map(({ trial, task, digest, job, model, harness, judge, reward }) => ({
            trial, task, digest, job, model, harness, judge, reward,
          })),
        }));
        saveBlob(name + "-manifest.json", new Blob([JSON.stringify({
          benchmark: scope.id, target, source, filters, validation: hasValidation, entries,
        }, null, 2)], { type: "application/json" }));
      } else {
        saveBlob(name + (hasValidation ? "-" + kind : "") + ".jsonl",
          new Blob([jsonl(selected)], { type: "application/x-ndjson" }));
      }
    } catch {
      reset();
      setError("Could not verify the reviewed files, grades or permissions. Preview again.");
    } finally {
      setBusy("");
    }
  }

  return <dialog ref={dialog} aria-labelledby="training-title" onCancel={close}
    className="fixed inset-y-0 right-0 left-auto m-0 h-dvh max-h-dvh w-full max-w-3xl overflow-auto border-l border-border bg-panel text-sm text-text shadow-2xl backdrop:bg-black/60">
    <header className="sticky top-0 z-10 flex items-center justify-between gap-3 border-b border-border bg-panel p-5">
      <div className="min-w-0"><p className="truncate text-xs text-muted">{scope.name}</p>
        <h2 className="text-lg font-semibold" id="training-title">Export training data</h2></div>
      <Button onClick={close}>Close</Button>
    </header>
    <fieldset disabled={!!busy} className="min-w-0 space-y-5 p-5">
      <div className="flex flex-wrap items-center gap-2">
        {(["SFT", "DPO"] as const).map((format) => <Button key={format} aria-pressed={format === filters.format}
          variant={format === filters.format ? "primary" : "default"} onClick={() => update({ format })}>{format}</Button>)}
        <span className="text-muted">{dpo ? "One preference pair per line" : "One demonstration per line"} · Chat JSONL</span>
      </div>
      {!snapshot ? <>
        <div className={grid}>
          <label>Tasks<select className={field} value={target} onChange={(e) => setTarget(e.target.value)}>
            <option value="all">Entire benchmark ({scope.total})</option>
            {!!scope.page?.length && <option value="page">Current page ({scope.page.length})</option>}
            {!!scope.selected?.length && <option value="selected">Selected ({scope.selected.length})</option>}
          </select></label>
          <label>Source<select className={field} value={source.kind} onChange={(e) => setSource({ kind: e.target.value as Source["kind"], id: "" })}>
            <option value="all">All my graded runs</option><option value="campaign">Campaign</option><option value="group">Run group</option>
          </select></label>
          {source.kind !== "all" && <label>Source UUID<input className={field} value={source.id}
            onChange={(e) => setSource({ ...source, id: e.target.value.trim() })} /></label>}
        </div>
        <p className="text-muted">Only your runs on the reviewed travel planning and CSV line count versions are eligible. Select training tasks only. Keep held-out work out of this selection.</p>
        <label className="flex items-start gap-2"><input type="checkbox" checked={permission} onChange={(e) => setPermission(e.target.checked)} />
          I have permission to reuse this data and have excluded held-out tasks.</label>
        <Button variant="primary" disabled={!permission || (source.kind !== "all" && !source.id)} onClick={preview}>Preview dataset</Button>
      </> : <>
        <div className="flex items-center justify-between">
          <span>{snapshot.tasks} {snapshot.tasks === 1 ? "task" : "tasks"} · {snapshot.trials} source trials · {snapshot.attempts.length} readable</span>
          <Button onClick={reset}>Change source</Button>
        </div>
        <div className={grid}>
          {(["model", "harness"] as const).map((key) => <label key={key}>{key === "model" ? "Model" : "Harness"}
            <select className={field} value={filters[key]} onChange={(e) => update({ [key]: e.target.value })}>
              <option value="">All</option>
              {[...new Set(snapshot.attempts.map((row) => row[key]))].sort().map((name) => <option key={name}>{name}</option>)}
            </select></label>)}
          <label>Minimum {dpo ? "chosen " : ""}reward<input className={field} type="number" step="any"
            value={filters.minimum} onChange={(e) => update({ minimum: Number(e.target.value) })} /></label>
          <label>Selection<select className={field} value={filters.all ? "all" : "best"} onChange={(e) => update({ all: e.target.value === "all" })}>
            <option value="best">Best per task</option><option value="all">All qualifying {dpo ? "pairs" : "attempts"}</option>
          </select></label>
        </div>
        <div className="rounded border border-border bg-elev p-3">
          <h3 className="font-semibold">Dataset quality</h3>
          <p>{rows.length} {dpo ? "pair" : "demonstration"}{rows.length === 1 ? "" : "s"} · {dataSize.toLocaleString()} bytes · {snapshot.tasks - new Set(rows.map((r) => r.sources[0].task)).size} tasks without records</p>
          <p>{excluded} unreadable or invalid · {filtered} filtered out · {sizes.length} trials in file · {snapshot.attempts.length - filtered - sizes.length} removed</p>
          <p className="text-xs text-muted">Duplicate removal and credential masking on. About {sizes.reduce((a, b) => a + b, 0).toLocaleString()} tokens at four characters per token, counting both DPO branches. Exact token count unavailable.</p>
          <label>Target context in tokens (optional)<input type="number" min="1" step="1" className={field}
            value={context} onChange={(e) => setContext(e.target.value)} /></label>
          {over > 0 && <p className="text-warn">{over} conversation{over === 1 ? "" : "s"} may exceed this context. Review or remove them. Nothing is truncated.</p>}
        </div>
        <details><summary className="cursor-pointer text-accent">Review excluded ({issues.length} issues)</summary>
          <div className="max-h-64 overflow-auto">
            {[...new Set(issues.map((item) => item.reason))].map((reason) => {
              const group = issues.filter((item) => item.reason === reason);
              return <details key={reason}><summary className="cursor-pointer text-warn">{reason} ({group.length})</summary>
                {group.map((item, i) => <div key={i} className="break-words">{item.task} {item.trial && <a className="text-accent" href={"/trials/" + item.trial}>{item.trial}</a>}</div>)}
              </details>;
            })}
          </div>
        </details>
        {!!removed.size && <Button onClick={() => { setRemoved(new Set()); setConfirmed(false); }}>Restore removed ({removed.size})</Button>}
        {!rows.length && <p className={warning}>No qualifying records. Review exclusions, adjust filters or change the selection.</p>}
        {rows.map(({ sources, data, split }) => <article key={sources[0].trial} className="space-y-2 border-t border-border pt-3">
          <div className="flex items-center justify-between gap-2"><h3 className="break-all font-semibold">{sources[0].name} · {split}</h3>
            <Button size="sm" onClick={() => { setRemoved(new Set(removed).add(sources[0].trial)); setConfirmed(false); }}>Remove</Button>
          </div>
          {"prompt" in data && <details><summary className="cursor-pointer text-accent">Shared prompt</summary>
            <pre className="max-h-48 overflow-auto whitespace-pre-wrap">{data.prompt.map((m) => m.content).join("\n")}</pre></details>}
          <div className={grid}>{sources.map((row, i) => <Evidence key={row.trial} row={row} label={i ? "Rejected" : dpo ? "Chosen" : "Successful"} />)}</div>
          <details><summary className="cursor-pointer text-accent">Preview exact JSONL record</summary>
            <pre className="max-h-72 overflow-auto text-xs whitespace-pre-wrap break-all">{JSON.stringify(data)}</pre></details>
        </article>)}
        {rows.length > 0 && <>
          <p className={warning}>Review all {rows.length} records for private text and tool arguments. {dpo && "Confirm each preference beyond its grade. "} Original tool definitions are unavailable. Check your target template before training.</p>
          <label className="block"><input type="checkbox" disabled={families.size < 2} checked={hasValidation} onChange={(e) => {
            setValidation(e.target.checked); setConfirmed(false);
          }} /> Separate validation families {families.size < 2 ? "(needs two or more families)" : "(about 20%)"}</label>
          <label className="block"><input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} /> I reviewed the included records{dpo ? " and preference labels" : ""}.</label>
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" disabled={!confirmed} onClick={() => download("train")}>Download {hasValidation ? "train " : ""}JSONL</Button>
            {hasValidation && <Button disabled={!confirmed} onClick={() => download("validation")}>Download validation JSONL</Button>}
            <Button disabled={!confirmed} onClick={() => download("manifest")}>Download manifest</Button>
          </div>
        </>}
      </>}
      {busy && <p role="status" className="text-accent">{busy}</p>}
      {error && <p role="alert" className="text-err">{error}</p>}
    </fieldset>
  </dialog>;
}
