import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** Milliseconds under a second, seconds under a minute, then m:ss and, past an hour, h:mm:ss. */
export function formatDuration(ms: number): string {
  if (Math.round(ms) < 1000) return `${Math.round(ms)}ms`;
  if (ms < 59_950) return `${(ms / 1000).toFixed(1)}s`;
  const total = Math.round(ms / 1000);
  /** A clock field padded to two digits. */
  const two = (n: number) => String(n).padStart(2, "0");
  const hours = Math.floor(total / 3600), minutes = Math.floor(total / 60) % 60;
  return hours ? `${hours}:${two(minutes)}:${two(total % 60)}` : `${minutes}:${two(total % 60)}`;
}

/** A measured duration in seconds as `formatDuration` shows it; a dash when none was recorded. */
export function formatSeconds(seconds: number | null): string {
  return seconds == null ? "—" : formatDuration(seconds * 1000);
}

export function formatUsd(usd: number | null): string {
  // Null is a subscription-billed run: no metered cost exists to format.
  if (usd === null) return "subscription";
  return usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

/**
 * Byte counts as a manifest reports them. Binary units, because these are file
 * sizes read off a layer manifest rather than transfer rates.
 */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
}

/** Formats `value` in `timeZone` (default: the viewer's own) on a 24-hour clock. */
function viewerFormat(
  value: string,
  options: Intl.DateTimeFormatOptions,
  timeZone?: string,
): string {
  return new Intl.DateTimeFormat("en-CA", {
    ...options,
    hourCycle: "h23",
    timeZone: timeZone ?? Intl.DateTimeFormat().resolvedOptions().timeZone,
  })
    .format(new Date(value))
    .replace(",", "");
}

const DAY: Intl.DateTimeFormatOptions = { year: "numeric", month: "2-digit", day: "2-digit" };
const CLOCK: Intl.DateTimeFormatOptions = {
  hour: "2-digit",
  minute: "2-digit",
  timeZoneName: "short",
};

/** `2026-10-06 13:20 EDT` in the viewer's own time zone; `timeZone` is for tests. */
export function formatViewerTimestamp(value: string, timeZone?: string): string {
  return viewerFormat(value, { ...DAY, ...CLOCK }, timeZone);
}

/** `2026-10-06` in the viewer's own time zone. */
export function formatViewerDate(value: string, timeZone?: string): string {
  return viewerFormat(value, DAY, timeZone);
}

/** `13:20 EDT` in the viewer's own time zone. */
export function formatViewerTime(value: string, timeZone?: string): string {
  return viewerFormat(value, CLOCK, timeZone);
}

export function formatRelative(iso: string, now = Date.now()): string {
  const diff = now - new Date(iso).getTime();
  const mins = Math.round(diff / 60_000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}
