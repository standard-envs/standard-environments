"use client";

import { type ReactNode, useRef, useState } from "react";

import { Failure } from "@/components/workflow-refinement";
import type { EddBoard, EddBoardUpdateInput } from "@/data/edd-client";

import { asRecord, DEFAULT_PATH_RESULT, eddErrorMessage, type EddModelRoadmap, resolveRawEdgeIds } from "./edd-types";

/** Edits by record id, holding only changed fields. `null` deletes; a patch with its own `id` adds a record. */
export type EddEdits = Record<string, Record<string, unknown> | null>;

/** Partial architecture edits, keeping nested `model_roadmap` changes separate from untouched fields. */
export interface EddArchitecturePatch {
  template_id?: string; template_name?: string; agent_pattern?: string; framework?: string;
  template_repo?: string; delegated_harness?: string; persistence_strategy?: string; delegation_pattern?: string;
  model_roadmap?: Partial<EddModelRoadmap>;
}

/** The Log Iteration form's fields, kept as typed. */
export interface EddLogDraft {
  phase: string; model_used: string; summary: string; what_broke: string; fix_plan: string;
  linked_eval_id: string; linked_session_id: string; linked_state_pack_id: string;
  path_results: Record<string, string>;
}

/** What the last save of one part of a board is doing or answered. */
export interface EddSaveStatus { busy?: boolean; error?: string; saved?: boolean }

type EddPart = "nodes" | "board" | "paths" | "log" | "architecture";

/** One board's unsaved work, with a save status for each part. */
export interface EddDraft {
  nodes: EddEdits; edges: EddEdits; paths: EddEdits; architecture: EddArchitecturePatch | null;
  log: EddLogDraft; status: Record<EddPart, EddSaveStatus>;
  savedLog?: EddLogDraft;
}

const EMPTY_DRAFT: EddDraft = {
  nodes: {}, edges: {}, paths: {}, architecture: null,
  log: {
    phase: "run_eval", model_used: "", summary: "", what_broke: "", fix_plan: "",
    linked_eval_id: "", linked_session_id: "", linked_state_pack_id: "", path_results: {},
  },
  status: { nodes: {}, board: {}, paths: {}, log: {}, architecture: {} },
};

/** Whether the board has unsaved architecture blueprint or model roadmap edits. */
export function archDraftIsDirty(draft: EddDraft): boolean {
  if (!draft.architecture) return false;
  const { model_roadmap, ...fields } = draft.architecture;
  return Object.keys(fields).length > 0 || Boolean(model_roadmap && Object.keys(model_roadmap).length > 0);
}

/** Compare the iteration form's displayed values to its last saved or initial values. */
export function logDraftIsDirty(draft: EddDraft): boolean {
  const saved = draft.savedLog ?? EMPTY_DRAFT.log;
  if (draft.log === saved) return false;
  const { path_results: outcomes, ...values } = draft.log;
  const { path_results: savedOutcomes, ...savedValues } = saved;
  const paths = new Set([...Object.keys(outcomes), ...Object.keys(savedOutcomes)]);
  return Object.entries(values).some(([field, value]) => value !== savedValues[field as keyof typeof savedValues])
    || Array.from(paths).some((id) => (outcomes[id] ?? DEFAULT_PATH_RESULT) !== (savedOutcomes[id] ?? DEFAULT_PATH_RESULT));
}

/** Lay *edits* over the raw records, leaving every record without an edit exactly as it arrived. */
function applyEdits(raw: unknown, edits: EddEdits): unknown[] {
  const present = new Set<unknown>();
  const kept = (Array.isArray(raw) ? raw : []).flatMap((entry: unknown) => {
    const record = asRecord(entry);
    if (typeof record?.id !== "string" || !Object.hasOwn(edits, record.id)) {
      present.add(record?.id);
      return [entry];
    }
    present.add(record.id);
    const edit = edits[record.id];
    return edit ? [{ ...record, ...edit }] : [];
  });
  return [...kept, ...Object.values(edits).filter((edit) => edit && typeof edit.id === "string" && !present.has(edit.id))];
}

/** Lay *edits* over raw graph edges using the same unique fallback identity as `boardEdges`. */
function applyEdgeEdits(raw: unknown, edits: EddEdits): unknown[] {
  const entries = Array.isArray(raw) ? raw : [];
  const ids = resolveRawEdgeIds(entries);
  const present = new Set<string>();
  const kept = entries.flatMap((entry: unknown, i: number) => {
    const id = ids[i];
    const record = asRecord(entry);
    if (!id || !record) return [entry];
    present.add(id);
    if (!Object.hasOwn(edits, id)) {
      return [id !== record.id ? { ...record, id } : entry];
    }
    const edit = edits[id];
    return edit ? [{ ...record, id, ...edit }] : [];
  });
  return [
    ...kept,
    ...Object.values(edits).filter((edit) => edit && typeof edit.id === "string" && !present.has(edit.id)),
  ];
}

/** Drop or clean edge drafts that reference unsaved nodes being discarded from *nodeEdits*. */
function pruneEdgeDraftsForDiscardedAddedNodes(edgeEdits: EddEdits, nodeEdits: EddEdits): EddEdits {
  const addedNodeIds = new Set(
    Object.values(nodeEdits).flatMap((edit) => (edit && typeof edit.id === "string" ? [edit.id] : [])),
  );
  if (addedNodeIds.size === 0) return edgeEdits;
  const nextEdges: EddEdits = {};
  let changed = false;
  for (const [edgeId, edgeEdit] of Object.entries(edgeEdits)) {
    if (!edgeEdit) {
      nextEdges[edgeId] = edgeEdit;
      continue;
    }
    const badSource = typeof edgeEdit.source === "string" && addedNodeIds.has(edgeEdit.source);
    const badTarget = typeof edgeEdit.target === "string" && addedNodeIds.has(edgeEdit.target);
    if (!badSource && !badTarget) {
      nextEdges[edgeId] = edgeEdit;
      continue;
    }
    changed = true;
    if (typeof edgeEdit.id === "string") continue;
    const cleaned = { ...edgeEdit };
    if (badSource) delete cleaned.source;
    if (badTarget) delete cleaned.target;
    if (Object.keys(cleaned).some((key) => key !== "user_edited")) {
      nextEdges[edgeId] = cleaned;
    }
  }
  return changed ? nextEdges : edgeEdits;
}

/** Node IDs marked deleted (`null`) in *nodeEdits*. */
function deletedNodeIds(nodeEdits: EddEdits): Set<string> {
  return new Set(
    Object.entries(nodeEdits).filter(([, value]) => value === null).map(([id]) => id),
  );
}

/** Whether *nodeEdits* deletes any board node (and therefore also updates paths on save). */
export function hasDeletedNodes(nodeEdits: EddEdits): boolean {
  return Object.values(nodeEdits).some((value) => value === null);
}

/** Remove deleted node IDs from unsaved path drafts once a node-deletion save commits. */
function prunePathDraftsForDeletedNodes(pathEdits: EddEdits, deleted: ReadonlySet<string>): EddEdits {
  if (deleted.size === 0) return pathEdits;
  const nextPaths: EddEdits = {};
  let changed = false;
  for (const [pathId, pathEdit] of Object.entries(pathEdits)) {
    if (pathEdit && Array.isArray(pathEdit.involved_node_ids)) {
      const filtered = pathEdit.involved_node_ids.filter((nodeId) => !(typeof nodeId === "string" && deleted.has(nodeId)));
      if (filtered.length !== pathEdit.involved_node_ids.length) {
        nextPaths[pathId] = { ...pathEdit, involved_node_ids: filtered };
        changed = true;
        continue;
      }
    }
    nextPaths[pathId] = pathEdit;
  }
  return changed ? nextPaths : pathEdits;
}

/** Remove deleted node IDs from saved path `involved_node_ids` when any path references them. */
function prunePathsForDeletedNodes(rawPaths: unknown, deleted: ReadonlySet<string>): unknown[] | undefined {
  if (deleted.size === 0 || !Array.isArray(rawPaths)) return undefined;
  let changed = false;
  const next = rawPaths.map((entry) => {
    const record = asRecord(entry);
    if (!record || !Array.isArray(record.involved_node_ids)) return entry;
    const filtered = record.involved_node_ids.filter(
      (id) => !(typeof id === "string" && deleted.has(id)),
    );
    if (filtered.length === record.involved_node_ids.length) return entry;
    changed = true;
    return { ...record, involved_node_ids: filtered };
  });
  return changed ? next : undefined;
}

/** Drop graph edges attached to any node in *deleted*, preserving passthrough entries and unique fallback IDs. */
function pruneEdgesForDeletedNodes(edges: unknown[], deleted: ReadonlySet<string>): unknown[] {
  if (deleted.size === 0) return edges;
  const ids = resolveRawEdgeIds(edges);
  return edges.flatMap((entry, i) => {
    const id = ids[i];
    const edge = asRecord(entry);
    if (!id || !edge) return [entry];
    if (deleted.has(String(edge.source)) || deleted.has(String(edge.target))) return [];
    return [id !== edge.id ? { ...edge, id } : entry];
  });
}

/** The draft parts locked while a save of *part* with *options* is in flight. */
function lockedParts(part: EddPart, options: { locksPaths?: boolean; locksGraph?: boolean }): EddPart[] {
  const parts = new Set<EddPart>([part]);
  if (part === "board" || part === "nodes" || options.locksGraph) {
    parts.add("board");
    parts.add("nodes");
  }
  if (options.locksPaths) parts.add("paths");
  return Array.from(parts);
}

/** The board fields a Paths & Probes save sends. */
export function pathsUpdate(board: EddBoard, edits: EddEdits): EddBoardUpdateInput {
  return { paths: applyEdits(board.paths, edits) };
}

/** The board fields a Seed First save sends, cascading any pending node deletions to edges and paths. */
export function nodesUpdate(board: EddBoard, edits: EddEdits): EddBoardUpdateInput {
  const graph = asRecord(board.graph);
  const deleted = deletedNodeIds(edits);
  const nextGraph: Record<string, unknown> = { ...graph, nodes: applyEdits(graph?.nodes, edits) };
  if (deleted.size > 0 && Array.isArray(graph?.edges)) {
    nextGraph.edges = pruneEdgesForDeletedNodes(graph.edges, deleted);
  }
  const prunedPaths = prunePathsForDeletedNodes(board.paths, deleted);
  return prunedPaths ? { graph: nextGraph, paths: prunedPaths } : { graph: nextGraph };
}

/** The board fields an Architecture Board save sends, dropping edges and path refs for deleted nodes. */
export function graphUpdate(board: EddBoard, nodeEdits: EddEdits, edgeEdits: EddEdits): EddBoardUpdateInput {
  const graph = asRecord(board.graph);
  const deleted = deletedNodeIds(nodeEdits);
  const nextEdges = pruneEdgesForDeletedNodes(applyEdgeEdits(graph?.edges, edgeEdits), deleted);
  const prunedPaths = prunePathsForDeletedNodes(board.paths, deleted);
  const nextGraph = { ...graph, nodes: applyEdits(graph?.nodes, nodeEdits), edges: nextEdges };
  return prunedPaths ? { graph: nextGraph, paths: prunedPaths } : { graph: nextGraph };
}

/** The board fields an Architecture Bar save sends, preserving untouched architecture keys. */
export function architectureUpdate(board: EddBoard, patch: EddArchitecturePatch | null): EddBoardUpdateInput {
  if (!patch) return {};
  const existing = asRecord(board.architecture) ?? {};
  const { model_roadmap, ...fields } = patch;
  const nextArch: Record<string, unknown> = { ...existing, ...fields };
  if (model_roadmap) {
    nextArch.model_roadmap = { ...(asRecord(existing.model_roadmap) ?? {}), ...model_roadmap };
  }
  return { architecture: nextArch };
}

/** Unsaved work and save status for each board, outliving the view that edits it. */
export function useEddDrafts() {
  const [drafts, setDrafts] = useState<Record<string, EddDraft>>({});
  const locksRef = useRef<Record<string, Partial<Record<EddPart, number>>>>({});

  /** Change one board's draft from its latest value. */
  function change(boardId: string, next: (draft: EddDraft) => Partial<EddDraft>) {
    setDrafts((all) => {
      const draft = all[boardId] ?? EMPTY_DRAFT;
      return { ...all, [boardId]: { ...draft, ...next(draft) } };
    });
  }

  return {
    /** The board's draft, empty until something is edited. */
    draftOf: (boardId: string): EddDraft => drafts[boardId] ?? EMPTY_DRAFT,

    /** Merge *patch* into one record's edit, or mark the record deleted with `null`. */
    edit(boardId: string, part: "nodes" | "edges" | "paths", id: string, patch: Record<string, unknown> | null) {
      change(boardId, (draft) => {
        const current = draft[part][id];
        const deletingUnsaved = patch === null && current !== null && current !== undefined && typeof current.id === "string";
        const nextPart: EddEdits = { ...draft[part] };
        if (deletingUnsaved) {
          delete nextPart[id];
        } else {
          nextPart[id] = patch && { ...current, ...patch, user_edited: true };
        }
        const next: Partial<EddDraft> = {
          [part]: nextPart,
          status: {
            ...draft.status,
            ...(part === "paths" ? { paths: {} } : {}),
            ...(part === "nodes" ? { nodes: {}, board: {} } : {}),
            ...(part === "edges" ? { board: {} } : {}),
          },
        };
        if (part === "nodes" && patch === null && deletingUnsaved) {
          const nextEdges = pruneEdgeDraftsForDiscardedAddedNodes(draft.edges, { [id]: current });
          if (nextEdges !== draft.edges) next.edges = nextEdges;
        }
        return next;
      });
    },

    /** Change fields of the Log Iteration form. */
    editLog(boardId: string, patch: Partial<EddLogDraft>) {
      change(boardId, (draft) => ({ log: { ...draft.log, ...patch } }));
    },

    /** Merge *patch* into the board's unsaved architecture draft. */
    editArchitecture(boardId: string, patch: EddArchitecturePatch) {
      change(boardId, /** Apply partial architecture fields to draft. */ (draft) => {
        const current = draft.architecture ?? {};
        const { model_roadmap, ...fields } = patch;
        const nextArch: EddArchitecturePatch = { ...current, ...fields };
        if (model_roadmap) {
          nextArch.model_roadmap = { ...(current.model_roadmap ?? {}), ...model_roadmap };
        }
        return { architecture: nextArch, status: { ...draft.status, architecture: {} } };
      });
    },

    /** Drop one part's edits. */
    discard(boardId: string, part: EddPart) {
      change(boardId, (draft) => {
        if (part === "board") {
          return { nodes: {}, edges: {}, status: { ...draft.status, nodes: {}, board: {} } };
        }
        if (part === "nodes") {
          const edges = pruneEdgeDraftsForDiscardedAddedNodes(draft.edges, draft.nodes);
          return { nodes: {}, edges, status: { ...draft.status, nodes: {}, board: {} } };
        }
        if (part === "architecture") {
          return { architecture: null, status: { ...draft.status, architecture: {} } };
        }
        return {
          [part]: part === "log" ? (draft.savedLog ?? EMPTY_DRAFT.log) : {},
          status: { ...draft.status, [part]: {} },
        };
      });
    },

    /** Forget a deleted board's draft. */
    forget(boardId: string) {
      delete locksRef.current[boardId];
      setDrafts((all) => Object.fromEntries(Object.entries(all).filter(([id]) => id !== boardId)));
    },

    /** Run one part's save: success clears that part alone, a refusal keeps its edits. */
    async save(
      boardId: string,
      part: EddPart,
      send: () => Promise<unknown>,
      refusal: string,
      options: { locksPaths?: boolean; locksGraph?: boolean; clearsEdges?: boolean } = {},
    ) {
      const locked = lockedParts(part, options);
      const boardLocks = (locksRef.current[boardId] ??= {});
      for (const lockedPart of locked) boardLocks[lockedPart] = (boardLocks[lockedPart] ?? 0) + 1;
      change(boardId, (draft) => {
        const status = { ...draft.status };
        for (const lockedPart of locked) status[lockedPart] = { busy: true };
        return { status };
      });
      const releaseLocks = (): Partial<Record<EddPart, number>> => {
        const counts = locksRef.current[boardId] ?? {};
        for (const lockedPart of locked) {
          const nextCount = Math.max(0, (counts[lockedPart] ?? 1) - 1);
          if (nextCount > 0) counts[lockedPart] = nextCount;
          else delete counts[lockedPart];
        }
        if (Object.keys(counts).length === 0) delete locksRef.current[boardId];
        return { ...counts };
      };
      const finishStatus = (
        current: Record<EddPart, EddSaveStatus>,
        outcome: EddSaveStatus,
        remaining: Partial<Record<EddPart, number>>,
      ): Record<EddPart, EddSaveStatus> => {
        const next = { ...current };
        for (const lockedPart of locked) {
          const stillBusy = (remaining[lockedPart] ?? 0) > 0;
          if (lockedPart === part) {
            next[lockedPart] = stillBusy ? { ...outcome, busy: true } : outcome;
          } else if (stillBusy) {
            next[lockedPart] = { ...current[lockedPart], busy: true };
          } else {
            const prev = current[lockedPart];
            next[lockedPart] = {
              ...(prev.error !== undefined ? { error: prev.error } : {}),
              ...(prev.saved !== undefined ? { saved: prev.saved } : {}),
            };
          }
        }
        return next;
      };
      try {
        await send();
        const remaining = releaseLocks();
        // Clearing the whole part drops nothing newer: every control that edits it is disabled while it is busy.
        change(boardId, (draft) => {
          const status = finishStatus(draft.status, { saved: true }, remaining);
          if (part === "board") {
            const paths = prunePathDraftsForDeletedNodes(draft.paths, deletedNodeIds(draft.nodes));
            return { nodes: {}, edges: {}, paths, status };
          }
          if (part === "nodes") {
            const paths = prunePathDraftsForDeletedNodes(draft.paths, deletedNodeIds(draft.nodes));
            return { nodes: {}, ...(options.clearsEdges ? { edges: {} } : {}), paths, status };
          }
          if (part === "architecture") return { architecture: null, status };
          if (part !== "log") return { [part]: {}, status };
          const log = { ...draft.log, summary: "", what_broke: "", fix_plan: "", path_results: {} };
          return { log, savedLog: log, status };
        });
      } catch (error) {
        const remaining = releaseLocks();
        const err = eddErrorMessage(error, refusal);
        change(boardId, (draft) => ({
          status: finishStatus(draft.status, { error: err }, remaining),
        }));
      }
    },
  };
}

/** Title card of an editing view: its actions, Save and Discard, and what the last save answered. */
export function EddEditorHeader({
  title, badge, actions, saveLabel, savedText, canWrite, dirty, status, onSave, onDiscard, children,
}: {
  title: string; badge?: ReactNode; actions?: ReactNode; saveLabel: string; savedText: string;
  canWrite: boolean; dirty: boolean; status: EddSaveStatus; onSave: () => void; onDiscard: () => void; children?: ReactNode;
}) {
  const saveText = status.busy ? "Saving…" : saveLabel;
  return (
    <div className="surface-card grid min-w-0 gap-3 p-4">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h2 className="text-[14px] font-semibold text-text">{title}</h2>
          {badge}
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {actions}
          {canWrite && dirty ? <button type="button" className="button-secondary" disabled={status.busy} onClick={onDiscard}>Discard</button> : null}
          {canWrite ? <button type="button" className="button-primary" disabled={status.busy || !dirty} onClick={onSave}>{saveText}</button> : null}
        </div>
      </div>
      {children}
      {status.error ? <Failure text={status.error} /> : null}
      {status.saved ? <p role="status" className="font-mono text-[11px] text-ok">{savedText}</p> : null}
    </div>
  );
}
