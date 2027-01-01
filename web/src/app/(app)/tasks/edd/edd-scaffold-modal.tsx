"use client";

import { useQuery } from "@tanstack/react-query";
import { Check, Copy, X } from "lucide-react";
import { useRef, useState } from "react";

import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import { previewEddScaffold, validateEddBoard } from "@/data/edd-client";

import { EddPaperMarkdown } from "./edd-paper-markdown";
import {
  copyToClipboard, EDD_DIALOG, EDD_LABEL, EDD_MODAL, eddErrorMessage, eddPreviewKeys,
  formatBytes, humanToken, parseScaffoldPreview, parseValidation, toneForStatus,
} from "./edd-types";

/** Parse an optional port base input (1024..64500), matching `edd-client.ts`. */
function parsePortBase(raw: string): { value?: number; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return {};
  const parsed = /^\d+$/.test(trimmed) ? Number(trimmed) : NaN;
  if (!Number.isInteger(parsed) || parsed < 1024 || parsed > 64500) {
    return { error: "Port base must be an integer between 1024 and 64500." };
  }
  return { value: parsed };
}

/** Validate & Scaffold Preview dialog using preview keys isolated from live board invalidation. */
export function EddScaffoldModal({ userId, boardId, onClose }: { userId: string; boardId: string; onClose: () => void }) {
  const [portInput, setPortInput] = useState("");
  const portRef = useRef<number | undefined>(undefined);
  const [portError, setPortError] = useState<string>();
  const [copiedKey, setCopiedKey] = useState<"prompt" | "cli" | null>(null);
  const pullCmd = `se eval pull edd ${boardId}`;

  const validateQuery = useQuery({
    queryKey: eddPreviewKeys.validate(userId, boardId),
    queryFn: () => validateEddBoard(boardId, portRef.current !== undefined ? { port_base: portRef.current } : undefined),
    staleTime: 0, refetchOnMount: "always", retry: false,
  });
  const scaffoldQuery = useQuery({
    queryKey: eddPreviewKeys.scaffold(userId, boardId),
    queryFn: () => previewEddScaffold(boardId, portRef.current !== undefined ? { port_base: portRef.current } : undefined),
    staleTime: 0, refetchOnMount: "always", retry: false,
  });

  /** Validate the port input and re-run the requested preview query (or both if the port changed). */
  function runWithPort(target: "validate" | "scaffold") {
    const parsed = parsePortBase(portInput);
    if (parsed.error) return setPortError(parsed.error);
    setPortError(undefined);
    const portChanged = parsed.value !== portRef.current;
    portRef.current = parsed.value;
    if (portChanged || target === "scaffold") setCopiedKey(null);
    if (portChanged || target === "validate") void validateQuery.refetch();
    if (portChanged || target === "scaffold") void scaffoldQuery.refetch();
  }

  /** Copy *text* and mark the pressed button until refreshed or closed. */
  async function handleCopy(key: "prompt" | "cli", text: string) {
    if (await copyToClipboard(text)) setCopiedKey(key);
  }

  const parsedVal = validateQuery.data ? parseValidation(validateQuery.data) : undefined;
  const scaffold = scaffoldQuery.data ? parseScaffoldPreview(scaffoldQuery.data) : undefined;

  return (
    <div role="dialog" aria-modal="true" aria-label="Validate and Compose Preview" className={EDD_DIALOG}>
      <div className={EDD_MODAL}>
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 border-b border-border-soft px-5 py-3">
          <div className="grid min-w-0 gap-0.5">
            <h2 className="text-[15px] font-semibold text-text">Validate &amp; Compose Preview</h2>
            <p className="font-mono text-[11px] text-faint">{boardId}</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-1.5 text-[12px] text-muted">
              <span>Port base</span>
              <input aria-label="Port base" className="input w-24 font-mono text-[12px]" value={portInput} placeholder="default" onChange={(e) => setPortInput(e.target.value)} />
            </label>
            <button type="button" className="button-secondary" disabled={validateQuery.isFetching} onClick={() => runWithPort("validate")}>{validateQuery.isFetching ? "Validating…" : "Re-validate"}</button>
            <button type="button" className="button-primary" disabled={scaffoldQuery.isFetching} onClick={() => runWithPort("scaffold")}>{scaffoldQuery.isFetching ? "Loading preview…" : "Refresh preview"}</button>
            <button type="button" aria-label="Close validate and compose modal" className="button-secondary" onClick={onClose}><X className="size-3.5" aria-hidden="true" /></button>
          </div>
        </div>

        <div className="grid min-h-0 min-w-0 gap-4 overflow-y-auto p-5">
          {portError ? <Failure text={portError} /> : null}

          <section aria-label="Validation result" className="grid min-w-0 gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-[13px] font-semibold text-text">Validation</h3>
              {validateQuery.data ? <Chip tone={toneForStatus(validateQuery.data.verdict)}>{humanToken(validateQuery.data.verdict)}</Chip> : null}
              {parsedVal ? Object.entries(parsedVal.summary).map(([k, v]) => <Chip key={k} className="font-mono tabular-nums">{humanToken(k)}: {v}</Chip>) : null}
            </div>
            {!validateQuery.data && validateQuery.isError ? (
              <Failure text={eddErrorMessage(validateQuery.error, "Could not validate board.")} onRetry={() => void validateQuery.refetch()} />
            ) : !parsedVal ? (
              <p role="status" className="font-mono text-[11px] text-faint">Validating board…</p>
            ) : (
              <>
                {validateQuery.isError ? <Failure text={`Could not refresh validation: ${eddErrorMessage(validateQuery.error, "request failed")}`} onRetry={() => void validateQuery.refetch()} /> : null}
                {parsedVal.checks.length === 0 ? (
                  <p className="text-[12.5px] text-ok">No validation issues found.</p>
                ) : (
                  <ul className="divide-y divide-border-soft rounded-[10px] border border-border-soft bg-elev px-3">
                    {parsedVal.checks.map((check, i) => (
                      <li key={`${check.code || "check"}-${i}`} className="grid min-w-0 gap-1 py-2.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Chip tone={toneForStatus(check.severity)}>{check.severity}</Chip>
                          {check.category ? <Chip>{humanToken(check.category)}</Chip> : null}
                          <span className="text-[12.5px] text-text">{check.message}</span>
                        </div>
                        {check.fix_hint ? <p className="text-[11.5px] text-muted">{check.fix_hint}</p> : null}
                      </li>
                    ))}
                  </ul>
                )}
              </>
            )}
          </section>

          <section aria-label="Pull with CLI" className="grid min-w-0 gap-2 rounded-[10px] border border-border-soft bg-elev p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-[13px] font-semibold text-text">Pull locally with CLI</h3>
              <button type="button" className="button-secondary gap-1.5" onClick={() => void handleCopy("cli", pullCmd)}>
                {copiedKey === "cli" ? <Check className="size-3.5" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}
                {copiedKey === "cli" ? "Copied" : "Copy command"}
              </button>
            </div>
            <pre className="overflow-x-auto rounded-lg bg-bg px-3 py-2 font-mono text-[12px] text-text"><code>{pullCmd}</code></pre>
          </section>

          <section aria-label="Scaffold preview" className="grid min-w-0 gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-[13px] font-semibold text-text">Scaffold Preview</h3>
              {scaffold?.verdict ? <Chip tone={toneForStatus(scaffold.verdict)}>{humanToken(scaffold.verdict)}</Chip> : null}
              {scaffold?.portBase !== undefined ? <Chip className="font-mono tabular-nums">Port base: {scaffold.portBase}</Chip> : null}
              {scaffold?.totalBytes !== undefined ? <Chip className="font-mono tabular-nums">{formatBytes(scaffold.totalBytes)}</Chip> : null}
            </div>
            {!scaffoldQuery.data && scaffoldQuery.isError ? (
              <Failure text={eddErrorMessage(scaffoldQuery.error, "Could not preview scaffold.")} onRetry={() => void scaffoldQuery.refetch()} />
            ) : !scaffold ? (
              <p role="status" className="font-mono text-[11px] text-faint">Loading scaffold preview…</p>
            ) : (
              <>
                {scaffoldQuery.isError ? <Failure text={`Could not refresh scaffold preview: ${eddErrorMessage(scaffoldQuery.error, "request failed")}`} onRetry={() => void scaffoldQuery.refetch()} /> : null}
                {scaffold.services.length > 0 ? (
                  <div className="overflow-x-auto rounded-[10px] border border-border-soft">
                    <table className="w-full border-collapse text-left text-[12px]">
                      <thead className="bg-elev font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">
                        <tr><th className="px-3 py-2">Service</th><th className="px-3 py-2">Backing</th><th className="px-3 py-2">Port</th><th className="px-3 py-2">Seed</th></tr>
                      </thead>
                      <tbody className="divide-y divide-border-soft">
                        {scaffold.services.map((svc) => (
                          <tr key={svc.name}>
                            <td className="px-3 py-2 font-mono text-text">{svc.name}</td>
                            <td className="px-3 py-2 text-muted">{humanToken(svc.backing)}</td>
                            <td className="px-3 py-2 font-mono tabular-nums text-muted">{svc.port ?? "—"}</td>
                            <td className="px-3 py-2">{svc.seed_ready === undefined ? <span className="text-faint">—</span> : <Chip tone={svc.seed_ready ? "ok" : "warn"}>{svc.seed_ready ? "Ready" : "Needs seed"}</Chip>}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
                {scaffold.files.length > 0 ? (
                  <div className="grid min-w-0 gap-1.5">
                    <h4 className={EDD_LABEL}>Generated Files ({scaffold.files.length})</h4>
                    <ul className="max-h-48 divide-y divide-border-soft overflow-y-auto rounded-[10px] border border-border-soft bg-elev px-3">
                      {scaffold.files.map((file) => (
                        <li key={file} className="flex items-center justify-between gap-2 py-1.5 font-mono text-[11.5px]">
                          <span className="min-w-0 break-all text-text">{file}</span>
                          <span className="shrink-0 tabular-nums text-faint">{formatBytes(scaffold.fileSizes[file])}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {scaffold.seedPromptMarkdown ? (
                  <div className="grid min-w-0 gap-2">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h4 className={EDD_LABEL}>SEED_AGENT_PROMPT.md</h4>
                      <button type="button" className="button-secondary gap-1.5" onClick={() => void handleCopy("prompt", scaffold.seedPromptMarkdown)}>
                        {copiedKey === "prompt" ? <Check className="size-3.5" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}
                        {copiedKey === "prompt" ? "Copied" : "Copy prompt"}
                      </button>
                    </div>
                    <EddPaperMarkdown markdown={scaffold.seedPromptMarkdown} />
                  </div>
                ) : null}
              </>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
