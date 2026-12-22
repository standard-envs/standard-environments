"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import type { ApiKey, CreatedApiKey } from "@/data/api-keys-client";
import { useCreateApiKey } from "@/data/api-keys-hooks";
import { createTraceFolder, traceKeys, type TraceFolder } from "@/data/traces-client";
import { API_BASE_URL } from "@/lib/api-base";
import { formatViewerDate } from "@/lib/utils";

const COPIED_MS = 1500;
const DEFAULT_KEY_DAYS = 90;
const MAX_KEY_LABEL_LENGTH = 100;

/** A newly minted key secret held in memory only until the owner dismisses it. */
export interface ShownWorkflowKey {
  readonly key: string;
  readonly prefix: string;
  readonly reachesModels: boolean;
  readonly gatewayBaseUrl: string | null;
}

/** Convert a key creation response into the one-time notice payload. */
export function toShownWorkflowKey(created: CreatedApiKey): ShownWorkflowKey {
  return {
    key: created.key,
    prefix: created.apiKey.prefix,
    reachesModels: created.reachesModels,
    gatewayBaseUrl: created.gatewayBaseUrl,
  };
}

/** Derive the public `/api/ge` base address from the current page origin. */
export function workflowApiBaseUrl(): string {
  return typeof window === "undefined"
    ? API_BASE_URL
    : `${window.location.origin}${API_BASE_URL}`;
}

/** Build the two terminal commands that prompt the user for the same SE key. */
export function buildWorkflowTerminalCommands(workflowId: string): string {
  return `se auth --url ${workflowApiBaseUrl()}\nse workflow connect ${workflowId}`;
}

/** Build an install-only prompt for Claude Code that never contains or asks for the key. */
export function buildWorkflowSetupPrompt(workflowId: string): string {
  return [
    `Install live tracing for Standard Environments workflow ${workflowId} by running only these commands:`,
    "1. uv tool install standardenvs",
    "2. claude plugin marketplace add standard-envs/live-traces",
    "3. claude plugin install live-traces",
    "",
    "Do not ask me for my API key in chat. I will run `se auth` and `se workflow connect` in my own terminal.",
    "When the installs finish, tell me to restart Claude Code so the new plugin loads.",
  ].join("\n");
}

/** Small clipboard button that flips briefly to "Copied" only after the write resolves. */
function CopyButton({ text, label }: { readonly text: string; readonly label: string }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (timerRef.current !== null) clearTimeout(timerRef.current);
  }, []);

  /** Copy *text* to the clipboard and reset the confirmation state after a short delay. */
  async function handleCopy() {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      return;
    }
    setCopied(true);
    if (timerRef.current !== null) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setCopied(false), COPIED_MS);
  }

  return (
    <Button type="button" size="sm" onClick={() => void handleCopy()}>
      {copied ? "Copied" : label}
    </Button>
  );
}

/** One-time key banner matching Settings -> API keys. */
function OneTimeKeyNotice({
  shownKey,
  onDismiss,
}: {
  readonly shownKey: ShownWorkflowKey;
  readonly onDismiss: () => void;
}) {
  return (
    <div role="status" className="space-y-1.5 rounded border border-border-soft bg-elev/60 p-2.5 text-[12px]">
      <p>Copy this key now. It is not shown again.</p>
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

/** Button and inline form to create a workflow and, when allowed, its first SE key. */
export function CreateWorkflowForm({
  userId,
  canWrite,
  existingKeys,
  onCreated,
}: {
  readonly userId: string;
  readonly canWrite: boolean;
  readonly existingKeys: readonly ApiKey[] | undefined;
  readonly onCreated: (workflow: TraceFolder, createdKey: CreatedApiKey | null, keyError: string | null) => void;
}) {
  const queryClient = useQueryClient();
  const createKey = useCreateApiKey(userId, existingKeys);
  const inputId = useId();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busyRef = useRef(false);

  /** Create the workflow first, then attempt its initial key for write-capable accounts. */
  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busyRef.current) return;
    const trimmed = name.trim();
    if (!trimmed) {
      setError("Enter a workflow name.");
      return;
    }
    busyRef.current = true;
    setPending(true);
    setError(null);
    let workflow: TraceFolder;
    try {
      workflow = await createTraceFolder(trimmed);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not create workflow.");
      busyRef.current = false;
      setPending(false);
      return;
    }
    void queryClient.invalidateQueries({ queryKey: traceKeys.folders(userId) });

    let createdKey: CreatedApiKey | null = null;
    let keyError: string | null = null;
    if (canWrite) {
      try {
        const keyLabel = workflow.name.trim().slice(0, MAX_KEY_LABEL_LENGTH) || "workflow";
        createdKey = await createKey.mutateAsync({
          label: keyLabel,
          expiresInDays: DEFAULT_KEY_DAYS,
          workflowId: workflow.folder_id,
        });
      } catch (cause) {
        keyError = cause instanceof Error ? cause.message : "Could not create an API key for this workflow.";
      }
    }

    setName("");
    setOpen(false);
    busyRef.current = false;
    setPending(false);
    onCreated(workflow, createdKey, keyError);
  }

  if (!open) {
    return (
      <Button type="button" variant="primary" size="sm" onClick={() => { setError(null); setOpen(true); }}>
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
      <Button type="submit" variant="primary" disabled={pending}>
        {pending ? "Creating…" : "Create"}
      </Button>
      <Button type="button" disabled={pending} onClick={() => { setError(null); setOpen(false); }}>
        Cancel
      </Button>
      {error ? <p role="alert" className="w-full font-mono text-[11.5px] text-err">{error}</p> : null}
    </form>
  );
}

/** Workflow id, optional one-time secret, terminal commands, Claude Code prompt, and keys. */
export function WorkflowSetupPanel({
  userId,
  workflow,
  allKeys,
  keysLoading,
  keysError,
  canWrite,
  now,
  shownKey,
  keyError,
  onKeyCreated,
  onDismissKey,
  onClose,
}: {
  readonly userId: string;
  readonly workflow: TraceFolder;
  readonly allKeys: readonly ApiKey[] | undefined;
  readonly keysLoading: boolean;
  readonly keysError: boolean;
  readonly canWrite: boolean;
  readonly now: number;
  readonly shownKey: ShownWorkflowKey | null;
  readonly keyError: string | null;
  readonly onKeyCreated: (created: CreatedApiKey) => void;
  readonly onDismissKey: () => void;
  readonly onClose?: () => void;
}) {
  const createKey = useCreateApiKey(userId, allKeys);
  const labelId = useId();
  const daysId = useId();
  const [label, setLabel] = useState("");
  const [days, setDays] = useState(String(DEFAULT_KEY_DAYS));
  const parsedDays = Number(days);
  const validDays = days.trim() !== "" && Number.isInteger(parsedDays) && parsedDays >= 1 && parsedDays <= 365;

  const liveKeys = (allKeys ?? []).filter(
    (key) =>
      key.workflowId === workflow.folder_id
      && key.revokedAt === null
      && (key.expiresAt === null || Date.parse(key.expiresAt) > now),
  );
  const terminalCommands = buildWorkflowTerminalCommands(workflow.folder_id);
  const setupPrompt = buildWorkflowSetupPrompt(workflow.folder_id);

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
          <Button type="button" size="sm" className="ml-auto" disabled={shownKey !== null} onClick={onClose}>
            Close
          </Button>
        ) : null}
      </div>

      {shownKey ? <OneTimeKeyNotice shownKey={shownKey} onDismiss={onDismissKey} /> : null}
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
          <span className="font-mono text-[11px] text-muted">
            2. Run these in your own terminal, inside your project. Enter the key in both:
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
        {keysLoading ? <p className="font-mono text-[11px] text-faint">Loading keys…</p> : null}
        {keysError ? <p role="alert" className="font-mono text-[11px] text-err">Could not load your API keys.</p> : null}
        {!keysLoading && !keysError && liveKeys.length === 0 ? (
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
                onChange={(event) => { if (!createKey.isPending) createKey.reset(); setLabel(event.target.value); }}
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
              // One unacknowledged secret at a time so a second create cannot replace the first.
              disabled={!label.trim() || !validDays || createKey.isPending || shownKey !== null}
              onClick={() => createKey.mutate(
                { label: label.trim(), expiresInDays: parsedDays, workflowId: workflow.folder_id },
                {
                  onSuccess: (created) => {
                    onKeyCreated(created);
                    setLabel("");
                    setDays(String(DEFAULT_KEY_DAYS));
                  },
                },
              )}
            >
              {createKey.isPending ? "Creating…" : "Create key"}
            </Button>
            {createKey.isError ? (
              <p role="alert" className="w-full font-mono text-[11px] text-err">
                {createKey.error instanceof Error ? createKey.error.message : "Could not create key."}
              </p>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}
