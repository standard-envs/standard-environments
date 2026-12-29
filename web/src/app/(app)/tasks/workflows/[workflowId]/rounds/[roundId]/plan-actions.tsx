"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { counted } from "@/components/workflow-refinement";
import {
  approvePlan,
  type PlanVersion,
  type Reason,
  refinementKeys,
  revisePlan,
  type RoundPlan,
  savePlanComment,
  savePlanText,
  sendPlan,
} from "@/data/refinement-client";
import { type TypedComments, useKeptEdit } from "@/lib/plan-draft";

import { workflowHref } from "../../../workflow-addresses";
import { pressFailure } from "../../workflow-run-actions";
import { type CommentPlace, commentScope } from "./plan-comment";
import { PlanEditor } from "./plan-editor";

const REPOSITORY_FAILURES: ReadonlySet<string> = new Set(["repository", "repository_changed", "app_permission"]);

/** Show the service's reason and link the owner to GitHub App settings for repository failures. */
export function ReasonLine({ reason, owned }: { reason: Reason; owned: boolean }) {
  const repository = owned && reason.code !== undefined && REPOSITORY_FAILURES.has(reason.code);
  return (
    <p className="text-[12.5px] text-err">
      <CreditRefusalText text={reason.summary} />
      {reason.code === "sign_in" ? (
        <>
          {" "}
          <Link className="underline" href="/settings?section=credentials">Credentials settings</Link>
        </>
      ) : null}
      {repository ? (
        <>
          {" "}
          <Link className="text-accent underline" href={settingsSectionHref("repositories")} prefetch={false}>
            Settings → Repositories
          </Link>
        </>
      ) : null}
    </p>
  );
}

/** The comment boxes holding words not saved yet; *changed* where the saved comment moved under them. */
function unsavedBoxes(data: RoundPlan, typed: TypedComments) {
  return typed.items.flatMap((item) => {
    const held = typed.of(item);
    const saved = data.comments.find((comment) => comment.state === "draft" && comment.item === item)?.text ?? "";
    if (!held || held.text === saved) return [];
    return [{ item, text: held.text, changed: saved !== held.base && !typed.wasSent(item, saved) }];
  });
}

/** Which button was pressed, and the call it makes. */
interface Press {
  readonly kind: "revise" | "save" | "approve" | "send";
  readonly send: () => Promise<void>;
}

/** The sticky review bar with version controls and owner actions, plus the plan editor while open. */
export function PlanActions({
  place,
  data,
  newest,
  latest,
  typed,
  beforeBar,
  controls,
  afterBar,
  onCompare,
  children,
}: {
  place: CommentPlace;
  data: RoundPlan;
  newest: PlanVersion;
  /** The newest version is the one shown. */
  latest: boolean;
  typed: TypedComments;
  /** Round details and notices above the bar, rendered for the current editor state. */
  beforeBar: (editing: boolean) => ReactNode;
  /** Version switcher and utility controls shown inside the sticky bar. */
  controls?: ReactNode;
  /** Content shown directly below the sticky bar (such as expanded Markdown). */
  afterBar?: ReactNode;
  /** Show the newest version against *version*. */
  onCompare: (version: number) => void;
  /** The plan as it reads. */
  children: ReactNode;
}) {
  const { userId, workflowId, roundId } = place;
  const { reviseAction, editAction, approveAction, sendAction } = data;
  const client = useQueryClient();
  const router = useRouter();
  const kept = useKeptEdit(userId, roundId);
  // An edit left unsaved is back in the editor when the page is opened again.
  const [open, setOpen] = useState(() => kept.edit !== null);
  const [asked, setAsked] = useState(false);
  /** The edit's text as it was last sent. */
  const sent = useRef<string | null>(null);
  const press = useMutation({
    mutationFn: ({ send }: Press) => send(),
    onSuccess: (_answer, { kind }) => {
      if (kind === "send") router.push(workflowHref(workflowId));
    },
    /** Every button stays off until the round is read again, however the press was answered. */
    onSettled: () => client.invalidateQueries({ queryKey: refinementKeys.round(userId, workflowId, roundId) }),
  });
  const id = useId();

  // Review note: the service turns Comment off for one reason, that it counts the plan approved (it has an
  // approval or a build), never for work in progress. `approved` names the approval alone, so both are read.
  const closed = data.approved !== null || data.commentAction?.enabled === false;
  // A text that reads as the newest version is saved, whoever saved it.
  const edit = kept.edit !== null && kept.edit.text !== newest.text ? kept.edit : null;
  const base = edit?.version ?? newest.version;
  const behind = base < newest.version;
  const editing = latest && editAction !== null && (closed ? edit !== null : open);

  useEffect(() => {
    if (!kept.edit) return;
    if (kept.edit.text === newest.text) kept.write(null);
    // Typed after Save was pressed: it goes on from the version that press made.
    else if (sent.current === newest.text && kept.edit.version < newest.version) {
      kept.write({ version: newest.version, text: kept.edit.text });
    }
    // `kept` is new on every render; what it holds and the newest version decide.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kept.edit, newest]);
  // An approved plan's unsaved text stays on screen, but not in the browser: nothing can save it any more.
  useEffect(() => {
    if (closed && kept.edit) kept.forget();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [closed, kept.edit]);

  /** A refused save's words were about the text as it was. */
  function forgetRefusedSave() {
    if (press.isError && press.variables.kind === "save") press.reset();
  }

  /** Hold what is typed; a text that reads as its version again is no edit. */
  function type(text: string) {
    forgetRefusedSave();
    const made = data.versions.find((version) => version.version === base)?.text;
    kept.write(text === made ? null : { version: base, text }, true);
  }

  /** The unsaved edit as a press sends it, noted as sent. */
  function sending() {
    if (!edit) return undefined;
    sent.current = edit.text;
    return { version: edit.version, plan: edit.text };
  }

  /** Save every comment box first, each behind a save of its own that is still on its way. */
  async function saveBoxes() {
    // A box whose saved comment changed under it is the reader's to decide, as when they leave it.
    // Review note: a press means the words as they were at it. What is typed while they save stays in
    // its box, still unsaved: `saved` lets go only of a box that still reads as what was sent.
    for (const box of unsavedBoxes(data, typed).filter((each) => !each.changed)) {
      typed.sending(box.item, box.text);
      await client
        .getMutationCache()
        .build(client, {
          scope: { id: commentScope(roundId, box.item) },
          mutationFn: () => savePlanComment(workflowId, roundId, box.item, box.text),
        })
        .execute(undefined);
      typed.saved(box.item, box.text);
    }
  }

  /** Send comments: the boxes are saved first. */
  const revise = () =>
    press.mutate({ kind: "revise", send: () => saveBoxes().then(() => revisePlan(workflowId, roundId)) });
  /** Save plan. */
  const save = () => {
    const edited = sending();
    if (edited) press.mutate({ kind: "save", send: () => savePlanText(workflowId, roundId, edited) });
  };
  /** Approve the version on screen, or the unsaved edit with it. */
  const approve = () => {
    const edited = sending() ?? { version: newest.version };
    press.mutate({ kind: "approve", send: () => approvePlan(workflowId, roundId, edited) });
  };
  /** Send to the master, with the boxes and any unsaved edit. */
  const toMaster = () => {
    const edited = sending();
    press.mutate({ kind: "send", send: () => saveBoxes().then(() => sendPlan(workflowId, roundId, edited)) });
  };

  /** Let go of the edit, once the reader says so. */
  const discard = (question: string) => {
    if (!window.confirm(question)) return;
    forgetRefusedSave();
    kept.write(null);
  };

  const typedOnly = unsavedBoxes(data, typed).filter((box) => box.text !== "");
  const unsent = new Set([
    ...data.comments.filter((comment) => comment.state === "draft").map((comment) => comment.item ?? comment.id),
    ...typedOnly.map((box) => box.item),
  ]).size;
  // Review note: with nothing saved, the service's reason is that there is nothing to send, and Send comments
  // saves first. A revision it would refuse for another reason is refused at the press, with that reason.
  const firstTyped = typedOnly.some((box) => !box.changed) && data.comments.every((comment) => comment.answer !== null);
  const revisable =
    reviseAction && firstTyped && editAction?.enabled !== false ? { ...reviseAction, enabled: true } : reviseAction;
  const stale = behind ? `Start again from version ${newest.version} or discard your edit first.` : null;
  const reviseBlocker = edit ? "Save or discard your edit before you send comments." : null;
  const reviseTooltip = revisable && !revisable.enabled ? revisable.whyNot : null;
  const editTooltip = editing || edit || !editAction || editAction.enabled ? null : editAction.whyNot;
  const approveBlocker = unsent > 0 ? `Send or clear your ${counted(unsent, "unsent comment")} before you approve.` : stale;
  const approveTooltip = approveAction && !approveAction.enabled ? approveAction.whyNot : null;
  const sendBlocker = stale;
  const sendTooltip = sendAction && !sendAction.enabled ? sendAction.whyNot : null;

  // Review note: the service gives an owner Send comments, Edit the text and Approve together, off with a
  // reason where one can't be pressed. So no reason or cost shows here for a button that isn't drawn.
  const owner = reviseAction ?? editAction ?? approveAction ?? sendAction;
  const shown = latest && !closed && owner !== null;
  const failed = press.isError ? pressFailure(press.error, "round") : null;
  const inEditor = press.isError && press.variables.kind === "save" && editing;
  const pressed = press.isPending ? press.variables.kind : null;
  const blockers = [...new Set([reviseBlocker, sendAction ? sendBlocker : approveBlocker])].filter(
    (blocker): blocker is string => Boolean(blocker),
  );
  const serviceReasons = [...new Set([reviseTooltip, editTooltip, sendAction ? sendTooltip : approveTooltip])].filter(
    (reason): reason is string => reason !== null && reason !== "" && !blockers.includes(reason),
  );
  /** Return the id of an inline blocker or compact service reason. */
  const reasonId = (reason: string | null) => {
    if (!reason) return undefined;
    const blockerAt = blockers.indexOf(reason);
    if (blockerAt >= 0) return `${id}-${blockerAt}`;
    const serviceAt = serviceReasons.indexOf(reason);
    return serviceAt >= 0 ? `${id}-s-${serviceAt}` : undefined;
  };
  /** The ids of what a button is described by. */
  const described = (blocker: string | null, tooltip: string | null, ...more: string[]) =>
    [...new Set([reasonId(blocker), reasonId(tooltip), ...more].filter(Boolean))].join(" ") || undefined;
  const cost = `${id}-cost`;
  let editLabel = edit ? `${editAction?.label} (not saved)` : editAction?.label;
  if (editing) editLabel = "Back to reading";
  let approveLabel = edit ? "Approve my edit and build" : approveAction?.label;
  if (pressed === "approve") approveLabel = "Approving…";

  return (
    <>
      {beforeBar(editing)}
      {controls || shown ? (
        <div
          role="region"
          aria-label="Review bar"
          className="sticky top-0 z-10 space-y-1.5 border-b border-border bg-bg py-2.5"
        >
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-[11.5px]">
            {controls ? <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">{controls}</div> : null}
            {shown ? (
              <div className="flex flex-wrap items-center gap-2">
                {reviseAction ? (
                  <button
                    type="button"
                    className="button-secondary disabled:opacity-50"
                    disabled={press.isPending || !revisable?.enabled || edit !== null}
                    title={reviseTooltip ?? undefined}
                    aria-describedby={described(reviseBlocker, reviseTooltip, cost)}
                    onClick={revise}
                  >
                    {pressed === "revise" ? "Sending…" : reviseAction.label}
                  </button>
                ) : null}
                {editAction ? (
                  <button
                    type="button"
                    className="button-secondary disabled:opacity-50"
                    disabled={!editing && !edit && editAction.enabled === false}
                    title={editTooltip ?? undefined}
                    aria-describedby={described(null, editTooltip)}
                    onClick={() => {
                      setAsked(!editing);
                      setOpen(!editing);
                    }}
                  >
                    {editLabel}
                  </button>
                ) : null}
                {sendAction ? (
                  <button
                    type="button"
                    className="button-primary disabled:opacity-50"
                    disabled={press.isPending || !sendAction.enabled || behind}
                    title={sendTooltip ?? undefined}
                    aria-describedby={described(sendBlocker, sendTooltip, cost)}
                    onClick={toMaster}
                  >
                    {pressed === "send" ? "Sending…" : sendAction.label}
                  </button>
                ) : null}
                {!sendAction && approveAction ? (
                  <button
                    type="button"
                    className="button-primary disabled:opacity-50"
                    disabled={press.isPending || !approveAction.enabled || unsent > 0 || behind}
                    title={approveTooltip ?? undefined}
                    aria-describedby={described(approveBlocker, approveTooltip, cost)}
                    onClick={approve}
                  >
                    {approveLabel}
                  </button>
                ) : null}
              </div>
            ) : null}
          </div>
          {shown ? (
            <>
              {blockers.map((blocker, at) => (
                <p key={blocker} id={`${id}-${at}`} className="text-[11px] text-warn">{blocker}</p>
              ))}
              {serviceReasons.length > 0 ? (
                <p className="text-[11px]">
                  {serviceReasons.map((reason, at) => (
                    <span key={reason}>
                      {at > 0 ? " · " : null}
                      <span className="text-warn" id={`${id}-s-${at}`}>{reason}</span>
                    </span>
                  ))}
                </p>
              ) : null}
              <MachineCost id={cost} what={sendAction ? "Revising or starting a master" : "Revising or building"} />
            </>
          ) : null}
        </div>
      ) : null}
      {afterBar}
      {failed !== null && !inEditor ? <p role="alert" className="text-[12.5px] text-err"><CreditRefusalText text={failed} /></p> : null}
      {editing ? (
        <PlanEditor
          text={edit?.text ?? newest.text ?? ""}
          base={base}
          newest={newest.version}
          dirty={edit !== null}
          closed={closed}
          busy={press.isPending}
          saving={pressed === "save"}
          saved={press.isSuccess && press.variables.kind === "save"}
          whyNot={editAction && !editAction.enabled ? editAction.whyNot : null}
          failed={inEditor ? failed : null}
          autoFocus={asked}
          onType={type}
          onSave={save}
          onDiscard={() => discard("Discard your unsaved edit of this plan?")}
          onStartAgain={() => discard(`Discard your edit and start again from version ${newest.version}?`)}
          onCompare={() => {
            setOpen(false);
            onCompare(base);
          }}
        />
      ) : (
        children
      )}
    </>
  );
}
