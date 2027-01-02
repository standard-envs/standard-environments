"use client";

import "@xyflow/react/dist/style.css";
import "./planner-canvas.css";

import { Background, type ColorMode, Controls, MiniMap, type NodeChange, Panel, ReactFlow } from "@xyflow/react";
import { Eye, EyeOff } from "lucide-react";
import { useCallback, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import type { EvalPlan } from "@/data/eval-planner-client";

import { type PlannerNode, planToFlow } from "./planner-flow";
import { PlannerNodeCard } from "./planner-node-card";
import { PlannerNoteCard } from "./planner-note-card";

const NODE_TYPES = { component: PlannerNodeCard, note: PlannerNoteCard };
/** Opens no smaller than the local planner does. Show excluded keeps the view the user chose, and Fit shows the whole map. */
const OPENING_VIEW = { padding: 0.2, minZoom: 0.5 };
const WHOLE_MAP = { padding: 0.1 };
/** React Flow adds its mode as a class, and `light` or `dark` would put HeroUI's own theme back inside the canvas. */
const NO_THEME_CLASS = "" as ColorMode;
/** React Flow's own texts offer moving and deleting, which this canvas does not do. */
const SPOKEN = {
  "node.a11yDescription.default": "Press enter or space to select a component.",
  "node.a11yDescription.keyboardDisabled": "Press enter or space to select a component.",
  "controls.ariaLabel": "Canvas controls", "controls.interactive.ariaLabel": "Lock or unlock selection",
};

/** The plan's components, notes and connections as a map to pan and zoom. Nothing here changes the plan. */
export function PlannerCanvas({ plan, showExcluded, onShowExcluded }: {
  plan: EvalPlan; showExcluded: boolean; onShowExcluded: (show: boolean) => void;
}) {
  const flow = useMemo(() => planToFlow(plan, showExcluded), [plan, showExcluded]);
  // The minimap draws a card only once its measured size is handed back on the node.
  const [seen, setSeen] = useState<ReadonlyMap<string, Pick<PlannerNode, "measured" | "selected">>>(new Map());
  const nodes = useMemo(() => flow.nodes.map((node) => ({ ...node, ...seen.get(node.id) })), [flow, seen]);
  /** Keep the sizes and selection React Flow reports, and drop every other change. */
  const onNodesChange = useCallback((changes: NodeChange<PlannerNode>[]) => setSeen((old) => {
    const next = new Map(old);
    for (const change of changes) {
      if (change.type === "dimensions" && change.dimensions) next.set(change.id, { ...next.get(change.id), measured: change.dimensions });
      if (change.type === "select") next.set(change.id, { ...next.get(change.id), selected: change.selected });
    }
    return next;
  }), []);

  return (
    <section aria-label="Canvas" className="planner-canvas relative min-h-96 flex-1 rounded-2xl border border-border">
      <ReactFlow<PlannerNode> className="absolute! inset-0 rounded-[inherit]" nodes={nodes} edges={flow.edges} nodeTypes={NODE_TYPES} onNodesChange={onNodesChange}
        fitView fitViewOptions={OPENING_VIEW} minZoom={0.1} colorMode={NO_THEME_CLASS} deleteKeyCode={null} edgesFocusable={false} ariaLabelConfig={SPOKEN}>
        <Background gap={18} size={1} />
        <Controls fitViewOptions={WHOLE_MAP} />
        <MiniMap zoomable pannable className="max-sm:hidden" />
        {flow.excluded > 0 && (
          <Panel position="top-left">
            <Button onClick={() => onShowExcluded(!showExcluded)}>
              {showExcluded ? <EyeOff size={13} aria-hidden /> : <Eye size={13} aria-hidden />}
              {showExcluded ? "Hide" : "Show"} excluded ({flow.excluded})
            </Button>
          </Panel>
        )}
        {nodes.length === 0 && (
          <Panel position="top-center" className="text-sm text-muted">
            {flow.excluded > 0 ? "Every component is excluded." : "This plan has no components yet."}
          </Panel>
        )}
      </ReactFlow>
    </section>
  );
}
