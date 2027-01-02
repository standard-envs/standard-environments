import { type Edge, MarkerType, type Node, type XYPosition } from "@xyflow/react";
import { z } from "zod";

import type { EvalPlan } from "@/data/eval-planner-client";

import { READY } from "../eval-planner-seeds";

const text = z.string().nullish().catch(undefined).transform((value) => value ?? "");
const flag = z.boolean().catch(false);

/** A list whose unreadable rows are dropped, so one bad record does not empty the canvas. */
function rows<T>(row: z.ZodType<T>) {
  return z.array(z.unknown()).catch([]).transform((found) => found.flatMap((value) => {
    const read = row.safeParse(value);
    return read.success ? [read.data] : [];
  }));
}

// Review note (STA-2216): the service stores one row per id, turns an unknown kind into `service`, and puts a component with
// fidelity `off` out of scope, so repeated ids, other kinds and an included `off` component do not reach this page.
const words = rows(z.string().min(1));
const nodeSchema = z.object({
  id: z.string().min(1), kind: text, label: text, description: text, repo: text, scope: text, fidelity: text,
  note_kind: text, note_text: text, intercept_mode: text, hardcoded_host: text,
  user_locked: flag, human_in_loop: flag, methods: words, ports: words,
  position: z.object({ x: z.number(), y: z.number() }).nullish().catch(undefined),
  collector_meta: z.object({ detected_scripts: words }).nullish().catch(undefined),
});
const edgeSchema = z.object({
  id: z.string().min(1), source: z.string(), target: z.string(), kind: text, label: text, origin: text,
  source_handle: text, target_handle: text,
});
const matchSchema = z.object({ node_id: z.string(), resolution: text, match_name: text });
const planSchema = z.object({
  graph: z.object({ nodes: rows(nodeSchema), edges: rows(edgeSchema) }).catch({ nodes: [], edges: [] }),
  conversion: z.object({ items: rows(matchSchema) }).catch({ items: [] }),
  seed_plan: z.object({
    items: rows(z.object({ node_id: z.string(), capture_policy: text })),
    collectors: rows(z.object({
      node_id: z.string(), status: text,
      fact_finding: z.object({ files: words, env_vars: words }).catch({ files: [], env_vars: [] }),
    })),
  }).catch({ items: [], collectors: [] }),
});

type PlanNode = z.infer<typeof nodeSchema>;
type PlanEdge = z.infer<typeof edgeSchema>;
type Collector = z.infer<typeof planSchema>["seed_plan"]["collectors"][number];

/** What a component card shows. */
export type ComponentData = {
  node: PlanNode; excluded: boolean; simplified: boolean; nonRewindable: boolean;
  match?: z.infer<typeof matchSchema>;
  /** Set on a State Grabber: whether it can capture, and where to look when it cannot. */
  grabber?: { status: "ready" | "needs_script" | "synthetic_fixture"; clues?: Collector["fact_finding"] };
  /** How many human notes are linked to the component. */
  notes: number;
};
export type ComponentNode = Node<ComponentData, "component">;
export type NoteNode = Node<{ kind: string; text: string }, "note">;
export type PlannerNode = ComponentNode | NoteNode;

/** Notes are drawn whatever the scope, and are not components. */
const isNote = (node?: PlanNode) => node?.kind === "human_note";
/** A component left out of this eval. */
const isExcluded = (node: PlanNode) => !isNote(node) && node.scope === "out_of_scope";

/** Columns of the local planner's Auto-layout, left to right. */
const COLUMNS = new Map([
  ["agent_harness", 0], ["workflow_ci", 0], ["service", 1], ["mcp_server", 2], ["database", 2], ["bot_channel", 3], ["external_saas", 3],
  ["state_collector", 4], ["human_note", 4],
]);
const PER_COLUMN = 6;
/** The local planner's spacing. A long note is taller, but the service gives every stored node a position (STA-2216). */
const STEP = { x: 310, y: 180 };

/** Place nodes in columns by kind from *top* down, and return where the next block can start. */
function layOut(nodes: PlanNode[], top: number, at: Map<string, XYPosition>): number {
  let x = 40;
  let rowsUsed = 0;
  for (const column of [0, 1, 2, 3, 4]) {
    const found = nodes.filter((node) => (COLUMNS.get(node.kind) ?? 1) === column);
    if (!found.length) continue;
    found.forEach((node, index) => at.set(node.id, {
      x: x + Math.floor(index / PER_COLUMN) * STEP.x, y: top + (index % PER_COLUMN) * STEP.y,
    }));
    rowsUsed = Math.max(rowsUsed, Math.min(found.length, PER_COLUMN));
    x += Math.ceil(found.length / PER_COLUMN) * STEP.x + 60;
  }
  return top + rowsUsed * STEP.y;
}

/** Keep stored positions, and lay the rest out below them with excluded components last. */
function positions(nodes: PlanNode[]): Map<string, XYPosition> {
  const at = new Map<string, XYPosition>();
  for (const { id, position } of nodes) if (position) at.set(id, position);
  const bare = nodes.filter((node) => !node.position);
  const top = at.size ? Math.max(...[...at.values()].map(({ y }) => y)) + STEP.y : 40;
  layOut(bare.filter(isExcluded), layOut(bare.filter((node) => !isExcluded(node)), top, at), at);
  return at;
}

/** Say whether a grabber can capture. The seed plan knows built-in ones, which its stored record does not (STA-2216). */
function grabberStatus(node: PlanNode, status?: string): NonNullable<ComponentData["grabber"]>["status"] {
  if (node.fidelity === "simplified" || status === "synthetic_fixture") return "synthetic_fixture";
  if (status) return READY.has(status) ? "ready" : "needs_script";
  return node.collector_meta?.detected_scripts.length ? "ready" : "needs_script";
}

const NOTE_LINKS = new Set(["annotates", "replaces_behavior", "defines_state"]);
const MOVING_LINKS = new Set(["http_api", "human_channel", "triggers_workflow", "collects_state"]);

/** Color and weight of a connection: note, grabber, hand-made, then anything found in the code. */
function lineOf(edge: PlanEdge, noteLink: boolean) {
  const manual = edge.origin === "user_manual";
  if (noteLink) return { style: { stroke: "var(--warn)", strokeWidth: 2 }, fill: "var(--warn)", fontWeight: 600 };
  if (edge.kind === "collects_state") {
    return { style: { stroke: "var(--cost)", strokeWidth: 1.6, strokeDasharray: "5 3" }, fill: "var(--cost)", fontWeight: manual ? 600 : 500 };
  }
  if (manual) return { style: { stroke: "var(--accent)", strokeWidth: 2 }, fill: "var(--link)", fontWeight: 600 };
  return { style: { stroke: "var(--faint)", strokeWidth: 1.5 }, fill: "var(--muted)", fontWeight: 500 };
}

/** The handles to draw between; React Flow drops a connection that names one its card lacks. */
function handlesOf(edge: PlanEdge, noteLink: boolean, target: PlanNode, at: Map<string, XYPosition>) {
  const sourceHandle = ["right", "bottom"].find((handle) => handle === edge.source_handle);
  const targetHandle = ["left", "top"].find((handle) => handle === edge.target_handle);
  const below = at.get(edge.target)!.y > at.get(edge.source)!.y + 70;
  if (!sourceHandle && !targetHandle && noteLink && isNote(target) && below) return { sourceHandle: "bottom", targetHandle: "top" };
  return { ...(sourceHandle && { sourceHandle }), ...(targetHandle && { targetHandle }) };
}

/** Turn a stored plan into the cards and connections to draw, and count its excluded components. */
export function planToFlow(plan: EvalPlan, showExcluded: boolean): { nodes: PlannerNode[]; edges: Edge[]; excluded: number } {
  const { graph, conversion, seed_plan: seed } = planSchema.parse(plan);
  const at = positions(graph.nodes);
  const shown = new Map(graph.nodes.filter((node) => showExcluded || !isExcluded(node)).map((node) => [node.id, node]));
  const byId = new Map(graph.nodes.map((node) => [node.id, node]));
  const matches = new Map(conversion.items.map((item) => [item.node_id, item]));
  const policies = new Map(seed.items.map((item) => [item.node_id, item.capture_policy]));
  const collectors = new Map(seed.collectors.map((item) => [item.node_id, item]));
  const notes = new Map<string, number>();
  for (const { source, target } of graph.edges) {
    const ends = [byId.get(source), byId.get(target)];
    const component = ends.find((node) => node && !isNote(node));
    if (component && ends.some(isNote)) notes.set(component.id, (notes.get(component.id) ?? 0) + 1);
  }

  const nodes = [...shown.values()].map((node): PlannerNode => {
    // A card's own flags win over the lock button, which would otherwise turn dragging and linking on.
    const base = { id: node.id, position: at.get(node.id)!, draggable: false, connectable: false };
    if (isNote(node)) {
      return { ...base, type: "note", ariaLabel: node.label || "Note", data: { kind: node.note_kind, text: node.note_text || node.description } };
    }
    const collector = collectors.get(node.id);
    return {
      ...base, type: "component", ariaLabel: node.label || node.id,
      data: {
        node, excluded: isExcluded(node) || node.fidelity === "off", simplified: node.fidelity === "simplified",
        nonRewindable: policies.get(node.id) === "non_rewindable_live_capture", match: matches.get(node.id), notes: notes.get(node.id) ?? 0,
        ...(node.kind === "state_collector" && { grabber: { status: grabberStatus(node, collector?.status), clues: collector?.fact_finding } }),
      },
    };
  });

  const edges = graph.edges.flatMap((edge): Edge[] => {
    const [source, target] = [shown.get(edge.source), shown.get(edge.target)];
    if (!source || !target) return [];
    const noteLink = isNote(source) || isNote(target) || NOTE_LINKS.has(edge.kind);
    const { style, fill, fontWeight } = lineOf(edge, noteLink);
    return [{
      id: edge.id, source: edge.source, target: edge.target, ...handlesOf(edge, noteLink, target, at),
      label: edge.label || (noteLink ? "" : edge.kind), animated: MOVING_LINKS.has(edge.kind), style,
      markerEnd: { type: MarkerType.ArrowClosed, color: style.stroke, width: 16, height: 16 },
      labelStyle: { fontSize: 10.5, fontWeight, fill }, labelBgStyle: { fill: "var(--panel)", fillOpacity: 0.92 },
    }];
  });
  return { nodes, edges, excluded: graph.nodes.filter(isExcluded).length };
}
