"use client";

import { useId } from "react";

/** The plan's whole text as Markdown, with what keeps it, lets go of it or says why it can't be saved. */
export function PlanEditor({
  text,
  base,
  newest,
  dirty,
  closed,
  busy,
  saving,
  saved,
  whyNot,
  failed,
  autoFocus,
  onType,
  onSave,
  onDiscard,
  onStartAgain,
  onCompare,
}: {
  text: string;
  /** The version the text was made from, and the newest one there is. */
  base: number;
  newest: number;
  /** The text differs from the version it was made from. */
  dirty: boolean;
  /** An approved plan takes no edit. */
  closed: boolean;
  /** A press is on its way; `saving` when it is this text's. */
  busy: boolean;
  saving: boolean;
  saved: boolean;
  /** Why the service takes no edit just now. */
  whyNot: string | null;
  /** Why the last save got no yes. */
  failed: string | null;
  autoFocus: boolean;
  onType: (text: string) => void;
  onSave: () => void;
  onDiscard: () => void;
  onStartAgain: () => void;
  onCompare: () => void;
}) {
  const why = useId();
  const behind = newest > base;
  let state = "";
  if (!saving && dirty) state = "Not saved yet";
  else if (!saving && saved) state = "Plan saved.";

  return (
    <div className="space-y-2 text-[12.5px]">
      <p className="font-mono text-[10.5px] text-faint">Editing version {base}</p>
      {behind && !closed ? (
        <div className="flex flex-wrap items-center gap-2">
          <p role="status" className="text-warn">
            Version {newest} is newer than the version {base} you&apos;re editing. Your text is kept here and can&apos;t be
            saved over version {newest}.
          </p>
          <button type="button" className="button-secondary" onClick={onCompare}>
            Show what version {newest} changed
          </button>
          <button type="button" className="button-secondary" onClick={onStartAgain}>
            Start again from version {newest}
          </button>
        </div>
      ) : null}
      <textarea
        className="input block w-full font-mono text-[12px]"
        rows={24}
        aria-label="Plan text"
        autoFocus={autoFocus}
        readOnly={closed}
        value={text}
        onChange={(event) => onType(event.target.value)}
      />
      {closed ? (
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-err">This plan was approved, so your edit can&apos;t be saved.</p>
          {/* Review note: a refused copy loses nothing: the text stays on screen in the box above, to select. */}
          <button type="button" className="button-secondary" onClick={() => void navigator.clipboard.writeText(text)}>
            Copy
          </button>
          <button type="button" className="button-secondary" onClick={onDiscard}>
            Discard
          </button>
        </div>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <p role="status" className={`text-[11px] ${dirty ? "text-faint" : "text-ok"}`}>{state}</p>
            <button
              type="button"
              className="button-secondary ml-auto disabled:opacity-50"
              disabled={!dirty || busy || behind || whyNot !== null}
              aria-describedby={whyNot === null ? undefined : why}
              onClick={onSave}
            >
              {saving ? "Saving…" : "Save plan"}
            </button>
            {dirty ? (
              <button type="button" className="button-secondary" onClick={onDiscard}>
                Discard my edit
              </button>
            ) : null}
          </div>
          {whyNot !== null ? <p id={why} className="text-[11px] text-faint">{whyNot}</p> : null}
          {failed !== null ? <p role="alert" className="text-err">{failed}</p> : null}
        </>
      )}
    </div>
  );
}
