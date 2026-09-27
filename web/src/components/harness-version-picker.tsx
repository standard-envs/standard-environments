import type { HarnessVersions } from "@/contracts";

/** The optional harness CLI release on one card; empty freezes the newest. */
export function HarnessVersionPicker({
  harness,
  index,
  versions,
  value,
  onChange,
}: {
  harness: string;
  index: number;
  versions: HarnessVersions;
  value: string | undefined;
  onChange: (version: string | undefined) => void;
}) {
  const id = `target-${index}-version`;
  const synced = versions.syncedAt
    ? new Date(versions.syncedAt).toLocaleString()
    : null;
  return (
    <div data-launch-step="version" className="grid min-w-0 gap-1">
      <label htmlFor={id} className="font-mono text-[10.5px] text-faint">
        Version
      </label>
      {versions.versions.length > 0 ? (
        <select
          id={id}
          aria-label={`${harness} version`}
          className="h-7 rounded-sm border border-border bg-bg px-2 font-mono text-[11px] text-muted"
          value={value ?? ""}
          onChange={(event) => onChange(event.target.value || undefined)}
        >
          <option value="">
            {`Newest (${versions.newestVersion}, frozen at launch)`}
          </option>
          {versions.versions.map((version) => (
            <option key={version} value={version}>
              {version}
            </option>
          ))}
          {value && !versions.versions.includes(value) ? (
            <option value={value}>{`${value} (older than the list)`}</option>
          ) : null}
        </select>
      ) : (
        <span className="font-mono text-[11px] text-muted">
          Release list unavailable; this run installs the newest release.
        </span>
      )}
      {synced ? (
        <span className="font-mono text-[10px] text-faint">
          releases as of {synced}
        </span>
      ) : null}
    </div>
  );
}
