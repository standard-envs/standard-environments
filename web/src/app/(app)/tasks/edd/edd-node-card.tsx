"use client";

import { Handle, type Node, type NodeProps, Position } from "@xyflow/react";
import {
  ArrowRightLeft, Bell, Bot, Box, Cloud, Cpu, Database, FileCode2, GitBranch, type LucideIcon, Network, StickyNote, Trash2,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";

import { asRecord, asString, type EddNodeRecord, humanToken } from "./edd-types";

/** What one card shows and may do; `onWire` and `onDelete` are absent for a read-only viewer. */
export type EddFlowNode = Node<{
  record: EddNodeRecord; wireSource: boolean; busy: boolean;
  onWire?: (id: string) => void; onDelete?: (id: string) => void;
}, "eddNode">;

const KIND_META: Readonly<Record<string, { label: string; Icon: LucideIcon }>> = {
  agent: { label: "Agent", Icon: Cpu },
  subagent: { label: "Subagent / Worker", Icon: Bot },
  persistent_agent: { label: "Agent (Persistent)", Icon: Cpu },
  delegated_agent: { label: "Subagent / Worker", Icon: Bot },
  template_blueprint: { label: "Blueprint / Ref", Icon: FileCode2 },
  distributed_system: { label: "System / Service", Icon: Network },
  alert_trigger: { label: "Trigger / Event", Icon: Bell },
  data_store: { label: "Database / Store", Icon: Database },
  repo_piece: { label: "Repo / Module", Icon: GitBranch },
  fake_app: { label: "External API / Fake", Icon: Cloud },
  sticky_note: { label: "Note", Icon: StickyNote },
};

const PATTERN_LABELS: Readonly<Record<string, string>> = {
  tbd: "Pattern: TBD", react_loop: "ReAct / Loop", single_agent: "Single Agent", multi_agent: "Multi-Agent",
  workflow_graph: "Workflow / Graph", persistent_event: "Persistent / Event", custom: "Custom",
};

type Badge = { tone: ChipProps["tone"]; label: string };

const RUNTIME_BADGES: Readonly<Record<string, Badge>> = {
  planned: { tone: "neutral", label: "Planned" },
  fake_stub: { tone: "warn", label: "Fake stub" },
  seeded_sandbox: { tone: "ok", label: "Seeded" },
  real_recon: { tone: "accent", label: "Recon only" },
  live_readonly: { tone: "accent", label: "Live RO" },
};

const SEED_BADGES: Readonly<Record<string, Badge>> = {
  agent_fake_seed: { tone: "warn", label: "Fake seed" },
  borrow_real_db: { tone: "ok", label: "Borrow DB" },
  state_pack: { tone: "ok", label: "State Pack" },
  recon_snapshot: { tone: "accent", label: "Recon" },
};

/** A chip whose stored value may be longer than the card. */
function ValueChip({ tone, mono, title, children }: { tone: ChipProps["tone"]; mono?: boolean; title?: string; children: string }) {
  return (
    <Chip tone={tone} title={title ?? children} className={mono ? "max-w-full font-mono" : "max-w-full"}>
      <span className="truncate">{children}</span>
    </Chip>
  );
}

/** One architecture component on the canvas. */
export function EddNodeCard({ id, data, selected }: NodeProps<EddFlowNode>) {
  const { record, wireSource, busy, onWire, onDelete } = data;
  const meta = KIND_META[record.kind] ?? { label: humanToken(record.kind), Icon: Box };
  const Icon = meta.Icon;
  const runtime = RUNTIME_BADGES[asString(record.runtime_mode)] ?? RUNTIME_BADGES.planned!;
  const seed = SEED_BADGES[record.seed_strategy];
  const pattern = asString(record.agent_pattern);
  const match = asRecord(record.catalog_match);
  const matchId = asString(match?.id);
  const harness = asString(record.harness_or_model);
  const repo = asString(record.repo_name);
  const description = asString(record.description);

  return (
    // A sticky note is paper, so its chips and text take the light theme's colors in both app themes.
    <div data-theme={record.kind === "sticky_note" ? "light" : undefined} className={`edd-node kind-${record.kind}${selected ? " selected" : ""}${wireSource ? " wire-source" : ""}`}>
      <Handle type="target" position={Position.Left} id="left" />
      <Handle type="target" position={Position.Top} id="top" />
      <div className="edd-node-bar" />
      <div className="edd-node-head">
        <div className="edd-node-title" title={record.label}>
          <Icon className="size-3.5 shrink-0" aria-hidden="true" />
          <span className="truncate">{record.label}</span>
        </div>
        <div className="nodrag flex shrink-0">
          {onWire ? (
            <Button variant="ghost" size="icon" className="h-6 w-6" aria-label={`Wire from ${record.label}`} title="Wire / connect this node to another node" disabled={busy}
              onClick={(event) => { event.stopPropagation(); onWire(id); }}>
              <ArrowRightLeft className="size-3" aria-hidden="true" />
            </Button>
          ) : null}
          {onDelete ? (
            <Button variant="ghost" size="icon" className="h-6 w-6 text-err" aria-label={`Remove ${record.label} from board`} title="Remove from board" disabled={busy}
              onClick={(event) => { event.stopPropagation(); onDelete(id); }}>
              <Trash2 className="size-3" aria-hidden="true" />
            </Button>
          ) : null}
        </div>
      </div>
      <div className="edd-node-body">
        {description ? <div className="edd-node-desc">{description}</div> : null}
        <div className="flex min-w-0 flex-wrap gap-1">
          <ValueChip tone="neutral">{meta.label}</ValueChip>
          {pattern ? <ValueChip tone="accent">{PATTERN_LABELS[pattern] ?? pattern}</ValueChip> : null}
          {record.kind !== "sticky_note" ? <Chip tone={runtime.tone}>{runtime.label}</Chip> : null}
          {seed ? <Chip tone={seed.tone}>{seed.label}</Chip> : null}
          {matchId ? <ValueChip tone="ok" mono title={asString(match?.fit_note) || matchId}>{`fake:${matchId}`}</ValueChip> : null}
          {harness ? <ValueChip tone="accent">{harness}</ValueChip> : null}
          {repo ? <ValueChip tone="neutral" mono title={asString(record.source_ref) || repo}>{repo}</ValueChip> : null}
          {record.state_pack_id ? <ValueChip tone="ok" mono title={`State Pack ${record.state_pack_id}`}>{`pack:${record.state_pack_id}`}</ValueChip> : null}
        </div>
      </div>
      <Handle type="source" position={Position.Right} id="right" />
      <Handle type="source" position={Position.Bottom} id="bottom" />
    </div>
  );
}
