import { Chip, type ChipProps } from "@/components/ui/chip";
import { cn } from "@/lib/utils";

import type { SearchMatchReason, SearchMatchReasonKind } from "./types";

interface ReasonMeta {
  readonly label: string;
  readonly tone: NonNullable<ChipProps["tone"]>;
}

const REASON_META: Readonly<Record<SearchMatchReasonKind, ReasonMeta>> = {
  name: { label: "Name match", tone: "accent" },
  benchmark: { label: "Benchmark match", tone: "accent" },
  exact: { label: "Exact match", tone: "ok" },
  prefix: { label: "Title prefix", tone: "accent" },
  coverage: { label: "Title match", tone: "accent" },
  direct: { label: "Direct match", tone: "accent" },
  member: { label: "Task match", tone: "cost" },
  task: { label: "Task match", tone: "cost" },
  filter: { label: "Filtered match", tone: "neutral" },
};

const FIELD_LABELS: Readonly<Record<string, string>> = {
  name: "Name",
  basename: "Name",
  title: "Title",
  description: "Description",
  organization: "Organization",
  summary: "Summary",
  generated_summary: "AI summary",
  apps: "App",
  mcps: "Named MCP",
  mcps_text: "Named MCP",
  keywords: "Keywords",
  tags: "Tags",
  software: "Software",
  skills: "Skills",
  mcp_hints: "MCP hints",
  metadata_text: "Metadata",
  domains: "Domain",
  capabilities: "Capability",
  taxonomy_text: "Taxonomy",
};

/** Format unique contributing field names using the Search v2 field registry labels. */
function formatFieldLabels(fields: readonly string[] | undefined): string {
  if (!fields?.length) return "";
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const field of fields) {
    const label = FIELD_LABELS[field] ?? field.replaceAll("_", " ");
    if (!seen.has(label)) {
      seen.add(label);
      labels.push(label);
    }
  }
  return labels.join(", ");
}

/** Resolve the compact display label for a Search v2 match reason. */
function reasonLabel(reason: SearchMatchReason, matchingTaskCount?: number | null): string {
  if (reason.kind === "member" && matchingTaskCount !== null && matchingTaskCount !== undefined) {
    return `${matchingTaskCount} matching ${matchingTaskCount === 1 ? "task" : "tasks"}`;
  }
  return REASON_META[reason.kind].label;
}

export interface SearchMatchReasonBadgeProps {
  readonly reason: SearchMatchReason;
  readonly matchingTaskCount?: number | null;
  readonly className?: string;
}

/** Accessible badge distinguishing direct benchmark matches from member/task matches. */
export function SearchMatchReasonBadge({
  reason,
  matchingTaskCount,
  className,
}: SearchMatchReasonBadgeProps) {
  const meta = REASON_META[reason.kind];
  const label = reasonLabel(reason, matchingTaskCount);
  const fieldsText = formatFieldLabels(reason.fields);

  return (
    <span className={cn("inline-flex min-w-0 flex-wrap items-center gap-1.5", className)}>
      <Chip tone={meta.tone}>{label}</Chip>
      {fieldsText ? (
        <span className="truncate text-[11px] text-faint" title={`Matched in: ${fieldsText}`}>
          {fieldsText}
        </span>
      ) : null}
    </span>
  );
}
