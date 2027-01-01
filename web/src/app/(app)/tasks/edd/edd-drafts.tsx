"use client";

import { type ReactNode, useState } from "react";

import { Failure } from "@/components/workflow-refinement";
import type { EddBoard, EddBoardUpdateInput } from "@/data/edd-client";

import { asRecord, DEFAULT_PATH_RESULT, eddErrorMessage } from "./edd-types";

/** Edits by record id, holding only changed fields. `null` deletes; a patch with its own `id` adds a record. */
export type EddEdits = Record<string, Record<string, unknown> | null>;

/** The Log Iteration form's fields, kept as typed. */
export interface EddLogDraft {
  phase: string; model_used: string; summary: string; what_broke: string; fix_plan: string;
  linked_eval_id: string; linked_session_id: string; linked_state_pack_id: string;
  path_results: Record<string, string>;
}

/** What the last save of one part of a board is doing or answered. */
export interface EddSaveStatus { busy?: boolean; error?: string; saved?: boolean }

type EddPart = "nodes" | "board" | "paths" | "log";

/** One board's unsaved work, with a save status for each part. */
export interface EddDraft {
  nodes: EddEdits; edges: EddEdits; paths: EddEdits; log: EddLogDraft; status: Record<EddPart, EddSaveStatus>;
  savedLog?: EddLogDraft;
}

const EMPTY_DRAFT: EddDraft = {
  nodes: {}, edges: {}, paths: {},
  log: {
    phase: "run_eval", model_used: "", summary: "", what_broke: "", fix_plan: "",
    linked_eval_id: "", linked_session_id: "", linked_state_pack_id: "", path_results: {},
  },
  status: { nodes: {}, board: {}, paths: {}, log: {} },
};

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

/** The board fields a Paths & Probes save sends. */
export function pathsUpdate(board: EddBoard, edits: EddEdits): EddBoardUpdateInput {
  return { paths: applyEdits(board.paths, edits) };
}

/** The board fields a Seed First save sends. */
export function nodesUpdate(board: EddBoard, edits: EddEdits): EddBoardUpdateInput {
  const graph = asRecord(board.graph);
  return { graph: { ...graph, nodes: applyEdits(graph?.nodes, edits) } };
}

/** The board fields an Architecture Board save sends, dropping edges whose endpoint node was deleted. */
export function graphUpdate(board: EddBoard, nodeEdits: EddEdits, edgeEdits: EddEdits): EddBoardUpdateInput {
  const graph = asRecord(board.graph);
  const deletedNodes = new Set(
    Object.entries(nodeEdits).filter(([, value]) => value === null).map(([id]) => id),
  );
  const nextEdges = applyEdits(graph?.edges, edgeEdits).filter((entry) => {
    const edge = asRecord(entry);
    if (!edge) return false;
    return !deletedNodes.has(String(edge.source ?? "")) && !deletedNodes.has(String(edge.target ?? ""));
  });
  return { graph: { ...graph, nodes: applyEdits(graph?.nodes, nodeEdits), edges: nextEdges } };
}

/** Unsaved work and save status for each board, outliving the view that edits it. */
export function useEddDrafts() {
  const [drafts, setDrafts] = useState<Record<string, EddDraft>>({});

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
      change(boardId, (draft) => ({
        [part]: { ...draft[part], [id]: patch && { ...draft[part][id], ...patch, user_edited: true } },
        status: {
          ...draft.status,
          ...(part === "paths" ? { paths: {} } : {}),
          ...(part === "nodes" ? { nodes: {}, board: {} } : {}),
          ...(part === "edges" ? { board: {} } : {}),
        },
      }));
    },

    /** Change fields of the Log Iteration form. */
    editLog(boardId: string, patch: Partial<EddLogDraft>) {
      change(boardId, (draft) => ({ log: { ...draft.log, ...patch } }));
    },

    /** Drop one part's edits. */
    discard(boardId: string, part: EddPart) {
      change(boardId, (draft) => {
        if (part === "board") {
          return { nodes: {}, edges: {}, status: { ...draft.status, nodes: {}, board: {} } };
        }
        return {
          [part]: part === "log" ? (draft.savedLog ?? EMPTY_DRAFT.log) : {},
          status: { ...draft.status, [part]: {} },
        };
      });
    },

    /** Forget a deleted board's draft. */
    forget(boardId: string) {
      setDrafts((all) => Object.fromEntries(Object.entries(all).filter(([id]) => id !== boardId)));
    },

    /** Run one part's save: success clears that part alone, a refusal keeps its edits. */
    async save(boardId: string, part: EddPart, send: () => Promise<unknown>, refusal: string) {
      change(boardId, (draft) => ({
        status: {
          ...draft.status,
          [part]: { busy: true },
          ...(part === "board" ? { nodes: { busy: true } } : {}),
        },
      }));
      try {
        await send();
        // Clearing the whole part drops nothing newer: every control that edits it is disabled while it is busy.
        change(boardId, (draft) => {
          const status = {
            ...draft.status,
            [part]: { saved: true },
            ...(part === "board" ? { nodes: {} } : {}),
          };
          if (part === "board") return { nodes: {}, edges: {}, status };
          if (part !== "log") return { [part]: {}, status };
          const log = { ...draft.log, summary: "", what_broke: "", fix_plan: "", path_results: {} };
          return { log, savedLog: log, status };
        });
      } catch (error) {
        const err = eddErrorMessage(error, refusal);
        change(boardId, (draft) => ({
          status: {
            ...draft.status,
            [part]: { error: err },
            ...(part === "board" ? { nodes: {} } : {}),
          },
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
