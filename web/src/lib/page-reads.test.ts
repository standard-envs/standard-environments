import { renderHook } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { beacons } from "@/test/beacons";
import { resetVisibility, showDocument } from "@/test/visibility";

/** A fresh copy of the module, since its clock is the page's own and a test must start without one. */
async function freshModule() {
  vi.resetModules();
  return import("./page-reads");
}

/** Move the document to *url* the way a client navigation does. */
function visit(url: string) {
  window.history.pushState({}, "", url);
}

describe("markContent", () => {
  it("sends one page_load per navigation, hard on the first load and soft after a path change", async () => {
    const { markContent, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    markContent();
    markContent();
    expect(beacons()).toMatchObject([{ kind: "load", path: "/runs", view: null, nav: "hard" }]);

    visit("/settings?section=plugins");
    startNavigation();
    markContent();
    markContent();
    expect(beacons()).toHaveLength(2);
    expect(beacons()[1]).toMatchObject({ kind: "load", path: "/settings", view: "plugins", nav: "soft" });
  });

  it("counts a changed view of the same path as a navigation, and a changed sort as none", async () => {
    const { markContent, startNavigation } = await freshModule();
    visit("/benchmarks/custom/abc?view=leaderboard");
    startNavigation();
    markContent();
    visit("/benchmarks/custom/abc?view=leaderboard&sort=reward");
    startNavigation();
    markContent();
    expect(beacons()).toHaveLength(1);

    visit("/benchmarks/custom/abc?view=runs");
    startNavigation();
    markContent();
    expect(beacons()[1]).toMatchObject({ view: "runs", nav: "soft" });
  });

  it("times content from the page's own clock and splits a Zero page into its three parts", async () => {
    const { markConnected, markContent, markFirstRows, markToken, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    markToken();
    markConnected();
    markFirstRows();
    markContent();
    const [load] = beacons();
    for (const field of ["contentMs", "tokenMs", "connectedMs", "firstRowsMs"]) {
      expect(load[field], field).toEqual(expect.any(Number));
    }
    expect(load.contentMs as number).toBeGreaterThanOrEqual(load.firstRowsMs as number);
    expect(load.firstRowsMs as number).toBeGreaterThanOrEqual(load.connectedMs as number);
  });

  it("has null for the Zero parts on a page that never read from Zero", async () => {
    const { markContent, startNavigation } = await freshModule();
    visit("/settings");
    startNavigation();
    markContent();
    expect(beacons()[0]).toMatchObject({ tokenMs: null, connectedMs: null, firstRowsMs: null });
  });

  it("counts Zero events from before a soft navigation as already there, not as missing", async () => {
    const { markConnected, markContent, markToken, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    markToken();
    markConnected();
    visit("/benchmarks");
    startNavigation();
    markContent();
    expect(beacons()[0]).toMatchObject({ nav: "soft", tokenMs: 0, connectedMs: 0, firstRowsMs: null });
  });
});

describe("reportFallback", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("sends one line per page view, read and reason, and again after a navigation", async () => {
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    reportFallback("runs.list", "not-answering");
    reportFallback("runs.list", "not-answering");
    reportFallback("runs.list", "no-row");
    reportFallback("runs.active", "not-answering");
    expect(beacons()).toEqual([
      { kind: "fallback", path: "/runs", view: null, read: "runs.list", reason: "not-answering" },
      { kind: "fallback", path: "/runs", view: null, read: "runs.list", reason: "no-row" },
      { kind: "fallback", path: "/runs", view: null, read: "runs.active", reason: "not-answering" },
    ]);

    visit("/benchmarks");
    startNavigation();
    visit("/runs");
    startNavigation();
    reportFallback("runs.list", "not-answering");
    expect(beacons()).toHaveLength(4);
  });

  it("falls back once to a plain fetch, and never throws, when the browser throws", async () => {
    vi.mocked(navigator.sendBeacon).mockImplementation(() => { throw new TypeError("blocked"); });
    const send = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", send);
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    expect(() => reportFallback("runs.list", "no-url")).not.toThrow();
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0][1].keepalive).toBeFalsy();
  });

  it("falls back once to a plain fetch when the browser refuses to queue the report", async () => {
    vi.mocked(navigator.sendBeacon).mockReturnValue(false);
    const send = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", send);
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    reportFallback("runs.list", "no-url");
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith("/api/usage/page-reads", expect.objectContaining({ method: "POST" }));
    expect(send.mock.calls[0][1].keepalive).toBeFalsy();
    expect(JSON.parse(send.mock.calls[0][1].body)).toEqual({ kind: "fallback", path: "/runs", view: null, read: "runs.list", reason: "no-url" });
  });

  it("sends nothing by fetch when the browser queued the report", async () => {
    const send = vi.fn();
    vi.stubGlobal("fetch", send);
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    reportFallback("runs.list", "no-row");
    expect(beacons()).toHaveLength(1);
    expect(send).not.toHaveBeenCalled();
  });

  it("reports a refused fallback instead of losing it silently", async () => {
    vi.mocked(navigator.sendBeacon).mockReturnValue(false);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 401 })));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    reportFallback("runs.list", "no-url");
    await vi.waitFor(() => expect(warn).toHaveBeenCalledWith("Page-read report refused (401)."));
  });

  it("warns, and never throws, when the fallback fetch rejects", async () => {
    vi.mocked(navigator.sendBeacon).mockReturnValue(false);
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    expect(() => reportFallback("runs.list", "no-url")).not.toThrow();
    await vi.waitFor(() => expect(warn).toHaveBeenCalledWith("Page-read report could not be sent."));
  });

  it("warns, and never throws, when fetch itself throws", async () => {
    vi.mocked(navigator.sendBeacon).mockReturnValue(false);
    vi.stubGlobal("fetch", vi.fn(() => { throw new TypeError("blocked"); }));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { reportFallback, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    expect(() => reportFallback("runs.list", "no-url")).not.toThrow();
    expect(warn).toHaveBeenCalledWith("Page-read report could not be sent.");
  });
});

describe("a view switch", () => {
  it("is its own page view even when the new view marks content before the shell has seen the address move", async () => {
    const { markContent, startNavigation } = await freshModule();
    visit("/benchmarks/custom/abc?view=tasks");
    startNavigation();
    markContent();
    visit("/benchmarks/custom/abc?view=leaderboard");
    markContent();
    expect(beacons().map((body) => [body.path, body.view, body.nav])).toEqual([["/benchmarks/custom/abc", "tasks", "hard"], ["/benchmarks/custom/abc", "leaderboard", "soft"]]);
  });
});

describe("a page that stays mounted", () => {
  it("marks the next page view too when its content was already there", async () => {
    const { useMarkContent } = await freshModule();
    visit("/campaigns/first");
    const { rerender } = renderHook(() => useMarkContent(true));
    visit("/campaigns/second");
    rerender();
    rerender();
    expect(beacons().map((body) => [body.path, body.nav])).toEqual([["/campaigns/first", "hard"], ["/campaigns/second", "soft"]]);
  });

  it("reports a read that keeps its reason again for the next page view", async () => {
    const { useReportFallback } = await freshModule();
    visit("/benchmarks/custom/abc?view=leaderboard");
    const { rerender } = renderHook(() => useReportFallback("leaderboards.page", "no-url"));
    visit("/benchmarks/custom/abc?view=analyze");
    rerender();
    rerender();
    expect(beacons().map((body) => [body.view, body.read, body.reason])).toEqual([["leaderboard", "leaderboards.page", "no-url"], ["analyze", "leaderboards.page", "no-url"]]);
  });

  it("leaves a view kept mounted behind hidden unable to time the view that replaced it", async () => {
    const { ViewShown, startNavigation, useMarkContent } = await freshModule();
    let shown = true;
    visit("/benchmarks/custom/abc?view=prompts");
    const { rerender } = renderHook(() => useMarkContent(true), { wrapper: ({ children }) => createElement(ViewShown.Provider, { value: shown }, children) });
    shown = false;
    visit("/benchmarks/custom/abc?view=leaderboard");
    startNavigation();
    rerender();
    rerender();
    expect(beacons().map((body) => body.view)).toEqual(["prompts"]);

    shown = true;
    visit("/benchmarks/custom/abc?view=prompts");
    startNavigation();
    rerender();
    expect(beacons().map((body) => [body.view, body.nav])).toEqual([["prompts", "hard"], ["prompts", "soft"]]);
  });
});

describe("afterContent", () => {
  // Break: work run before the content mark, lost when the view marked before it was asked, or run after its undo.
  it("runs at the mark, at once when the view already marked, and never once undone", async () => {
    const { afterContent, markContent, startNavigation } = await freshModule();
    visit("/benchmarks/custom/held");
    startNavigation();
    const held = vi.fn();
    const undone = vi.fn();
    afterContent(held);
    afterContent(undone)();
    expect(held).not.toHaveBeenCalled();
    markContent();
    expect(held).toHaveBeenCalledOnce();
    expect(undone).not.toHaveBeenCalled();
    const late = vi.fn();
    afterContent(late);
    expect(late).toHaveBeenCalledOnce();
  });
});

describe("a hidden tab", () => {
  afterEach(() => { resetVisibility(); });

  it("sends no page_load when started hidden and later shown", async () => {
    showDocument("hidden");
    const { markContent, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    markContent();
    showDocument("visible");
    expect(beacons()).toHaveLength(0);
  });

  it("sends no page_load when started hidden and marked only after shown", async () => {
    showDocument("hidden");
    const { markContent, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    showDocument("visible");
    markContent();
    expect(beacons()).toHaveLength(0);
  });

  it("sends no page_load when hidden mid-load and shown", async () => {
    const { markContent, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    showDocument("hidden");
    showDocument("visible");
    markContent();
    expect(beacons()).toHaveLength(0);
  });

  it("reports a later visible soft navigation after a hidden view", async () => {
    showDocument("hidden");
    const { markContent, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    markContent();
    showDocument("visible");
    visit("/settings");
    startNavigation();
    markContent();
    expect(beacons()).toHaveLength(1);
    expect(beacons()[0]).toMatchObject({ kind: "load", path: "/settings", nav: "soft" });
  });

  it("reports a normal visible load once", async () => {
    showDocument("visible");
    const { markContent, startNavigation } = await freshModule();
    visit("/runs");
    startNavigation();
    markContent();
    expect(beacons()).toHaveLength(1);
    expect(beacons()[0]).toMatchObject({ kind: "load", path: "/runs", nav: "hard" });
  });

  it("runs afterContent for a hidden tab without sending a page_load", async () => {
    showDocument("hidden");
    const { afterContent, markContent, startNavigation } = await freshModule();
    visit("/benchmarks/custom/held");
    startNavigation();
    const then = vi.fn();
    afterContent(then);
    markContent();
    expect(then).toHaveBeenCalledOnce();
    expect(beacons()).toHaveLength(0);
    showDocument("visible");
    expect(beacons()).toHaveLength(0);
  });
});

describe("queryView", () => {
  const refused = Object.assign(new Error("Not allowed"), { status: 403 });
  const blip = Object.assign(new Error("Server error"), { status: 500 });
  /** A `keepsData` predicate: a failed read keeps its data unless it was a 403 refusal. */
  const refusal = (error: unknown) => (error as { status?: number }).status !== 403;

  it.each([
    ["a read still pending", undefined, null, undefined, "loading"],
    ["a failed first read", undefined, blip, undefined, "failed"],
    ["a failed first read when failures keep cached data", undefined, blip, { keepsData: true }, "failed"],
    ["an empty answer", [], null, undefined, "content"],
    ["cached data and a failed reread", [], blip, undefined, "failed"],
    ["cached data and a failed reread that keeps it", [], blip, { keepsData: true }, "content"],
    ["cached data and a refusal that drops it", [], refused, { keepsData: refusal }, "failed"],
    ["cached data and an ordinary failure that keeps it", [], blip, { keepsData: refusal }, "content"],
  ] as const)("reads %s as the row names", async (_state, data, error, options, view) => {
    const { queryView } = await freshModule();
    expect(queryView({ data, error }, options)).toBe(view);
  });
});
