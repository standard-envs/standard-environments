"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

import {
  hasDeclaredRootInstruction,
  savePromptView,
  type PromptListing,
  type PromptView,
} from "@/data/prompt-workspaces-client";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";

/** A view as one comparable string, to tell a change from the saved state. */
export const viewKey = (view: PromptView) => JSON.stringify([view.openPaths, view.selectedTaskIds]);

/** Saves the latest ticks in order and reports the last failure until a save succeeds. */
export function useViewSaver(benchmarkId: string, devUserId: string) {
  const queryClient = useQueryClient();
  const pending = useRef<PromptView | null>(null);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const saved = useRef<PromptView | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [acknowledged, setAcknowledged] = useState<string | null>(null);
  /** Retain the last reconciled view when the workspace later unmounts. */
  const rebase = useCallback((view: PromptView) => {
    if (!inFlight.current) {
      saved.current = view;
      setAcknowledged((current) => current === viewKey(view) ? current : null);
    }
  }, []);
  /** Puts *view* in the cached listing, which the next visit seeds from before its fetch. */
  const cache = useCallback(
    (view: PromptView) =>
      queryClient.setQueryData<PromptListing>(
        promptWorkspaceKeys.listing(devUserId, benchmarkId),
        (listing) => listing && { ...listing, view: { ...view, saved: true } },
      ),
    [benchmarkId, devUserId, queryClient],
  );
  useEffect(() => {
    mounted.current = true;
    // Written on leaving, not per save: a cache write mid-visit counts as this visit's
    // fetch and would prune against the cached listing.
    return () => {
      mounted.current = false;
      if (saved.current) cache(saved.current);
    };
  }, [cache]);
  /** Saves queued views serially, retaining the latest view while a save is in flight. */
  const save = useCallback(
    (view: PromptView) => {
      pending.current = view;
      if (inFlight.current) return;
      inFlight.current = true;
      setSaving(true);
      void (async () => {
        try {
          for (let next = pending.current; next !== null; next = pending.current) {
            pending.current = null;
            try {
              await savePromptView(benchmarkId, next);
              setFailure(null);
              saved.current = next;
              setAcknowledged(viewKey(next));
              if (!mounted.current) cache(next);
              void queryClient.invalidateQueries({ queryKey: ["refinement-targets", benchmarkId] });
              void queryClient.invalidateQueries({ queryKey: ["task-qa", devUserId] });
            } catch (error) {
              setFailure(error instanceof Error ? error.message : String(error));
            }
          }
        } finally {
          inFlight.current = false;
          setSaving(false);
        }
      })();
    },
    [benchmarkId, cache, devUserId, queryClient],
  );
  return { save, failure, saving, acknowledged, rebase };
}

interface ListingSnapshot {
  readonly data: PromptListing | undefined;
  readonly isFetching: boolean;
  readonly isFetchedAfterMount: boolean;
  readonly isSuccess: boolean;
}

interface ViewSaverSnapshot {
  readonly acknowledged: string | null;
  readonly saving: boolean;
}

interface PromptViewReconciliationOptions {
  readonly listing: ListingSnapshot;
  readonly currentKey: string;
  readonly viewSaver: ViewSaverSnapshot;
  readonly setOpen: Dispatch<SetStateAction<readonly string[]>>;
  readonly setSelected: Dispatch<SetStateAction<ReadonlySet<string>>>;
}

/** Reconciles fetched listings with saved ticks while keeping local choices during a fetch. */
export function usePromptViewReconciliation({
  listing,
  currentKey,
  viewSaver,
  setOpen,
  setSelected,
}: PromptViewReconciliationOptions) {
  const [baseline, setBaseline] = useState<string | null>(null);
  const [touched, setTouched] = useState(false);
  const [fetching, setFetching] = useState(listing.isFetching);
  const [protectFetch, setProtectFetch] = useState(false);
  const [reconciled, setReconciled] = useState<PromptListing | null>(null);
  const locallySaved = currentKey === baseline || currentKey === viewSaver.acknowledged;

  if (listing.isFetching !== fetching) {
    setFetching(listing.isFetching);
    // Protection ends with this response, since a later fast fetch can finish before
    // React renders its fetching state and would otherwise inherit the old protection.
    if (listing.isFetching) setProtectFetch(!locallySaved || viewSaver.saving);
    else setProtectFetch(false);
  }
  if (baseline !== null && currentKey === viewSaver.acknowledged && baseline !== currentKey) setBaseline(currentKey);
  if (listing.data && baseline === null) {
    setBaseline(viewKey(listing.data.view));
    setOpen(listing.data.view.openPaths);
    const tasks = rootInstructionTaskIds(listing.data);
    setSelected(new Set(listing.data.view.selectedTaskIds.filter((id) => tasks.has(id))));
  }
  // Reconcile after fetch: a prior visit's cache write counts as fetched after mount.
  // Local changes made during the fetch win.
  if (baseline !== null && listing.data && listing.isSuccess && listing.isFetchedAfterMount && !listing.isFetching && reconciled !== listing.data) {
    const fresh = listing.data;
    const listed = openablePaths(fresh);
    const tasks = rootInstructionTaskIds(fresh);
    const reseed = !protectFetch && !viewSaver.saving && locallySaved && (reconciled !== null || !touched) ? fresh.view : null;
    setReconciled(fresh);
    if (reseed) setBaseline(viewKey(fresh.view));
    setOpen(
      /** Keeps only listed permission ticks; dirty editors remain mounted independently. */
      (paths) => {
        const base = reseed ? reseed.openPaths : paths;
        return base.filter((path) => listed.has(path));
      },
    );
    setSelected((ids) => new Set([...(reseed ? reseed.selectedTaskIds : ids)].filter((id) => tasks.has(id))));
  }

  /** Protects checkbox intent from a listing request already in flight. */
  function touch() {
    setTouched(true);
    if (listing.isFetching) setProtectFetch(true);
  }

  return { baseline, touch };
}

/** Every path the listing lets an editor open: skill files, templates and instructions. */
function openablePaths(listing: PromptListing): Set<string> {
  return new Set([
    ...listing.skills.flatMap((skill) => skill.files.map((file) => file.path)),
    ...listing.files.map((file) => file.path),
    ...listing.tasks.flatMap((task) => task.instructionPaths),
  ]);
}

/** Every listed task whose root path is a declared instruction. */
function rootInstructionTaskIds(listing: PromptListing): Set<string> {
  return new Set(
    listing.tasks.filter(hasDeclaredRootInstruction).map((task) => task.taskId),
  );
}
