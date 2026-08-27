/**
 * Hand a fetched blob to the browser as a file (ticket 140.C2).
 *
 * A plain `<a href>` to the API cannot carry the identity header, so it would
 * download as whatever principal the server defaults to rather than as the one
 * the switcher shows (principal ruling, 2026-08-27). Hence fetch-then-save.
 */
export function saveBlob(filename: string, blob: Blob): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = "noopener";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}
