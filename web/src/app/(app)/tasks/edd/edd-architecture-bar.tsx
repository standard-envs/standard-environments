"use client";

import { useQuery } from "@tanstack/react-query";
import { ExternalLink, Plus, X } from "lucide-react";
import { useMemo } from "react";

import { Button } from "@/components/ui/button";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure } from "@/components/workflow-refinement";
import { type EddBoard, fetchEddTemplates } from "@/data/edd-client";
import { cn } from "@/lib/utils";

import type { EddArchitecturePatch, EddSaveStatus } from "./edd-drafts";
import {
  AGENT_PATTERN_OPTS, boardArchitecture, EDD_LABEL, type EddArchitectureRecord, eddErrorMessage,
  type EddModelRoadmap, type EddParsedTemplate, eddTemplateKeys, parseEddTemplate,
  safeExternalUrl, shortRepoLabel,
} from "./edd-types";

type ArchTextKey = Exclude<keyof EddArchitectureRecord, "template_id" | "template_name" | "agent_pattern" | "model_roadmap">;

const ARCH_TEXT_FIELDS: readonly { key: ArchTextKey; label: string; placeholder: string; mono?: boolean }[] = [
  { key: "framework", label: "Framework / Harness", placeholder: "e.g., Stirrup, Pi, custom ReAct loop, Pydantic AI, LangGraph" },
  { key: "template_repo", label: "Template Repo (Local Path or GitHub URL)", placeholder: "/path/to/repo or https://github.com/owner/repo", mono: true },
  { key: "delegated_harness", label: "Worker / Site Harness (optional)", placeholder: "e.g., pi, codex, claude-code, Stirrup, or /local/harness", mono: true },
  { key: "persistence_strategy", label: "State / Memory Strategy (optional)", placeholder: "Stateless per run, session log, Postgres checkpointer, State Pack..." },
  { key: "delegation_pattern", label: "Orchestration / Delegation (optional)", placeholder: "Single loop, typed state machine, router -> subagents..." },
];

const ROADMAP_FIELDS: readonly { key: keyof EddModelRoadmap; label: string; placeholder: string }[] = [
  { key: "frontier_model", label: "1. Frontier Model First", placeholder: "High-tier model to prove architecture" },
  { key: "eval_refinement_goal", label: "2. Harbor ATIF & Local Pre-Push QA", placeholder: "Analyze breaks, refine prompts/skills, lock evals" },
  { key: "target_oss_model", label: "3. Open-Source Model Target", placeholder: "Train / distill cheaper open-source model" },
];

/** Visual template picker cards shared by the Architecture drawer and New EDD Board modal. */
export function EddTemplateCards({
  templates, selectedId, disabled, onSelect,
}: {
  templates: readonly EddParsedTemplate[]; selectedId: string; disabled: boolean;
  onSelect: (tpl: EddParsedTemplate) => void;
}) {
  return (
    <TileGrid className="min-w-0">
      {templates.map(/** Render one selectable architecture template tile. */ (tpl) => {
        const active = selectedId === tpl.id;
        const href = safeExternalUrl(tpl.repo_url);
        return (
          <Tile key={tpl.id} className={cn("justify-between gap-1.5 border p-3 transition-colors", active ? "border-accent bg-accent-dim" : "border-border bg-elev hover:border-field-border hover:bg-elev2")}>
            <button type="button" aria-pressed={active} disabled={disabled} onClick={/** Select this template card. */ () => onSelect(tpl)} className="flex min-w-0 flex-col gap-1 text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-60">
              <strong className="text-[12.5px] font-semibold text-text">{tpl.name}</strong>
              {tpl.summary ? <span className="text-[11.5px] leading-snug text-muted">{tpl.summary}</span> : null}
              {tpl.runtime_note ? <span className="text-[11px] leading-snug text-warn">{tpl.runtime_note}</span> : null}
            </button>
            {href ? (
              <a href={href} target="_blank" rel="noopener noreferrer" className="inline-flex w-fit items-center gap-1 break-all font-mono text-[11px] text-accent hover:underline">
                {shortRepoLabel(href)}<ExternalLink className="size-2.5 shrink-0" aria-hidden="true" />
              </a>
            ) : null}
          </Tile>
        );
      })}
    </TileGrid>
  );
}

/** Collapsible Agent Architecture & Model Track drawer persisted via PUT /refinement/edd/boards/{id}. */
export function EddArchitectureBar({
  userId, board, open, canWrite, dirty, status, boardBusy, onClose, onEdit, onSave, onDiscard, onDropStarterNodes,
}: {
  userId: string; board: EddBoard; open: boolean; canWrite: boolean; dirty: boolean;
  status: EddSaveStatus; boardBusy: boolean; onClose: () => void;
  onEdit: (patch: EddArchitecturePatch) => void; onSave: () => void; onDiscard: () => void;
  onDropStarterNodes: (tpl: EddParsedTemplate) => void;
}) {
  const templatesQuery = useQuery({
    queryKey: eddTemplateKeys.all(userId),
    queryFn: /** Load architecture templates for the drawer. */ ({ signal }) => fetchEddTemplates(signal),
    staleTime: Infinity, retry: false, enabled: open,
  });
  const templates = useMemo(/** Normalize raw service templates. */ () => (templatesQuery.data?.templates ?? []).map(parseEddTemplate), [templatesQuery.data?.templates]);
  const knownRepoUrls = useMemo(/** Collect known template repo URLs. */ () => new Set(templates.map(/** Extract template repo URL. */ (tpl) => tpl.repo_url).filter(Boolean)), [templates]);
  if (!open) return null;

  const arch = boardArchitecture(board);
  const roadmap = arch.model_roadmap;
  const activeTpl = templates.find(/** Match the board's selected template. */ (tpl) => tpl.id === arch.template_id);
  const busy = Boolean(status.busy);
  const fieldsDisabled = !canWrite || busy;

  /** Apply a blueprint template while preserving a custom repository URL the user typed. */
  function selectTemplate(tpl: EddParsedTemplate) {
    const currentRepo = arch.template_repo.trim();
    const shouldReplaceRepo = !currentRepo || knownRepoUrls.has(currentRepo);
    onEdit({
      template_id: tpl.id, template_name: tpl.name, agent_pattern: tpl.agent_pattern || "tbd",
      framework: tpl.framework || "", template_repo: shouldReplaceRepo ? tpl.repo_url || "" : currentRepo,
      persistence_strategy: tpl.persistence_strategy || "", delegation_pattern: tpl.delegation_pattern || "",
    });
  }

  return (
    <section id="edd-architecture-bar" aria-label="Agent Architecture and Model Track" className="surface-card grid min-w-0 gap-3 p-4">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
          <h2 className="text-[13px] font-semibold text-text">Agent Architecture &amp; Model Track (Optional)</h2>
          <span className="text-[11.5px] text-muted">Keep Blank / TBD while discovering from repos, or pick any agent pattern &amp; Harbor harness.</span>
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {canWrite && activeTpl && activeTpl.suggested_nodes.length > 0 ? (
            <Button type="button" variant="secondary" size="sm" disabled={busy || boardBusy} onClick={/** Drop starter nodes and close the drawer. */ () => { onDropStarterNodes(activeTpl); onClose(); }}>
              <Plus className="size-3.5" aria-hidden="true" />Drop starter agent on board
            </Button>
          ) : null}
          {canWrite && dirty ? <Button type="button" variant="default" size="sm" disabled={busy} onClick={onDiscard}>Discard</Button> : null}
          {canWrite ? <Button type="button" variant="primary" size="sm" disabled={busy || !dirty} onClick={onSave}>{busy ? "Saving…" : "Save architecture"}</Button> : null}
          <Button type="button" variant="ghost" size="sm" aria-label="Close architecture bar" onClick={onClose}><X className="size-3.5" aria-hidden="true" />Close</Button>
        </div>
      </div>

      {status.error ? <Failure text={status.error} /> : null}
      {status.saved ? <p role="status" className="font-mono text-[11px] text-ok">Architecture saved.</p> : null}
      {!templatesQuery.data && templatesQuery.isError ? <Failure text={eddErrorMessage(templatesQuery.error, "Could not load architecture templates.")} onRetry={/** Retry template fetch. */ () => void templatesQuery.refetch()} /> : null}
      {templatesQuery.data && templatesQuery.isError ? <Failure text={`Could not refresh templates: ${eddErrorMessage(templatesQuery.error, "request failed")}`} onRetry={/** Retry template refresh. */ () => void templatesQuery.refetch()} /> : null}
      {templates.length > 0 ? (
        <EddTemplateCards templates={templates} selectedId={arch.template_id} disabled={fieldsDisabled} onSelect={selectTemplate} />
      ) : !templatesQuery.isError ? (
        <p role="status" className="font-mono text-[11px] text-faint">Loading architecture templates…</p>
      ) : null}

      <div className="grid min-w-0 grid-cols-1 gap-2.5 md:grid-cols-2 lg:grid-cols-3">
        <label className="grid min-w-0 gap-1">
          <span className={EDD_LABEL}>Agent Pattern</span>
          <select className="input w-full min-w-0 text-[12px]" value={arch.agent_pattern || "tbd"} disabled={fieldsDisabled} onChange={/** Update selected agent pattern. */ (e) => onEdit({ agent_pattern: e.target.value })}>
            {AGENT_PATTERN_OPTS.map(/** Render one agent pattern option. */ (opt) => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
          </select>
        </label>
        {ARCH_TEXT_FIELDS.map(/** Render one editable architecture field. */ ({ key, label, placeholder, mono }) => (
          <label key={key} className="grid min-w-0 gap-1">
            <span className={EDD_LABEL}>{label}</span>
            <input className={cn("input w-full min-w-0 text-[12px]", mono && "font-mono")} value={arch[key]} disabled={fieldsDisabled} placeholder={placeholder} onChange={/** Update architecture text field. */ (e) => onEdit({ [key]: e.target.value })} />
          </label>
        ))}
      </div>

      <div className="grid min-w-0 grid-cols-1 gap-2 lg:grid-cols-3">
        {ROADMAP_FIELDS.map(/** Render one model roadmap step input. */ ({ key, label, placeholder }) => (
          <label key={key} className="grid min-w-0 gap-1.5 rounded-[10px] border border-border bg-elev p-2.5">
            <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-accent">{label}</span>
            <input className="input w-full min-w-0 text-[12px]" value={roadmap[key]} disabled={fieldsDisabled} placeholder={placeholder} onChange={/** Update model roadmap field. */ (e) => onEdit({ model_roadmap: { [key]: e.target.value } })} />
          </label>
        ))}
      </div>
    </section>
  );
}
