import { describe, expect, it } from "vitest";

import {
  cn,
  formatBytes,
  formatDuration,
  formatSeconds,
  formatRelative,
  formatUsd,
  formatViewerDate,
  formatViewerTime,
  formatViewerTimestamp,
} from "./utils";

/**
 * These four are load-bearing: the transcript viewer renders every step's
 * duration and the run's cost through them, so a formatting change shows up
 * on every row of every trial.
 */

describe("cn", () => {
  it("resolves conflicting tailwind utilities to the last one", () => {
    expect(cn("px-2", "px-4")).toBe("px-4");
  });

  it("keeps non-conflicting utilities and drops falsy input", () => {
    expect(cn("flex", false && "hidden", undefined, "gap-2")).toBe("flex gap-2");
  });

  it("applies conditional objects like clsx", () => {
    expect(cn("base", { active: true, muted: false })).toBe("base active");
  });
});

describe("formatDuration", () => {
  it("renders sub-second durations in whole milliseconds", () => {
    expect(formatDuration(0)).toBe("0ms");
    expect(formatDuration(999)).toBe("999ms");
  });

  it("switches to seconds at exactly 1000ms", () => {
    expect(formatDuration(1000)).toBe("1.0s");
    expect(formatDuration(1460)).toBe("1.5s");
  });

  it("switches to m:ss at exactly 60s", () => {
    expect(formatDuration(60_000)).toBe("1:00");
    expect(formatDuration(125_400)).toBe("2:05");
    expect(formatDuration(825_627.599)).toBe("13:46");
  });

  it("carries rounded seconds across minute boundaries", () => {
    expect(formatDuration(59_949)).toBe("59.9s");
    expect(formatDuration(59_950)).toBe("1:00");
    expect(formatDuration(119_600)).toBe("2:00");
  });

  it("switches to h:mm:ss at exactly 60 minutes", () => {
    expect(formatDuration(3_599_400)).toBe("59:59");
    expect(formatDuration(3_599_600)).toBe("1:00:00");
    expect(formatDuration(3_725_000)).toBe("1:02:05");
    expect(formatDuration(97_385_000)).toBe("27:03:05");
  });

  it("rounds fractional milliseconds, carrying 999.5ms and up into seconds", () => {
    expect(formatDuration(412.3)).toBe("412ms");
    expect(formatDuration(999.4)).toBe("999ms");
    expect(formatDuration(999.6)).toBe("1.0s");
  });
});

describe("formatSeconds", () => {
  it("formats seconds as formatDuration does, and a missing value as a dash", () => {
    expect(formatSeconds(2_338.37)).toBe("38:58");
    expect(formatSeconds(42.5)).toBe("42.5s");
    expect(formatSeconds(null)).toBe("—");
  });
});

describe("formatUsd", () => {
  it("uses four decimals below a cent so sub-cent runs are not all $0.00", () => {
    expect(formatUsd(0)).toBe("$0.0000");
    expect(formatUsd(0.0042)).toBe("$0.0042");
    expect(formatUsd(0.009_99)).toBe("$0.0100");
  });

  it("uses two decimals from a cent up", () => {
    expect(formatUsd(0.01)).toBe("$0.01");
    expect(formatUsd(0.1842)).toBe("$0.18");
    expect(formatUsd(12.3456)).toBe("$12.35");
  });
});

describe("formatBytes", () => {
  it("keeps exact byte counts below a kibibyte", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(1023)).toBe("1023 B");
  });

  it("climbs binary units and drops the decimal past ten", () => {
    expect(formatBytes(1024)).toBe("1.0 KB");
    expect(formatBytes(20_480)).toBe("20 KB");
    expect(formatBytes(5 * 1024 * 1024)).toBe("5.0 MB");
    expect(formatBytes(3 * 1024 ** 4)).toBe("3.0 TB");
  });

  it("stops at the largest unit rather than inventing one", () => {
    expect(formatBytes(4096 * 1024 ** 4)).toBe("4096 TB");
  });
});

describe("formatRelative", () => {
  const now = Date.parse("2026-08-17T12:00:00.000Z");
  const ago = (ms: number) => new Date(now - ms).toISOString();

  it("collapses anything under a minute", () => {
    expect(formatRelative(ago(0), now)).toBe("just now");
    expect(formatRelative(ago(29_000), now)).toBe("just now");
  });

  it("reports minutes, then hours, then days", () => {
    expect(formatRelative(ago(42 * 60_000), now)).toBe("42m ago");
    expect(formatRelative(ago(5 * 3_600_000), now)).toBe("5h ago");
    expect(formatRelative(ago(3 * 86_400_000), now)).toBe("3d ago");
  });

  it("defaults `now` to the wall clock", () => {
    expect(formatRelative(new Date().toISOString())).toBe("just now");
  });
});

describe("viewer time zone", () => {
  const instant = "2026-10-06T17:20:00Z";

  it("shows a timestamp in the named zone with its abbreviation", () => {
    expect(formatViewerTimestamp(instant, "America/New_York")).toBe("2026-10-06 13:20 EDT");
    expect(formatViewerTimestamp(instant, "Asia/Kolkata")).toBe("2026-10-06 22:50 GMT+5:30");
  });

  it("puts a late-evening instant on the viewer's own day", () => {
    expect(formatViewerDate("2026-10-07T02:30:00Z", "America/New_York")).toBe("2026-10-06");
    expect(formatViewerDate("2026-10-07T02:30:00Z", "UTC")).toBe("2026-10-07");
  });

  it("shows a clock time with the zone", () => {
    expect(formatViewerTime(instant, "America/New_York")).toBe("13:20 EDT");
  });
});
