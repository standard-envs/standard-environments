import { Handle, type NodeProps, Position } from "@xyflow/react";
import {
  Bot, Box, Cloud, Cpu, Database, GitBranch, HardDriveDownload, Lock, type LucideIcon, Plug, Search, ShieldAlert, StickyNote,
} from "lucide-react";
import { memo } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";

import type { ComponentData, ComponentNode } from "./planner-flow";

const SERVICE = ["Service", Box] as const;
const KINDS = new Map<string, readonly [string, LucideIcon]>([
  ["service", SERVICE], ["database", ["Database", Database]], ["workflow_ci", ["Workflow / CI", GitBranch]], ["bot_channel", ["Bot / Channel", Bot]],
  ["external_saas", ["External SaaS", Cloud]], ["mcp_server", ["MCP Server", Plug]], ["agent_harness", ["Agent Harness", Cpu]],
  ["state_collector", ["State Grabber", HardDriveDownload]],
]);

const MATCHES = new Map<string, readonly [ChipProps["tone"], string]>([
  ["reuse_emulator", ["ok", "Reuse emulator"]], ["reuse_gym_component", ["ok", "Reuse gym"]], ["keep_real_container", ["accent", "Real container"]],
  ["extend_existing_fake", ["warn", "Extend fake"]], ["build_new_fake", ["err", "Build fake"]], ["runtime_boundary", ["neutral", "Boundary"]],
]);

/** A chip that wraps inside the card when a service sends a long name. */
function Badge({ className = "", ...props }: ChipProps) {
  return <Chip className={`max-w-full whitespace-normal wrap-anywhere rounded-[10px] ${className}`} {...props} />;
}

/** Whether a grabber can capture, and where to look when it has no script. */
function GrabberBadges({ grabber, scripts }: { grabber: NonNullable<ComponentData["grabber"]>; scripts: string[] }) {
  if (grabber.status === "synthetic_fixture") return <Badge tone="accent">Simplified fixture</Badge>;
  if (grabber.status === "ready") {
    return <Badge tone="ok" title={scripts[0]}>Ready{scripts[0] && `: ${scripts[0].split("/").slice(-2).join("/")}`}</Badge>;
  }
  const file = grabber.clues?.files[0];
  const variables = grabber.clues?.env_vars ?? [];
  return (
    <>
      <Badge tone="warn"><Search size={10} aria-hidden /> Fact-finding · Needs grabber</Badge>
      {file && <Badge className="font-mono" title={file}>src: {file.split("/").at(-1)}</Badge>}
      {variables[0] && <Badge className="font-mono" title={variables.join(", ")}>env: {variables[0]}</Badge>}
    </>
  );
}

/** What an included component needs in the eval; an excluded one shows none of it. */
function Facts({ node, match, grabber, nonRewindable }: ComponentData) {
  const [tone, label] = MATCHES.get(match?.resolution ?? "") ?? [];
  return (
    <>
      {grabber && <GrabberBadges grabber={grabber} scripts={node.collector_meta?.detected_scripts ?? []} />}
      {!grabber && label && <Badge tone={tone}>{label}{match?.match_name && `: ${match.match_name}`}</Badge>}
      {!grabber && node.intercept_mode === "dns_tls_cert" && node.hardcoded_host && (
        <Badge tone="warn"><ShieldAlert size={10} aria-hidden /> TLS: {node.hardcoded_host}</Badge>
      )}
      {node.human_in_loop && <Badge tone="warn">Human/bot loop</Badge>}
      {node.methods.length > 0 && <Badge className="tabular-nums">{node.methods.length} {node.methods.length === 1 ? "method" : "methods"}</Badge>}
      {node.ports[0] && <Badge className="font-mono">{node.ports[0]}</Badge>}
      {!grabber && nonRewindable && <Badge tone="err">Non-rewindable seed</Badge>}
    </>
  );
}

/** One component of the plan, with what the scan found and how the eval will supply it. */
export const PlannerNodeCard = memo(function PlannerNodeCard({ data, selected, isConnectable }: NodeProps<ComponentNode>) {
  const { node, excluded, simplified, grabber, notes } = data;
  const [kind, Icon] = KINDS.get(node.kind) ?? SERVICE;
  const border = selected ? "border-accent" : !excluded && grabber?.status === "needs_script" ? "border-dashed border-warn" : excluded ? "border-dashed border-field-border" : "border-border";
  return (
    <div className={`w-[268px] rounded-xl border-2 bg-panel text-xs text-text ${border} ${excluded ? "opacity-60" : ""}`}>
      <Handle type="target" position={Position.Left} id="left" isConnectable={isConnectable} />
      <Handle type="target" position={Position.Top} id="top" isConnectable={isConnectable} />
      <div className="planner-kind-bar" data-kind={node.kind} />
      <div className="flex items-center justify-between gap-2 border-b border-border-soft bg-elev px-2.5 py-1.5">
        <div className="flex min-w-0 items-center gap-1.5 font-semibold" title={node.label || node.id}>
          <Icon size={14} aria-hidden className="shrink-0" />
          <span className={`truncate ${excluded ? "text-muted line-through" : ""}`}>{node.label || node.id}</span>
        </div>
        {!excluded && <Chip tone={simplified ? "warn" : "accent"} title={simplified ? "Simplified" : "Extended"}>{simplified ? "Simp" : "Ext"}</Chip>}
      </div>
      <div className="grid gap-1.5 px-2.5 py-2">
        {node.description && <p className="line-clamp-2 text-[11.5px] text-muted">{node.description}</p>}
        <div className="flex flex-wrap items-center gap-1">
          <Badge>{kind}</Badge>
          {excluded && <Badge tone="err">Off / Excluded</Badge>}
          {node.user_locked && <span role="img" aria-label="Kept on rescan" title="Kept on rescan"><Lock size={11} aria-hidden /></span>}
          {node.repo && <Badge>{node.repo}</Badge>}
          {!excluded && <Facts {...data} />}
          {notes > 0 && <Badge tone="warn"><StickyNote size={10} aria-hidden /> {notes} human {notes === 1 ? "note" : "notes"}</Badge>}
        </div>
      </div>
      <Handle type="source" position={Position.Right} id="right" isConnectable={isConnectable} />
      <Handle type="source" position={Position.Bottom} id="bottom" isConnectable={isConnectable} />
    </div>
  );
});
