"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type FocusEvent, type KeyboardEvent, type MouseEvent, useEffect, useRef, useState } from "react";

import { refusalOf } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { type PlanComment, refinementKeys, type RoundPlan, savePlanComment } from "@/data/refinement-client";
import type { TypedComments } from "@/lib/plan-draft";
import { WHOLE_PLAN } from "@/lib/plan-text";

/** Whose round the comments are on. */
export interface CommentPlace {
  readonly userId: string;
  readonly workflowId: string;
  readonly roundId: string;
  /** An approved plan's saved drafts will never be sent. */
  readonly approved: boolean;
}

/** `write` where the reader may comment on the version shown, `closed` where they may have until now. */
export type CommentMode = "write" | "closed" | "read";

/** One point's saves share this, so that they go one after another. */
export function commentScope(roundId: string, item: string): string {
  return `plan-comment ${roundId} ${item}`;
}

/** A click on a button beside the box must not count as leaving it. */
function stay(event: MouseEvent) {
  event.preventDefault();
}

/** The comments on one point of the plan, their answers, and the reader's own unsaved or unsent one. */
export function PointComments({
  place,
  item,
  comments,
  mode,
  bare = false,
  typed,
}: {
  place: CommentPlace;
  item: string;
  comments: readonly PlanComment[];
  mode: CommentMode;
  /** A heading with nothing under it offers no new comment. */
  bare?: boolean;
  typed: TypedComments;
}) {
  const { userId, workflowId, roundId, approved } = place;
  const name = item === WHOLE_PLAN ? "the whole plan" : item;
  const draft = comments.find((comment) => comment.state === "draft");
  const saved = draft?.text ?? "";
  const held = typed.of(item);
  const shown = held?.text ?? saved;
  const dirty = held !== undefined && held.text !== saved;
  const conflict = dirty && saved !== held.base && !typed.wasSent(item, saved);
  const [open, setOpen] = useState(false);
  const boxed = mode === "write" ? open || held !== undefined || draft !== undefined : mode === "closed" && held !== undefined;

  const client = useQueryClient();
  /** The text of the newest save still on its way. */
  const onItsWay = useRef<string | null>(null);
  const save = useMutation({
    // One point's saves go one after another, so an older text never lands last.
    scope: { id: commentScope(roundId, item) },
    mutationFn: (text: string) => savePlanComment(workflowId, roundId, item, text),
    // Review note: saves queue per point, not per round. Two points' answers cross only if the first
    // outlasts the typing and saving of the second; both texts are saved, and a reload shows them.
    onSuccess: (plan, text) => {
      typed.saved(item, text);
      client.setQueryData<RoundPlan>(
        refinementKeys.round(userId, workflowId, roundId),
        /** Keep the repository from the latest read, which may have changed during the save. */
        (current) => ({ ...plan, repository: current?.repository }),
      );
    },
    // A round that is gone is the page's to say, so it reads again and finds none.
    onError: (error) => {
      if (error instanceof DatasetRequestError && error.status === 404) {
        void client.invalidateQueries({ queryKey: refinementKeys.round(userId, workflowId, roundId) });
      }
    },
    onSettled: (_plan, _error, text) => {
      if (onItsWay.current === text) onItsWay.current = null;
    },
  });

  const button = useRef<HTMLButtonElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const returnFocus = useRef(false);

  // Return focus to the trigger once Escape closes an empty box and remounts it.
  useEffect(() => {
    if (!boxed && returnFocus.current) {
      returnFocus.current = false;
      button.current?.focus();
    }
  }, [boxed]);

  // What reads as the saved comment needs no copy of its own.
  const settled = held !== undefined && !dirty && !save.isPending;
  useEffect(() => {
    if (settled) typed.drop(item);
    // `typed` changes every render; what it drops is decided by `settled`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settled, item]);
  // A closed round's text stays on screen, but not in the browser: nothing can save it any more.
  const lapsed = mode === "closed" && held !== undefined;
  useEffect(() => {
    if (lapsed) typed.forget(item);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lapsed, item, held]);

  /** Save what is typed, unless it is saved or on its way already. An empty text removes the draft. */
  function send() {
    if (mode !== "write" || held === undefined || held.text === (onItsWay.current ?? saved)) return;
    onItsWay.current = held.text;
    typed.sending(item, held.text);
    save.mutate(held.text);
  }

  /** Focus left the box and its buttons: save, and close a box that holds nothing. */
  function leave(event: FocusEvent<HTMLDivElement>) {
    if (event.currentTarget.contains(event.relatedTarget)) return;
    // Saving over a comment that changed since is the reader's to decide.
    if (!conflict) send();
    if (shown.trim() === "") setOpen(false);
  }

  /** Ctrl or Cmd with Enter saves; Escape closes a box that holds nothing. */
  function keys(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      send();
    } else if (event.key === "Escape" && shown === "" && saved === "") {
      returnFocus.current = true;
      setOpen(false);
      typed.drop(item);
    }
  }

  let state = "";
  if (mode === "write") {
    if (save.isPending) state = "Saving…";
    else if (dirty) state = "Not saved yet";
    else if (draft) state = "Saved, not sent";
  }

  return (
    <div className="min-w-0 space-y-2 text-[12.5px]" onBlur={boxed ? leave : undefined}>
      {comments.filter((comment) => comment.state !== "draft").map((comment) => (
        <div key={comment.id} className="space-y-0.5">
          <p className="whitespace-pre-wrap break-words">{comment.text}</p>
          {comment.answer !== null ? (
            <p className="whitespace-pre-wrap break-words border-l border-border pl-2 text-muted">
              <span className="font-medium">Answer: </span>
              <span>{comment.answer}</span>
            </p>
          ) : null}
          {comment.answer === null && comment.state === "sent" ? (
            <p className="text-[11px] text-faint">Sent to the planner.</p>
          ) : null}
          {comment.withheld !== null ? <p className="text-[11px] text-muted">{comment.withheld}</p> : null}
        </div>
      ))}
      {draft && !boxed ? (
        <div className="space-y-0.5">
          <p className="whitespace-pre-wrap break-words">{draft.text}</p>
          <p className="text-[11px] text-faint">{approved ? "Not sent: the plan was approved." : "Saved, not sent"}</p>
        </div>
      ) : null}
      {mode === "write" && !bare && !boxed ? (
        <button
          ref={button}
          type="button"
          className="w-fit rounded px-1.5 py-0.5 text-[11.5px] font-medium text-muted transition-colors hover:bg-panel hover:text-ink"
          aria-label={`Comment on ${name}`}
          onClick={() => setOpen(true)}
        >
          {item === WHOLE_PLAN ? "+ Comment on the whole plan" : "+ Comment"}
        </button>
      ) : null}
      {boxed ? (
        <div className="space-y-1">
          <textarea
            ref={box}
            id={draft ? `draft-${draft.id}` : undefined}
            className="input block w-full text-[12.5px]"
            rows={3}
            aria-label={`Your comment on ${name}`}
            // Opening a box by its button moves focus into it.
            autoFocus={open}
            readOnly={mode === "closed"}
            value={shown}
            onChange={(event) => {
              if (!save.isPending && !save.isIdle) save.reset();
              typed.type(item, event.target.value, saved);
            }}
            onFocus={() => {
              setOpen(true);
              if (mode === "write") typed.reread(item);
            }}
            onKeyDown={keys}
          />
          {mode === "closed" ? (
            <>
              {/* Review note: the service turns Comment off for an approved plan only, so this is its reason. */}
              <p className="text-err">This plan was approved, so this comment can&apos;t be saved.</p>
              <button type="button" className="button-secondary" onClick={() => typed.drop(item)}>
                Discard
              </button>
            </>
          ) : (
            <>
              {conflict ? (
                <div className="space-y-1 border-l border-border pl-2">
                  <p className="text-muted">
                    {draft ? "The saved comment changed since you started typing:" : "The saved comment was removed since you started typing."}
                  </p>
                  {draft ? <p className="whitespace-pre-wrap break-words">{draft.text}</p> : null}
                  <button type="button" className="button-secondary" onMouseDown={stay} onClick={() => typed.drop(item)}>
                    Use the saved one
                  </button>
                </div>
              ) : null}
              {save.isError && dirty ? (
                <p role="alert" className="flex flex-wrap items-center gap-2 text-err">
                  {refusalOf(save.error)}
                  <button type="button" className="button-secondary" onMouseDown={stay} onClick={send}>
                    Try again
                  </button>
                </p>
              ) : null}
              <div className="flex flex-wrap items-center gap-2">
                <p role="status" className="text-[11px] text-faint">{state}</p>
                <button type="button" className="button-secondary ml-auto" disabled={!dirty} onMouseDown={stay} onClick={send}>
                  Save comment
                </button>
              </div>
            </>
          )}
        </div>
      ) : null}
    </div>
  );
}
