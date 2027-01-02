"use client";

import { useQuery } from "@tanstack/react-query";
import { type DragEvent, type ReactNode, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  scopeEvalPlan, updateEvalPlan,
  type EvalPlanDetail, type EvalPlanUpdateInput, type ScopeEvalPlanInput,
} from "@/data/eval-planner-client";
import { cn } from "@/lib/utils";

import { catalogQuery } from "./eval-planner-catalog";
import {
  countEdits, graphWith, hasUnapplied, leftOut, noEdits, savedApp, savedScope, scopeOptions, scopeReducer, scopeRequest,
  type NodeChoice, type ScopeAction, type ScopeEdits, type ScopeItem, type ScopeNode,
} from "./eval-planner-scope-input";
import {
  failureMessage, newPress, outdated, plannerWriteFailure, receiptFor, uncertain, UnexpectedVersionError, type DraftWrites,
} from "./eval-planner-writes";

/** A drag carries this type alone, and its value only names a drag this page started. */
const DRAG_TYPE = "application/x-ge-eval-planner-scope";

/** The exact request a retry sends again. */
type Replay = { update: EvalPlanUpdateInput } | { scope: ScopeEvalPlanInput };
type DraftScope = { readonly edits: ScopeEdits; readonly failure?: { readonly error: unknown; readonly replay?: Replay } };
type Drag = { readonly nonce: string; readonly item: ScopeItem; readonly plan: string; readonly version: number };

export type EvalPlannerScope = NonNullable<ReturnType<typeof useEvalPlannerScope>>;

/** Keep each draft's unapplied scope changes across views and send them on Apply. */
export function useEvalPlannerScope({ detail, writes, reread }: {
  detail?: EvalPlanDetail | null; writes: DraftWrites; reread: (plan: string) => Promise<EvalPlanDetail | undefined>;
}) {
  const [drafts, setDrafts] = useState<ReadonlyMap<string, DraftScope>>(new Map());
  const [notice, setNotice] = useState<{ plan: string; text: string } | null>(null);
  const [dragging, setDragging] = useState(false);
  const drag = useRef<Drag | null>(null);
  if (!detail) return null;

  const { plan, version } = detail;
  const saved = savedScope(plan);
  const stored = drafts.get(plan.id);
  const edits = stored?.edits ?? noEdits(version);
  // A waiting retry sends its own request again, so checks on a new one do not apply to it.
  const replay = stored?.failure?.replay;
  const action = writes.pending.get(plan.id);
  const writing = action !== undefined && action !== "reload";

  /** Announce what the last change did to this draft. */
  function say(text: string) {
    setNotice({ plan: plan.id, text });
  }

  /** Apply one change; an edit drops the retry, but not a refusal that still needs a newer version read. */
  function change(action: ScopeAction) {
    setDrafts((old) => {
      const last = old.get(plan.id);
      const next = scopeReducer(last?.edits ?? noEdits(version), action);
      const failure = outdated(last?.failure?.error, next.version) ? last?.failure : undefined;
      const drafts = new Map(old);
      if (hasUnapplied(next)) drafts.set(plan.id, { edits: next, failure });
      else drafts.delete(plan.id);
      return drafts;
    });
  }

  /** Keep a failed write beside the edits it was made from. */
  function fail(edits: ScopeEdits, error: unknown, replay: Replay) {
    setDrafts((old) => new Map(old).set(plan.id, { edits, failure: { error, replay: uncertain(error) ? replay : undefined } }));
    writes.refresh(plan.id);
  }

  /** Forget this draft's unapplied changes. */
  function discard() {
    setDrafts((old) => {
      const next = new Map(old);
      next.delete(plan.id);
      return next;
    });
    say("");
  }

  /** Put one item in scope, whether it was dropped or added by button. */
  function add(item: ScopeItem) {
    if (writes.pending.has(plan.id)) return;
    say(`${item.label} added.`);
    if (item.kind === "app") {
      const match = savedApp(saved.nodes, item.catalogId, edits);
      if (match?.choice) {
        change({ type: "choose", nodeId: match.node.id, choice: match.choice });
      } else if (match || edits.apps.some((app) => app.catalogId === item.catalogId)) {
        say(`${item.label} is already in this draft.`);
      } else change({ type: "add", item: { ...item, nodeId: `manual-${crypto.randomUUID()}` } });
    } else if (item.kind === "session" && item.sessionId === saved.session?.id) {
      change({ type: "set", fields: { session: undefined } });
      say(`${item.label} is already in this draft.`);
    } else change({ type: "add", item });
  }

  /** Save new components first, then scope the version that save returned. */
  async function apply() {
    if (!writes.claim(plan.id, "scope")) return;
    say("");
    let current = edits;
    let base = edits.version;
    try {
      const graph = !replay && edits.apps.length > 0 ? graphWith(plan, edits.apps) : undefined;
      if (graph === null) return;
      const update = replay && "update" in replay ? replay.update : graph && { ...newPress(base), graph };
      if (update && !(replay && "scope" in replay)) {
        try {
          const receipt = receiptFor(plan.id, await updateEvalPlan(plan.id, update));
          const nodes = new Set(savedScope(receipt.plan).nodes.map((node) => node.id));
          if (receipt.version !== update.expected_version + 1 || !edits.apps.every((app) => nodes.has(app.nodeId))) {
            throw new UnexpectedVersionError(receipt.version);
          }
          writes.install(receipt);
          base = receipt.version;
          current = scopeReducer(edits, { type: "rebase", plan: receipt.plan, version: base });
          setDrafts((old) => new Map(old).set(plan.id, { edits: current }));
        } catch (error) {
          fail(edits, error, { update });
          return;
        }
      }
      const scope = replay && "scope" in replay ? replay.scope : scopeRequest(current, base, saved.goal);
      try {
        writes.install(receiptFor(plan.id, await scopeEvalPlan(plan.id, scope)));
        discard();
        say("Scope applied.");
      } catch (error) {
        fail(current, error, { scope });
      }
    } finally {
      writes.release(plan.id);
    }
  }

  /** Carry the changes onto the latest version so the owner can review them there. */
  async function reload() {
    const latest = await reread(plan.id);
    if (latest) change({ type: "rebase", plan: latest.plan, version: latest.version });
  }

  /** The drag this page started, while the draft it was started on is still the one shown. */
  function live(): Drag | null {
    const current = drag.current;
    return current?.plan === plan.id && current.version === version && action === undefined ? current : null;
  }

  return {
    saved, edits, dragging,
    notice: notice?.plan === plan.id ? notice.text : "",
    busy: action !== undefined,
    writing,
    applying: action === "scope",
    changes: countEdits(edits),
    unapplied: hasUnapplied(edits),
    stale: !writing && !replay && (edits.version !== version || outdated(stored?.failure?.error, edits.version)),
    blocked: !replay && edits.apps.length > 0 && graphWith(plan, edits.apps) === null,
    failure: stored?.failure,
    add, apply, reload, discard,
    /** Change the scope by hand, which ends what the tray last announced. */
    change(action: ScopeAction) {
      say("");
      change(action);
    },
    /** Start a drag that only this page can finish. */
    startDrag(event: DragEvent, item: ScopeItem): string {
      const nonce = crypto.randomUUID();
      event.dataTransfer.setData(DRAG_TYPE, nonce);
      event.dataTransfer.effectAllowed = "copy";
      drag.current = { nonce, item, plan: plan.id, version };
      setDragging(true);
      return nonce;
    },
    /** End one drag, or whichever is open. */
    endDrag(nonce?: string) {
      if (nonce !== undefined && drag.current?.nonce !== nonce) return;
      drag.current = null;
      setDragging(false);
    },
    /** Whether the pointer carries this page's own drag and nothing else. */
    accepts(event: DragEvent): boolean {
      const { types } = event.dataTransfer;
      return live() !== null && types.length === 1 && types[0] === DRAG_TYPE;
    },
    /** Add the dragged item when its value still names the open drag. */
    drop(event: DragEvent) {
      const current = live();
      if (current && event.dataTransfer.getData(DRAG_TYPE) === current.nonce) add(current.item);
      drag.current = null;
      setDragging(false);
    },
  };
}

/** A drag handle and the button that does the same thing. */
export function ScopeSource({ scope, item, action }: { scope: EvalPlannerScope; item: ScopeItem; action: string }) {
  const nonce = useRef<string | undefined>(undefined);
  const { endDrag } = scope;
  const end = useRef(endDrag);
  useEffect(() => { end.current = endDrag; });
  // A row that leaves the page sends no dragend.
  useEffect(() => () => { if (nonce.current) end.current(nonce.current); }, []);
  return (
    <span className="inline-flex items-center gap-2">
      <span aria-hidden="true" title={`Drag ${item.label} to scope`} draggable={!scope.busy}
        onDragStart={(event) => { nonce.current = scope.startDrag(event, item); }} onDragEnd={() => scope.endDrag()}
        className={cn("select-none text-[13px] leading-none text-muted", scope.busy ? "cursor-not-allowed opacity-40" : "cursor-grab active:cursor-grabbing")}>
        ⠿
      </span>
      <Button type="button" variant="secondary" size="sm" disabled={scope.busy} aria-label={`${action} ${item.label}`}
        onClick={() => scope.add(item)}>{action}</Button>
    </span>
  );
}

/** Show a failed write with the recovery that keeps the owner's edits. */
export function WriteFailure({ error, text, onReload }: { error: unknown; text?: string; onReload: () => void }) {
  const { message, recovery } = plannerWriteFailure(error);
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Failure text={text ?? message} />
      {recovery === "reload" && <Button type="button" variant="secondary" onClick={onReload}>Reload latest</Button>}
    </div>
  );
}

const CHOICES: readonly (readonly [NodeChoice, string])[] = [
  ["in_scope", "In scope"], ["out_of_scope", "Out of scope"], ["off", "Off"], ["simplified", "Simplified"], ["extended", "Extended"],
];
const CHOICE_LABELS = new Map<string, string>(CHOICES);

/** One unapplied change with the button that takes it back. */
function Staged({ kind, label, undo, onUndo }: { kind: string; label: string; undo?: string; onUndo: () => void }) {
  return (
    <li className="flex min-w-0 items-center gap-2 rounded-lg bg-elev px-2 py-1 text-sm">
      <Chip tone="accent">{kind}</Chip>
      <span className="min-w-0 break-words">{label}</span>
      <Button type="button" variant="ghost" size="sm" aria-label={`${undo ?? "Remove"} ${label}`} onClick={onUndo}>{undo ?? "Remove"}</Button>
    </li>
  );
}

/** The drop target and unapplied changes, shown above every view that can add to scope. */
export function ScopeTray({ scope }: { scope: EvalPlannerScope }) {
  const tray = useRef<HTMLElement>(null);
  const { edits, saved, failure, change } = scope;
  const replay = failure?.replay !== undefined;
  const ready = replay || (!scope.stale && !scope.blocked && scope.unapplied);

  /** Keep the keyboard in the tray after its focused button goes away. */
  function undo(action: ScopeAction) {
    change(action);
    tray.current?.focus();
  }

  const items: ReactNode[] = edits.apps.map((app) => (
    <Staged key={app.nodeId} kind="App" label={app.label} onUndo={() => undo({ type: "removeApp", nodeId: app.nodeId })} />
  ));
  if (edits.session) {
    const replaces = saved.session ? `Replaces ${saved.session.title || saved.session.id}` : "Session";
    items.push(<Staged key="session" kind={replaces} label={edits.session.label} onUndo={() => undo({ type: "set", fields: { session: undefined } })} />);
  } else if (saved.session) {
    const label = saved.session.title || saved.session.id;
    const removed = edits.session === null;
    items.push(
      <Staged key="session" kind={removed ? "Session removed" : "Saved session"} label={label} undo={removed ? "Restore" : undefined}
        onUndo={() => undo({ type: "set", fields: { session: removed ? undefined : null } })} />,
    );
  }
  for (const [label, edited, fields] of [
    ["Goal", edits.goal, { goal: undefined }],
    ["Situation", edits.preset ?? edits.infer, { preset: undefined, infer: undefined }],
    ["Custom tracks", edits.capabilities, { capabilities: undefined }],
    ["Separate migration database", edits.separateDb, { separateDb: undefined }],
    ["Reset pinned components", edits.resetLocks, { resetLocks: undefined }],
  ] as const) {
    if (edited !== undefined) items.push(<Staged key={label} kind="Changed" label={label} undo="Undo" onUndo={() => undo({ type: "set", fields })} />);
  }
  const nodes = [...edits.apps.map((app) => ({ id: app.nodeId, label: app.label })), ...saved.nodes];
  for (const node of nodes) {
    const choice = edits.choices.get(node.id);
    if (choice) {
      items.push(
        <Staged key={`choice-${node.id}`} kind={CHOICE_LABELS.get(choice) ?? choice} label={node.label} undo="Undo"
          onUndo={() => undo({ type: "choose", nodeId: node.id })} />,
      );
    }
  }

  let failed: string | undefined;
  if (failure?.error instanceof DatasetRequestError && failure.error.status === 404 && edits.session) {
    failed = "This session or its workflow is no longer available. Choose another session.";
  }
  let status = scope.notice;
  if (scope.applying) status = edits.apps.length > 0 ? "Saving components…" : "Applying scope…";

  return (
    <section ref={tray} aria-label="Add to scope" tabIndex={-1}
      onDragOver={(event) => {
        if (!scope.accepts(event)) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "copy";
      }}
      onDrop={(event) => {
        if (!scope.accepts(event)) return;
        event.preventDefault();
        scope.drop(event);
      }}
      className={cn("surface-card sticky top-0 z-10 grid min-w-0 gap-2 p-3", scope.dragging && "border-dashed border-accent")}>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <h2 className="text-sm font-semibold">Add to scope</h2>
        {scope.changes > 0 && <Chip tone="accent" className="tabular-nums">{scope.changes} unapplied</Chip>}
        <span role="status" className="min-w-0 flex-1 break-words text-sm text-muted">{status}</span>
        {scope.unapplied && <Button type="button" variant="ghost" disabled={scope.busy} onClick={scope.discard}>Discard</Button>}
        <Button type="button" variant={ready ? "primary" : "secondary"} disabled={scope.busy || !ready} onClick={() => void scope.apply()}>
          {replay ? "Retry" : "Apply scope"}
        </Button>
      </div>
      {items.length > 0 ? (
        <fieldset disabled={scope.busy} className="min-w-0">
          <ul aria-label="Scope changes" className="flex max-h-32 min-w-0 flex-wrap gap-2 overflow-y-auto">{items}</ul>
        </fieldset>
      ) : <p className="text-sm text-muted">Add apps in App Library, sessions in Traces and components in Plan.</p>}
      {edits.scopeDue && !scope.writing && <p className="text-sm text-warn">Components saved. Scope still needs applying.</p>}
      {scope.blocked && <p className="text-sm text-err">A saved component has no usable ID, so apps cannot be added to this draft.</p>}
      {failure && !scope.writing && <WriteFailure error={failure.error} text={failed} onReload={() => void scope.reload()} />}
      {scope.stale && !(failure && plannerWriteFailure(failure.error).recovery === "reload") && (
        <div className="flex flex-wrap items-center gap-2 text-sm text-warn">
          <span>This draft has a newer version than your changes.</span>
          <Button type="button" variant="secondary" onClick={() => void scope.reload()}>Reload latest</Button>
        </div>
      )}
    </section>
  );
}

const DERIVED_PRESETS = new Map([["custom", "Custom tracks"], ["trace_or_goal", "From goal and session"]]);

/** Choose components, goal and situation for the next Apply scope. */
export function ScopeEditor({ userId, scope }: { userId: string; scope: EvalPlannerScope }) {
  const catalog = useQuery(catalogQuery(userId));
  const { presets, tracks } = scopeOptions(catalog.data);
  const { edits, saved, change } = scope;
  const goal = edits.goal ?? saved.goal;
  const chosen = presets.find((preset) => preset.id === edits.preset);
  const separateDb = chosen?.separate_migration_db ?? saved.separateDb;
  // A saved session keeps no text to read, so only the goal or a new session lets the service infer tracks.
  const infers = (edits.goal !== undefined || edits.session !== undefined) && (goal.trim() !== "" || !!edits.session);
  const canInfer = !infers && goal.trim() !== "";
  const current = presets.find((preset) => preset.id === saved.preset)?.title ?? DERIVED_PRESETS.get(saved.preset) ?? saved.preset;
  let keep = current ? `Keep current (${current})` : "Keep current";
  // Offered only while `infers` is false, so no goal is left either: the service then replaces inferred tracks with its default.
  if (edits.session === null && saved.preset === "trace_or_goal") {
    keep = `Reset to ${presets.find((preset) => preset.id === "smart_default")?.title ?? "default"}`;
  }
  let picked: string = edits.preset ?? "";
  if (edits.capabilities) picked = "custom";
  else if (canInfer && edits.infer) picked = "infer";
  const staged: ScopeNode[] = edits.apps.map((app) => (
    { id: app.nodeId, label: app.label, kind: "mcp_server", repo: "", fidelity: "extended", appId: app.catalogId }
  ));
  const nodes = [...staged, ...saved.nodes];

  /** Choose a preset, custom tracks, inference or none of them; the service takes one. */
  function situation(value: string) {
    change({ type: "set", fields: {
      preset: presets.find((preset) => preset.id === value)?.id,
      capabilities: value === "custom" ? chosen?.capabilities ?? saved.capabilities : undefined,
      infer: value === "infer" || undefined,
    } });
  }

  return (
    <section aria-label="Scope" className="surface-card min-w-0 p-5">
      <fieldset disabled={scope.busy} className="grid min-w-0 gap-4">
        <div className="grid max-w-4xl gap-3">
          {catalog.isError && <Failure text={failureMessage(catalog.error)} onRetry={() => void catalog.refetch()} />}
          <label className="grid gap-1 text-sm">Goal
            <textarea className="input min-h-20 w-full text-sm" value={goal}
              onChange={({ target: { value } }) => change({ type: "set", fields: { goal: value === saved.goal ? undefined : value, infer: undefined } })} />
          </label>
          <label className="grid gap-1 text-sm">Situation
            <select className="input max-w-full text-sm" value={picked}
              onChange={(event) => situation(event.target.value)}>
              <option value="">{infers ? "Infer from goal and session" : keep}</option>
              {canInfer && <option value="infer">Infer from goal and session</option>}
              {presets.map((preset) => <option key={preset.id} value={preset.id}>{preset.title}</option>)}
              {tracks.length > 0 && <option value="custom">Custom tracks</option>}
            </select>
          </label>
          {edits.capabilities && (
            <div role="group" aria-label="Tracks" className="flex flex-wrap gap-x-4 gap-y-2">
              {tracks.map((track) => (
                <label key={track.id} className="flex items-center gap-2 text-sm">
                  <input type="checkbox" checked={edits.capabilities!.includes(track.id)} onChange={(event) => change({ type: "set", fields: {
                    capabilities: event.target.checked ? [...edits.capabilities!, track.id] : edits.capabilities!.filter((id) => id !== track.id),
                  } })} />
                  {track.title}
                </label>
              ))}
            </div>
          )}
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={edits.separateDb ?? separateDb}
              onChange={({ target: { checked } }) => change({ type: "set", fields: { separateDb: checked === separateDb ? undefined : checked } })} />
            Separate migration database
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={edits.resetLocks ?? false}
              onChange={(event) => change({ type: "set", fields: { resetLocks: event.target.checked || undefined } })} />
            Reset pinned components
          </label>
        </div>
        <div className="grid min-w-0 gap-2">
          <h3 className="text-sm font-semibold">Components</h3>
          {nodes.length === 0 ? <p className="text-sm text-muted">No components in this draft.</p> : (
            <ul aria-label="Components" className="max-h-[28rem] min-w-0 divide-y divide-border-soft overflow-y-auto">
              {nodes.map((node) => <ComponentRow key={node.id} node={node} scope={scope} />)}
            </ul>
          )}
        </div>
      </fieldset>
    </section>
  );
}

/** One component with its saved state in chips, so the choice to apply shows beside what it replaces. */
function ComponentRow({ node, scope }: { node: ScopeNode; scope: EvalPlannerScope }) {
  const note = node.kind === "human_note";
  const off = node.fidelity === "off";
  return (
    <li className="flex min-w-0 flex-wrap items-center gap-2 py-2">
      <div className="grid min-w-0 flex-1 basis-56">
        <span className="break-words text-sm">{node.label}</span>
        <span className="break-all font-mono text-xs text-muted">{[node.repo, node.kind].filter(Boolean).join(" · ")}</span>
      </div>
      <Chip tone={off ? "neutral" : "accent"}>{off ? "Out of scope" : "In scope"}</Chip>
      {!off && <Chip tone="neutral">{CHOICE_LABELS.get(node.fidelity) ?? node.fidelity}</Chip>}
      {!note && leftOut(node, scope.edits) && (
        <ScopeSource scope={scope} action="Add" item={{ kind: "node", nodeId: node.id, label: node.label }} />
      )}
      {!note && (
        <select aria-label={`Scope for ${node.label}`} className="input text-sm" value={scope.edits.choices.get(node.id) ?? ""}
          onChange={(event) => scope.change({
            type: "choose", nodeId: node.id, choice: CHOICES.find(([value]) => value === event.target.value)?.[0],
          })}>
          <option value="">No change</option>
          {CHOICES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      )}
    </li>
  );
}
