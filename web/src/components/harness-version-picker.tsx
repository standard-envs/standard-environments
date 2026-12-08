import { useId, useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";

import type { HarnessVersions } from "@/contracts";
import { refreshHarnessReleases } from "@/data/client";

// Review #2845: Code rule 2 requires docstrings on functions, methods and classes.
const requiredVersionHint = {
  comparison: "Enter a cataloged release for this comparison card.",
};

/** Reread every card for this harness after a refresh or an explicit retry. */
function rereadHarness(client: QueryClient, devUserId: string, harness: string) {
  return client.invalidateQueries({ queryKey: ["agents", devUserId, "models", harness] });
}

/** Retry a failed card read without changing its version. */
function RetryHarness({ harness, devUserId }: { harness: string; devUserId: string }) {
  const client = useQueryClient();
  return <button type="button" className="rounded-sm border border-accent px-2 py-1 text-xs text-accent"
    onClick={/** Reread this harness after a feed outage. */ () => void rereadHarness(client, devUserId, harness)}>Try again</button>;
}

/** Refresh this card even when the fetched release list did not change. */
function RefreshHarness({ harness, devUserId, disabled }: { harness: string; devUserId: string; disabled: boolean }) {
  const queryClient = useQueryClient();
  const [refreshing, setRefreshing] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  return <>
    <button type="button" className="rounded-sm border border-accent px-2 py-1 text-xs text-accent disabled:opacity-50" disabled={disabled || refreshing}
      onClick={/** Refresh this harness and reread its cards. */ async () => {
        setRefreshing(true);
        setRefreshError(null);
        try {
          await refreshHarnessReleases(harness);
          await rereadHarness(queryClient, devUserId, harness);
        } catch (error) {
          setRefreshError(error instanceof Error ? error.message : "Refresh failed");
        } finally {
          setRefreshing(false);
        }
      }}>{refreshing ? "Refreshing…" : "Refresh"}</button>
    {refreshError ? <span role="alert" className="text-xs text-err">{refreshError}</span> : null}
  </>;
}

/** The harness CLI release on one card; untouched, it shows the newest, which the launch pins. */
export function HarnessVersionPicker({
  harness,
  versions,
  value,
  error,
  retryable = false,
  pinRequiredFor,
  onChange,
  admin = false,
  devUserId,
  disabled = false,
}: {
  harness: string;
  versions: HarnessVersions;
  value: string | undefined;
  error?: string;
  retryable?: boolean;
  pinRequiredFor?: keyof typeof requiredVersionHint;
  onChange: (version: string | undefined) => void;
  admin?: boolean;
  devUserId?: string;
  disabled?: boolean;
}) {
  const id = useId();
  const [draft, setDraft] = useState<string | null>(null);
  const newest = versions.newestVersion ?? versions.versions[0];
  const hintId = versions.versions.length === 0 && !value ? `${id}-hint` : undefined;
  const errorId = error ? `${id}-error` : undefined;
  const description = [errorId, hintId].filter(Boolean).join(" ");
  const synced = versions.syncedAt
    ? new Date(versions.syncedAt).toLocaleString()
    : null;

  /** Commit a complete pick so model lookups don't run for each typed prefix. */
  function commit(text: string) {
    const version = text.trim() || undefined;
    setDraft(null);
    if (version !== value && (value !== undefined || version !== newest)) {
      onChange(version);
    }
  }

  return (
    <div data-launch-step="version" className="grid min-w-0 gap-1">
      <label htmlFor={id} className="font-mono text-[10.5px] text-faint">
        Version
      </label>
      <input
        id={id}
        type="text"
        list={`${id}-releases`}
        aria-label={`${harness} version`}
        aria-invalid={error ? true : undefined}
        aria-describedby={description || undefined}
        autoComplete="off"
        spellCheck={false}
        disabled={disabled}
        className="h-7 w-full max-w-48 rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted"
        value={draft ?? value ?? newest ?? ""}
        onChange={(event) => {
          const text = event.currentTarget.value;
          if (
            event.nativeEvent instanceof InputEvent &&
            event.nativeEvent.inputType === "insertReplacementText" &&
            versions.versions.includes(text)
          ) {
            commit(text);
          } else {
            setDraft(text);
          }
        }}
        onBlur={() => {
          if (draft !== null) commit(draft);
        }}
        onKeyDown={(event) => {
          if (draft !== null && event.key === "Enter" && !event.nativeEvent.isComposing) {
            event.preventDefault();
            event.currentTarget.blur();
          }
        }}
      />
      <datalist id={`${id}-releases`}>
        {versions.versions.map((version) => <option key={version} value={version} />)}
      </datalist>
      {hintId ? (
        <span id={hintId} className="font-mono text-[11px] text-muted">
          {pinRequiredFor
            ? requiredVersionHint[pinRequiredFor]
            : "Release list unavailable. The launch chooses the version."}
        </span>
      ) : null}
      {error ? (
        <span id={errorId} role="alert" className="font-mono text-[11px] text-err">
          {error}
        </span>
      ) : null}
      {retryable && !disabled && devUserId ? <RetryHarness harness={harness} devUserId={devUserId} /> : null}
      {admin && devUserId ? <RefreshHarness harness={harness} devUserId={devUserId} disabled={disabled} /> : null}
      {synced ? (
        <span className="font-mono text-[10px] text-faint">
          releases as of {synced}
        </span>
      ) : null}
    </div>
  );
}
