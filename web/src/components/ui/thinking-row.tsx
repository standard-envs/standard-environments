"use client";

import { type ReactNode, useState } from "react";

import { ProseText } from "@/components/ui/prose-text";
import { cn } from "@/lib/utils";

/** The mark a thought carries. */
function BrainIcon() {
  return (
    <svg viewBox="0 0 16 16" width="13" height="13" aria-label="thinking" role="img">
      <path
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinejoin="round"
        d="M6.2 2.2a2 2 0 0 0-2.4 1.4A2.1 2.1 0 0 0 2.4 6a2.2 2.2 0 0 0 .3 3.3 2.1 2.1 0 0 0 1.3 2.6 2 2 0 0 0 3.5.6 2 2 0 0 0 3.5-.6 2.1 2.1 0 0 0 1.3-2.6A2.2 2.2 0 0 0 13.6 6a2.1 2.1 0 0 0-1.4-2.4 2 2 0 0 0-2.4-1.4A2 2 0 0 0 8 3a2 2 0 0 0-1.8-.8zM8 3v10M5.5 6.5c.7.3 1.3.2 2.5-.5M10.5 9.5c-.7-.3-1.3-.2-2.5.5"
      />
    </svg>
  );
}

/** One thought, one line; the text is one click away. */
export function ThinkingRow({
  payloadId,
  name,
  text,
  dense,
  initialOpen = false,
  meta,
}: {
  payloadId: string;
  name: string;
  text: string;
  dense: boolean;
  initialOpen?: boolean;
  meta?: ReactNode;
}) {
  const [open, setOpen] = useState(initialOpen);
  return (
    <div className="border-b border-border-soft">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={open ? payloadId : undefined}
        onClick={() => setOpen((v) => !v)}
        className={cn(
          "flex w-full cursor-pointer items-center gap-2.5 px-3 text-left hover:bg-elev",
          dense ? "py-1" : "py-1.5",
        )}
      >
        <span className="w-[13px] shrink-0 text-model">
          <BrainIcon />
        </span>
        <span className="flex min-w-0 flex-1 items-baseline gap-2 font-mono text-[11.5px] text-faint">
          <span>{name}</span>
          <span>· {text.length.toLocaleString()} chars</span>
        </span>
        {meta}
        <span className="shrink-0 rounded-[var(--radius)] border border-border bg-panel px-1.5 py-0.5 font-mono text-[10.5px] text-muted">
          {open ? "Hide" : "Show"}
        </span>
      </button>
      {open ? (
        <div
          id={payloadId}
          className="mx-3 mb-2 mt-1 max-w-[74ch] border-l-2 border-border pl-2.5 text-[12.5px] text-muted"
        >
          <ProseText text={text} />
        </div>
      ) : null}
    </div>
  );
}
