"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { InstructionEditorConfig } from "./manifest";

type Props = ModuleProps<
  InstructionEditorConfig,
  "authoringDocument",
  "authoringDocument.setInstruction"
>;

type SaveState = "clean" | "dirty" | "saving" | "error";

const AUTOSAVE_MS = 1200;

export default function InstructionEditor({
  instanceId,
  config,
  data,
  actions,
  capabilities,
}: Props) {
  const committed = data.authoringDocument.instruction;
  const [draft, setDraft] = useState(committed);
  const draftRef = useRef(committed);
  const [state, setState] = useState<SaveState>("clean");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [seen, setSeen] = useState(committed);

  // Upstream wins whenever the module is clean. When the user has unsaved
  // edits we deliberately do not clobber them — the guard below tells them.
  // This is React's documented "adjust state when a prop changes" pattern:
  // done during render so there is no intermediate paint showing stale text.
  if (committed !== seen) {
    setSeen(committed);
    if (state === "clean") {
      setDraft(committed);
    }
  }

  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);
  useEffect(() => {
    draftRef.current = draft;
  }, [draft]);

  const hasUncommittedChanges = draft !== committed && state !== "clean";
  useEffect(() => {
    if (!hasUncommittedChanges) return;
    const preventNavigation = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", preventNavigation);
    return () => window.removeEventListener("beforeunload", preventNavigation);
  }, [hasUncommittedChanges]);

  const save = async (value: string) => {
    setState("saving");
    try {
      await actions["authoringDocument.setInstruction"](value);
      setState(draftRef.current === value ? "clean" : "dirty");
    } catch {
      setState(draftRef.current === value ? "error" : "dirty");
    }
  };

  const onChange = (value: string) => {
    draftRef.current = value;
    setDraft(value);
    setState("dirty");
    if (timer.current) clearTimeout(timer.current);
    if (!capabilities.canWrite) return;
    timer.current = setTimeout(() => void save(value), AUTOSAVE_MS);
  };

  const drifted = state === "dirty" && draft !== committed;

  return (
    <section className="border-b border-border-soft">
      <header className="flex items-center gap-2 px-3 py-2.5">
        <span className="section-label">{config.label}</span>
        <div className="flex-1" />
        <StatusText state={state} canWrite={capabilities.canWrite} />
      </header>

      <div className="px-3 pb-3.5">
        <textarea
          id={`${instanceId}-instruction`}
          value={draft}
          readOnly={!capabilities.canWrite}
          placeholder={config.placeholder}
          rows={config.minRows}
          onChange={(e) => onChange(e.target.value)}
          onBlur={() => {
            if (timer.current) clearTimeout(timer.current);
            if (capabilities.canWrite && state === "dirty") void save(draft);
          }}
          className={cn(
            "w-full resize-y rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5",
            "font-mono text-[13px] leading-[1.65] text-text",
            "focus:border-accent focus:outline-none focus:ring-[3px] focus:ring-accent-dim",
            !capabilities.canWrite && "cursor-default text-muted",
          )}
        />

        {config.showProvenanceHint ? (
          <p className="mt-2 flex items-center gap-1.5 text-[11.5px] text-faint">
            <span aria-hidden>◇</span>
            Canary GUID injected on build · rendered from{" "}
            <code className="font-mono">prompt/messages.json</code>
          </p>
        ) : null}

        {drifted && capabilities.canWrite ? (
          <div className="mt-2 flex items-center gap-2 rounded-[var(--radius)] border border-warn bg-warn-dim px-2.5 py-1.5 text-[11.5px] text-warn">
            <span>Unsaved changes</span>
            <div className="flex-1" />
            <Button size="sm" variant="ghost" onClick={() => {
              draftRef.current = committed;
              setDraft(committed);
              setState("clean");
            }}>
              Revert
            </Button>
            <Button size="sm" onClick={() => void save(draft)}>
              Save now
            </Button>
          </div>
        ) : null}
      </div>
    </section>
  );
}

function StatusText({ state, canWrite }: { state: SaveState; canWrite: boolean }) {
  if (!canWrite) {
    return <span className="font-mono text-[11px] text-faint">read-only</span>;
  }
  const text =
    state === "saving"
      ? "saving…"
      : state === "dirty"
        ? "unsaved"
        : state === "error"
          ? "save failed"
          : "saved";
  return (
    <span
      className={cn(
        "font-mono text-[11px]",
        state === "error" ? "text-err" : state === "dirty" ? "text-warn" : "text-faint",
      )}
    >
      {text}
    </span>
  );
}
