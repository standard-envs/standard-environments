import type { MouseEvent } from "react";

import { ApiRequestError } from "@/data/client";
import { responseErrorDetail } from "@/data/request-detail";
import { API_BASE_URL } from "@/lib/api-base";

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

/** Whether *href* points to this app's API bridge rather than an external host. */
export function isApiDownloadUrl(href: string): boolean {
  return href.startsWith(`${API_BASE_URL}/`);
}

/** Whether a click is an unmodified primary-button click safe to intercept. */
export function isPlainLeftClick(event: Pick<MouseEvent, "defaultPrevented" | "button" | "metaKey" | "ctrlKey" | "shiftKey" | "altKey">): boolean {
  return (
    !event.defaultPrevented &&
    event.button === 0 &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.shiftKey &&
    !event.altKey
  );
}

/** Keep only a safe single filename from a `Content-Disposition` header value. */
export function contentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const star = /filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i.exec(header);
  let raw: string | null = null;
  if (star?.[1]) {
    try {
      raw = decodeURIComponent(star[1].trim().replace(/^"(.*)"$/, "$1"));
    } catch {
      raw = null;
    }
  }
  if (!raw) {
    const quoted = /filename\s*=\s*"([^"]+)"/i.exec(header);
    const bare = /filename\s*=\s*([^;\s"]+)/i.exec(header);
    raw = quoted?.[1] ?? bare?.[1] ?? null;
  }
  if (!raw) return null;
  const cleaned = raw
    .replaceAll(/[\x00-\x1f\x7f]/g, "")
    .split(/[\\/]/)
    .at(-1)
    ?.trim();
  return cleaned || null;
}

interface WritableFileHandleLike {
  createWritable(): Promise<WritableStream<Uint8Array>>;
}

type SaveFilePicker = (options: {
  suggestedName?: string;
}) => Promise<WritableFileHandleLike>;

/** Stream *body* to a user-chosen file when supported, or return false on cancel or fallback. */
async function streamWithPicker(
  body: ReadableStream<Uint8Array>,
  filename: string,
): Promise<"saved" | "cancelled" | "fallback"> {
  const picker =
    typeof window === "undefined"
      ? undefined
      : (window as { showSaveFilePicker?: SaveFilePicker }).showSaveFilePicker;
  if (!picker) return "fallback";
  let handle: WritableFileHandleLike;
  try {
    // Review (2026-12-29), shown invalid: this bare call cannot throw "Illegal invocation".
    // A module calls it with `this` undefined, which Web IDL reads as the global object;
    // Chromium 160 ran it the same as `picker.call(window, ...)`.
    handle = await picker({ suggestedName: filename });
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === "AbortError") {
      await body.cancel().catch(() => {});
      return "cancelled";
    }
    if (
      cause instanceof DOMException &&
      (cause.name === "SecurityError" || cause.name === "NotAllowedError")
    ) {
      return "fallback";
    }
    await body.cancel().catch(() => {});
    throw cause;
  }
  let writable: WritableStream<Uint8Array>;
  try {
    writable = await handle.createWritable();
  } catch (cause) {
    await body.cancel().catch(() => {});
    throw cause;
  }
  await body.pipeTo(writable);
  return "saved";
}

/** Fetch one paid API download once, preserving error detail and streaming when supported. */
export async function savePaidDownload(
  url: string,
  fallbackFilename: string,
  signal?: AbortSignal,
): Promise<boolean> {
  const response = await fetch(url, { method: "GET", cache: "no-store", signal });
  if (!response.ok) {
    throw new ApiRequestError(
      await responseErrorDetail(response, `Download failed with HTTP ${response.status}`),
      response.status,
    );
  }
  const filename =
    contentDispositionFilename(response.headers.get("content-disposition")) ?? fallbackFilename;
  if (response.body) {
    const outcome = await streamWithPicker(response.body, filename);
    if (outcome === "saved") return true;
    if (outcome === "cancelled") return false;
  }
  saveBlob(filename, await response.blob());
  return true;
}
