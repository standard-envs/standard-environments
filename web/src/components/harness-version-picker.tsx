import type { HarnessVersions } from "@/contracts";

/** The harness CLI release on one card; untouched, it shows the newest, which the launch pins. */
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
          className="h-7 rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted"
          value={value ?? versions.newestVersion ?? versions.versions[0]}
          onChange={(event) => onChange(event.target.value)}
        >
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
