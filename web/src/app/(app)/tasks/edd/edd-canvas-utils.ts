import type { ColorMode } from "@xyflow/react";

import type { EddBoard } from "@/data/edd-client";

import { asRecord, asString, EDGE_KINDS, type EddNodeRecord } from "./edd-types";

const PRIMARY_AGENT_KINDS = new Set(["agent", "persistent_agent"]);
const SUBAGENT_KINDS = new Set(["subagent", "delegated_agent"]);
const PASSIVE_TO_AGENT_EDGE_KIND: Readonly<Record<string, string>> = {
  data_store: "reads_writes", template_blueprint: "reuses_from", fake_app: "calls_tool",
};
/** Where the local planner words a relationship differently; its wording is what an edge stores. */
const EDGE_LABELS: Readonly<Record<string, string>> = {
  calls_tool: "Calls Tool / API / MCP", recons: "Observes / Monitors", delegates_to: "Delegates to",
};

/** Empty, not the app theme: React Flow's `.light`/`.dark` class makes HeroUI reset our tokens inside the canvas. */
export const CANVAS_COLOR_MODE = "" as ColorMode;

/** The relationships a wire can be given, in the shared order. */
export const WIRE_KINDS: readonly { id: string; label: string }[] = EDGE_KINDS.map(
  (kind) => ({ id: kind.id, label: EDGE_LABELS[kind.id] ?? kind.label }),
);

/** The label a new edge of *kind* is stored with. */
export const edgeLabel = (kind: string): string => WIRE_KINDS.find((item) => item.id === kind)?.label ?? kind;

/** Direction and kind of a new edge; `auto` also flips a wire drawn from a worker or passive service to its agent. */
export function resolveSmartEdge(
  from: { id: string; kind: string }, to: { id: string; kind: string }, requested: string,
): { source: string; target: string; kind: string } {
  /** The wire as the person drew it. */
  const drawn = (kind: string) => ({ source: from.id, target: to.id, kind });
  /** The wire turned round, from the agent to its worker or service. */
  const flipped = (kind: string) => ({ source: to.id, target: from.id, kind });
  /** Whether a node kind is an agent or one of its workers. */
  const isAgent = (kind: string) => PRIMARY_AGENT_KINDS.has(kind) || SUBAGENT_KINDS.has(kind);
  if (requested !== "auto") return drawn(requested);
  if (SUBAGENT_KINDS.has(from.kind) && PRIMARY_AGENT_KINDS.has(to.kind)) return flipped("delegates_to");
  const passive = PASSIVE_TO_AGENT_EDGE_KIND[from.kind];
  if (passive && isAgent(to.kind)) return flipped(passive);
  if (from.kind === "alert_trigger") return drawn("triggers");
  if (isAgent(from.kind) && SUBAGENT_KINDS.has(to.kind)) return drawn("delegates_to");
  // Review finding, invalid: the local planner checks the target before the note, so a note wired onto
  // a store or blueprint takes that target's kind; this port keeps its order.
  if (to.kind === "data_store") return drawn("reads_writes");
  if (to.kind === "template_blueprint") return drawn("reuses_from");
  if (from.kind === "sticky_note" || to.kind === "sticky_note") return drawn("annotates");
  return drawn("calls_tool");
}

/** The grid slot of the node at *index*, for a new node or a stored one without a position. */
export function nextNodePosition(index: number): { x: number; y: number } {
  return { x: 100 + (index % 3) * 300, y: 80 + Math.floor(index / 3) * 185 };
}

/** A node's stored position, or its grid slot when it has none. */
export function nodePosition(node: EddNodeRecord, index: number): { x: number; y: number } {
  const stored = asRecord(node.position);
  return typeof stored?.x === "number" && typeof stored.y === "number" ? { x: stored.x, y: stored.y } : nextNodePosition(index);
}

const QUICK_DEFAULTS: Readonly<Record<string, Partial<EddNodeRecord>>> = {
  agent: { label: "Target Agent", description: "Agent under development (choose pattern: ReAct loop, single agent, multi-agent, workflow, persistent)" },
  subagent: { label: "Subagent / Worker", agent_pattern: "tbd", description: "Specialist subagent or worker tool" },
  distributed_system: { label: "System / Service", runtime_mode: "seeded_sandbox", description: "Service, app, or external/LAN system involved in the eval" },
  alert_trigger: { label: "Trigger / Event", runtime_mode: "seeded_sandbox", seed_strategy: "agent_fake_seed", description: "Incoming webhook, queue event, user request, or schedule" },
  data_store: { label: "Database / Store", runtime_mode: "seeded_sandbox", seed_strategy: "agent_fake_seed", description: "Seed with fake fixtures or borrow & sanitize a real DB" },
  repo_piece: { label: "Repo / Module", runtime_mode: "seeded_sandbox", description: "Code module, CLI, or service from an involved repo" },
  sticky_note: { label: "Note", description: "Capture assumptions, open questions, or eval constraints" },
};

/** The fields of a node added by hand as *kind*; an agent starts from the board's architecture. */
export function quickNode(kind: string, board: EddBoard): Omit<EddNodeRecord, "id"> {
  const architecture = asRecord(board.architecture);
  const fromArchitecture = kind === "agent"
    ? { agent_pattern: asString(architecture?.agent_pattern) || "tbd", harness_or_model: asString(architecture?.framework) }
    : {};
  return {
    label: "New component", kind, runtime_mode: "planned", description: "", seed_strategy: "none", seed_spec: "",
    db_source_hint: "", state_pack_id: "", recon_notes: "", origin: "manual", ...QUICK_DEFAULTS[kind], ...fromArchitecture,
  };
}
