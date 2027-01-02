import { Handle, type NodeProps, Position } from "@xyflow/react";
import { StickyNote } from "lucide-react";
import { memo } from "react";

import type { NoteNode } from "./planner-flow";

const MODES: Readonly<Record<string, string>> = {
  replace_behavior: "Behavior", expected_state: "State", state_grabber: "Grabber", wiring: "Wiring",
};

/** A human note on the canvas: what it is about, and its text. */
export const PlannerNoteCard = memo(function PlannerNoteCard({ data, selected, isConnectable }: NodeProps<NoteNode>) {
  const mode = data.kind in MODES ? data.kind : "replace_behavior";
  return (
    <div data-mode={mode} className={`planner-note w-[278px] rounded-xl border-2 text-text ${selected ? "border-accent!" : ""}`}>
      <Handle type="target" position={Position.Top} id="top" isConnectable={isConnectable} />
      <Handle type="target" position={Position.Left} id="left" isConnectable={isConnectable} />
      <p className="flex items-center gap-1.5 px-2.5 pt-2 text-xs font-semibold"><StickyNote size={13} aria-hidden /> {MODES[mode]} note</p>
      <p className="nowheel max-h-40 min-h-12 overflow-y-auto whitespace-pre-wrap px-2.5 py-2 text-[13px] leading-snug wrap-anywhere">
        {data.text || <span className="text-muted">No text yet.</span>}
      </p>
      <Handle type="source" position={Position.Bottom} id="bottom" isConnectable={isConnectable} />
      <Handle type="source" position={Position.Right} id="right" isConnectable={isConnectable} />
    </div>
  );
});
