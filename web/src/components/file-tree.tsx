import type { ManifestEntry } from "@/data/dataset-client";
import { formatBytes } from "@/lib/utils";

/**
 * A task's contents, rendered entirely from its layer manifest.
 *
 * Nothing here fetches: paths, sizes, modes, and digests are all the manifest
 * already says, which is what makes browsing a 480-task corpus cost nothing.
 * Pure props-in / DOM-out, so it is testable without a server and reusable by
 * the draft surfaces later.
 */

/** Sorted so a directory precedes its contents and siblings read alphabetically. */
function ordered(entries: readonly ManifestEntry[]): readonly ManifestEntry[] {
  return [...entries].sort((a, b) => a.path.localeCompare(b.path));
}

function depthOf(path: string): number {
  return path.split("/").length - 1;
}

function basename(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}

export function FileTree({ entries }: { entries: readonly ManifestEntry[] }) {
  const rows = ordered(entries);
  const files = rows.filter((entry) => !entry.directory);
  const directories = rows.length - files.length;
  const bytes = files.reduce((total, file) => total + (file.sizeBytes ?? 0), 0);

  if (rows.length === 0) {
    return (
      <p className="p-3.5 font-mono text-[11.5px] text-faint">
        The manifest describes no entries.
      </p>
    );
  }

  return (
    <div>
      <table className="w-full border-collapse text-[12.5px]">
        <thead>
          <tr className="border-b border-border-soft text-left">
            {["Path", "Mode", "Size", "Digest"].map((heading) => (
              <th key={heading} className="section-label px-3.5 py-2 font-semibold">
                {heading}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((entry) => (
            <tr
              key={entry.path}
              className="border-b border-border-soft hover:bg-elev"
            >
              <td className="px-3.5 py-1.5">
                <span
                  className="font-mono text-[12px]"
                  style={{ paddingLeft: `${depthOf(entry.path) * 14}px` }}
                  title={entry.path}
                >
                  <span className="mr-1.5 text-faint">
                    {entry.directory ? "▸" : "·"}
                  </span>
                  <span className={entry.directory ? "text-muted" : undefined}>
                    {basename(entry.path)}
                    {entry.directory ? "/" : ""}
                  </span>
                </span>
              </td>
              <td className="px-3.5 py-1.5 font-mono text-[11px] text-faint">
                {entry.mode ?? "—"}
              </td>
              <td className="px-3.5 py-1.5 text-right font-mono text-[11px] text-muted">
                {entry.sizeBytes === null ? "—" : formatBytes(entry.sizeBytes)}
              </td>
              <td className="px-3.5 py-1.5 font-mono text-[11px] text-faint">
                {entry.digest ? (
                  <span title={entry.digest}>{entry.digest.slice(0, 13)}…</span>
                ) : (
                  "—"
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="px-3.5 py-2 font-mono text-[11px] text-faint">
        {files.length} files · {directories} directories · {formatBytes(bytes)}
      </p>
    </div>
  );
}
