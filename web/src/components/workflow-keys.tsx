"use client";

import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import type { useApiKeys } from "@/data/api-keys-hooks";
import type { TraceFolder } from "@/data/traces-client";
import { API_BASE_URL } from "@/lib/api-base";
import { formatViewerDate } from "@/lib/utils";

const COPIED_MS = 1500;
// Review note (#4291): not new caps. The API already refuses a label over 100 characters or an
// expiry outside 1 to 365 days (schemas.py, ApiKeyCreate), and 90 days is ADR-0013's default.
export const DEFAULT_KEY_DAYS = 90;
export const MAX_KEY_LABEL_LENGTH = 100;
/** Pinned `standardenvs` version for `se workflow`; updated per `okf/runbooks/cli-pypi-release.md`. */
export const WORKFLOW_CLI_VERSION = "0.2.3";

/** A new key's secret, held in memory only until the owner has copied it. */
export interface ShownWorkflowKey {
  readonly workflowName: string;
  readonly key: string;
  readonly reachesModels: boolean;
  readonly gatewayBaseUrl: string | null;
}

/** Derive the public `/api/ge` base address from the current page origin. */
export function workflowApiBaseUrl(): string {
  // Review note (#4291): no hydration mismatch. Only a mounted Setup panel calls this, and a panel
  // renders only after a click or a create, so never on the server or in the first render.
  return typeof window === "undefined"
    ? API_BASE_URL
    : `${window.location.origin}${API_BASE_URL}`;
}

/** Quote *text* as one shell word, or leave it as typed when it needs no quotes. */
function shellWord(text: string): string {
  return /^[\w.-]+$/.test(text) ? text : `'${text.replaceAll("'", "'\\''")}'`;
}

/** Build the two terminal commands, each of which prompts for an API key; a blank *lane* is left out. */
export function buildWorkflowTerminalCommands(workflowId: string, lane: string): string {
  const name = lane.trim();
  return `se auth --url ${workflowApiBaseUrl()}\nse workflow connect ${workflowId}${name ? ` --lane ${shellWord(name)}` : ""}`;
}

/** Build an install-only prompt for Claude Code that never contains or asks for the key. */
export function buildWorkflowSetupPrompt(workflowId: string): string {
  // Review note (#4291): a checkout naming your workflow does send with your saved key, with no new
  // connect. `se` decides that, not this prompt (ADR-0079: the project file holds only the id and is
  // safe to commit). Whether `se` should ask once per checkout is still undecided.
  return [
    `Install live tracing for Standard Environments workflow ${workflowId} by running only these commands:`,
    `1. uv tool install standardenvs==${WORKFLOW_CLI_VERSION}`,
    "2. claude plugin marketplace add standard-envs/live-traces",
    "3. claude plugin install live-traces",
    "",
    "Do not ask me for my API key in chat. I will run `se auth` and `se workflow connect` in my own terminal.",
    "When the installs finish, tell me to restart Claude Code so the new plugin loads.",
  ].join("\n");
}

/** Small clipboard button that says briefly whether the write resolved. */
export function CopyButton({ text, label }: { readonly text: string; readonly label: string }) {
  const [outcome, setOutcome] = useState<"Copied" | "Copy failed" | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (timerRef.current !== null) clearTimeout(timerRef.current);
  }, []);

  /** Copy *text* to the clipboard and reset the confirmation state after a short delay. */
  async function handleCopy() {
    let next: "Copied" | "Copy failed" = "Copied";
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      next = "Copy failed";
    }
    setOutcome(next);
    if (timerRef.current !== null) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setOutcome(null), COPIED_MS);
  }

  return (
    <Button type="button" size="sm" onClick={() => void handleCopy()}>
      {outcome ?? label}
    </Button>
  );
}

/** Bring a new key's notice into view: the row that asked for it can be far below. */
function revealNotice(node: HTMLDivElement | null) {
  node?.scrollIntoView?.({ block: "nearest" });
}

/** The one-time notice for a new workflow key, worded as Settings -> API keys words it. */
export function OneTimeKeyNotice({
  shownKey,
  onDismiss,
}: {
  readonly shownKey: ShownWorkflowKey;
  readonly onDismiss: () => void;
}) {
  return (
    <div ref={revealNotice} role="status" className="space-y-1.5 border-b border-warn bg-warn-dim px-4 py-3 text-[12px]">
      <p className="text-warn">{`Copy this key for ${shownKey.workflowName} now. It is not shown again.`}</p>
      <div className="flex flex-wrap items-center gap-2">
        <code className="min-w-0 flex-1 break-all rounded bg-surface px-2 py-1 font-mono text-[11.5px]">
          {shownKey.key}
        </code>
        <CopyButton text={shownKey.key} label="Copy key" />
      </div>
      {!shownKey.reachesModels && shownKey.gatewayBaseUrl ? (
        <p className="text-err">
          This key works for the command line but could not be set up to call models. Revoke it and create another.
        </p>
      ) : null}
      <Button type="button" size="sm" onClick={onDismiss}>I have copied it</Button>
    </div>
  );
}

/** Button and inline form that names a workflow for AgentTraces to create. */
export function CreateWorkflowForm({
  pending,
  keyBusy,
  onCreate,
}: {
  readonly pending: boolean;
  readonly keyBusy: boolean;
  /** Resolves false when another request holds the key slot; rejects when the workflow is not created. */
  readonly onCreate: (name: string) => Promise<boolean>;
}) {
  const inputId = useId();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);

  /** Submit the trimmed name, and close the form once its workflow exists. */
  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setError("Enter a workflow name.");
      return;
    }
    setError(null);
    try {
      // Review note (#4291): no person reaches this silent return. Create is disabled while another
      // key is held, which blocks Enter too; only two submits in one tick get here.
      if (!(await onCreate(trimmed))) return;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not create workflow.");
      return;
    }
    setName("");
    setOpen(false);
  }

  if (!open) {
    return (
      <Button
        type="button"
        variant="primary"
        size="sm"
        disabled={keyBusy}
        onClick={() => { setError(null); setOpen(true); }}
      >
        Create workflow
      </Button>
    );
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="flex flex-wrap items-end gap-2 border-b border-border-soft bg-surface/40 px-4 py-3 text-[12px]">
      <label htmlFor={inputId} className="grid gap-1 font-mono text-[11px] text-faint">
        Workflow name
        <input
          id={inputId}
          type="text"
          className="input h-8 w-56 max-w-full"
          placeholder="e.g. My research"
          disabled={pending}
          value={name}
          onChange={(event) => { setError(null); setName(event.target.value); }}
        />
      </label>
      <Button type="submit" variant="primary" disabled={keyBusy}>
        {pending ? "Creating…" : "Create"}
      </Button>
      <Button type="button" disabled={pending} onClick={() => { setError(null); setOpen(false); }}>
        Cancel
      </Button>
      {error ? <p role="alert" className="w-full font-mono text-[11.5px] text-err">{error}</p> : null}
    </form>
  );
}

/** Workflow id, optional lane, setup prompt, terminal commands, and keys. */
export function WorkflowSetupPanel({
  workflow,
  apiKeys,
  canWrite,
  now,
  keyBusy,
  keyPending,
  keyError,
  onCreateKey,
  onClose,
}: {
  readonly workflow: TraceFolder;
  readonly apiKeys: Pick<ReturnType<typeof useApiKeys>, "data" | "isLoading" | "isError">;
  readonly canWrite: boolean;
  readonly now: number;
  readonly keyBusy: boolean;
  readonly keyPending: boolean;
  readonly keyError: string | null;
  /** Resolves true once the key exists. */
  readonly onCreateKey: (label: string, expiresInDays: number) => Promise<boolean>;
  readonly onClose?: () => void;
}) {
  const labelId = useId();
  const daysId = useId();
  const laneId = useId();
  const [lane, setLane] = useState("");
  const [label, setLabel] = useState("");
  const [days, setDays] = useState(String(DEFAULT_KEY_DAYS));
  const parsedDays = Number(days);
  const validDays = days.trim() !== "" && Number.isInteger(parsedDays) && parsedDays >= 1 && parsedDays <= 365;

  const liveKeys = (apiKeys.data ?? []).filter(
    (key) =>
      key.workflowId === workflow.folder_id
      && key.revokedAt === null
      && (key.expiresAt === null || Date.parse(key.expiresAt) > now),
  );
  const terminalCommands = buildWorkflowTerminalCommands(workflow.folder_id, lane);
  const setupPrompt = buildWorkflowSetupPrompt(workflow.folder_id);

  /** Ask AgentTraces for the key, and clear the form once it exists. */
  async function handleCreateKey() {
    if (!(await onCreateKey(label.trim(), parsedDays))) return;
    setLabel("");
    setDays(String(DEFAULT_KEY_DAYS));
  }

  return (
    <div
      role="region"
      aria-label="Workflow setup"
      className="mt-2 space-y-3 rounded-md border border-border-soft bg-surface/50 p-3 text-[12px]"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">Workflow id</span>
        <code className="min-w-0 break-all rounded bg-elev px-2 py-0.5 font-mono text-[11.5px]">
          {workflow.folder_id}
        </code>
        <CopyButton text={workflow.folder_id} label="Copy id" />
        {onClose ? (
          <Button type="button" size="sm" className="ml-auto" onClick={onClose}>
            Close
          </Button>
        ) : null}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={laneId} className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
          Lane or process name (optional)
        </label>
        <input
          id={laneId}
          type="text"
          placeholder="default"
          className="input h-7 w-40 max-w-full"
          value={lane}
          onChange={(event) => setLane(event.target.value)}
        />
        <span className="font-mono text-[11px] text-muted">
          Groups this project&apos;s runs inside the workflow. It goes into the commands in step 2.
        </span>
      </div>

      {keyError ? <p role="alert" className="font-mono text-[11.5px] text-err">{keyError}</p> : null}

      <div className="space-y-1">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-mono text-[11px] text-muted">
            1. Paste this into Claude Code. It installs the tools and never contains your key.
          </span>
          <CopyButton text={setupPrompt} label="Copy prompt" />
        </div>
        <pre
          aria-label="Claude Code setup prompt"
          className="whitespace-pre-wrap break-words rounded bg-elev p-2 font-mono text-[11.5px]"
        >
          {setupPrompt}
        </pre>
      </div>

      <div className="space-y-1">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="min-w-0 flex-1 basis-64 font-mono text-[11px] text-muted">
            2. Run these in your own terminal, inside your project. se auth asks for an API key (from Settings → API keys, or this workflow&apos;s key); se workflow connect asks for this workflow&apos;s key:
          </span>
          <CopyButton text={terminalCommands} label="Copy commands" />
        </div>
        <pre
          aria-label="Your terminal commands"
          className="whitespace-pre-wrap break-all rounded bg-elev p-2 font-mono text-[11.5px]"
        >
          {terminalCommands}
        </pre>
      </div>

      <div className="space-y-2 border-t border-border-soft pt-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className="font-mono text-[11px] font-medium text-muted">Workflow keys</h4>
          <Link href="/settings?section=api-keys" className="font-mono text-[10.5px] text-accent hover:underline">
            Manage in Settings
          </Link>
        </div>
        {apiKeys.isLoading ? <p className="font-mono text-[11px] text-faint">Loading keys…</p> : null}
        {apiKeys.isError ? <p role="alert" className="font-mono text-[11px] text-err">Could not load your API keys.</p> : null}
        {!apiKeys.isLoading && !apiKeys.isError && liveKeys.length === 0 ? (
          <p className="font-mono text-[11px] text-faint">No active keys for this workflow.</p>
        ) : null}
        {liveKeys.length > 0 ? (
          <ul className="divide-y divide-border-soft">
            {liveKeys.map((key) => (
              <li key={key.prefix} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5 font-mono text-[11px]">
                <span className="font-sans text-[12px] font-medium">{key.label ?? "unnamed"}</span>
                <code className="text-muted">{key.startsWith}…</code>
                <span className="text-faint">created {formatViewerDate(key.createdAt)}</span>
                <span className="text-faint">
                  {key.lastUsedAt ? `last used ${formatViewerDate(key.lastUsedAt)}` : "never used"}
                </span>
                {key.expiresAt ? <span className="text-faint">expires {formatViewerDate(key.expiresAt)}</span> : null}
              </li>
            ))}
          </ul>
        ) : null}

        {canWrite ? (
          <div className="flex flex-wrap items-end gap-2 pt-1">
            <label htmlFor={labelId} className="grid gap-1 font-mono text-[10.5px] text-faint">
              Key name
              <input
                id={labelId}
                type="text"
                maxLength={MAX_KEY_LABEL_LENGTH}
                placeholder="laptop"
                className="input h-7 w-40 max-w-full"
                value={label}
                onChange={(event) => setLabel(event.target.value)}
              />
            </label>
            <label htmlFor={daysId} className="grid gap-1 font-mono text-[10.5px] text-faint">
              Expires after (days)
              <input
                id={daysId}
                type="number"
                min="1"
                max="365"
                className="input h-7 w-28"
                value={days}
                onChange={(event) => setDays(event.target.value)}
              />
            </label>
            <Button
              type="button"
              size="sm"
              disabled={!label.trim() || !validDays || keyBusy}
              onClick={() => void handleCreateKey()}
            >
              {keyPending ? "Creating…" : "Create key"}
            </Button>
          </div>
        ) : (
          <p className="font-mono text-[11px] text-warn">Only accounts that can write can create a key.</p>
        )}
      </div>
    </div>
  );
}
