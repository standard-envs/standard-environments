import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useEffect, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

import { RefinementLogs, useRefinementLogs } from "./refinement-logs";

const workflowId = "f0000000-0000-4000-8000-000000000001";
const selector = { round_id: "shop-web-1" };
const empty = { format: 1, refinement_logs: { progress: [], activity: [] } };

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("distinguishes missing logs from an outage and retries only on request", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ detail: "Refinement logs not found" }, { status: 404 }))
    .mockResolvedValueOnce(Response.json({ detail: "Refinement is unavailable." }, { status: 503 }))
    .mockResolvedValueOnce(Response.json(empty));
  vi.stubGlobal("fetch", fetch);
  render(<RefinementLogs workflowId={workflowId} selector={selector} />);
  fireEvent.click(screen.getByRole("button", { name: "Logs" }));
  expect(await screen.findByText("Logs not found.")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load logs.");
  expect(fetch).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("No logs recorded yet.")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("keeps progress and Batch details visible when the browser cannot format a timestamp", async () => {
  const at = "2026-12-30T19:40:00+00:09:21";
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
    format: 1,
    refinement_logs: {
      progress: [{ phase: "plan", at, text: "Agent started" }],
      activity: [],
      batch: { state: "FAILED", created_at: "2026-12-30T19:39:00-0500", timestamps: { RUNNING: "unknown" } },
    },
  })));
  render(<RefinementLogs workflowId={workflowId} selector={selector} />);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Logs" })); });
  expect(screen.getByText("Agent started")).toBeVisible();
  expect(screen.getByText(at)).toBeVisible();
  expect(screen.getByText("FAILED")).toBeVisible();
  expect(screen.getByTitle("2026-12-30T19:39:00-0500")).toBeVisible();
  expect(screen.getByText("unknown")).toBeVisible();
});

it("ignores a delayed response after closing and reopening", { timeout: 900 }, async () => {
  const first = Promise.withResolvers<Response>();
  const fetch = vi.fn().mockReturnValueOnce(first.promise).mockResolvedValueOnce(Response.json(empty));
  vi.stubGlobal("fetch", fetch);
  render(<RefinementLogs workflowId={workflowId} selector={selector} />);
  const toggle = screen.getByRole("button", { name: "Logs" });
  fireEvent.click(toggle);
  expect(screen.getByRole("status")).toHaveTextContent("Loading logs");
  fireEvent.click(toggle);
  expect(screen.queryByRole("region")).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(toggle);
  expect(await screen.findByText("No logs recorded yet.")).toBeVisible();
  await act(async () => first.resolve(Response.json({
    format: 1, refinement_logs: { progress: [], activity: [{ phase: "build", text: "Old build" }] },
  })));
  expect(screen.queryByText("Old build")).toBeNull();
  expect(screen.getByText("No logs recorded yet.")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("renders the expanded terminal panel on bg-screen with a header bar holding Refresh", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(empty)));
  render(<RefinementLogs workflowId={workflowId} selector={selector} />);
  const toggle = screen.getByRole("button", { name: "Logs" });
  expect(toggle).toHaveClass("button-secondary", "h-8");
  fireEvent.click(toggle);
  expect(await screen.findByText("No logs recorded yet.")).toBeVisible();
  const panel = screen.getByRole("region", { name: "Refinement logs" });
  expect(panel).toHaveClass("bg-screen");
  const refresh = screen.getByRole("button", { name: "Refresh" });
  expect(refresh).toHaveClass("h-7", "min-h-7");
  expect(refresh.parentElement).toHaveTextContent("Refinement logs");
  expect(panel.querySelector(".max-h-96.overflow-y-auto")).not.toBeNull();
});

it.each([
  ["FAILED", "text-err"],
  ["SUCCEEDED", "text-ok"],
  ["DELETION_IN_PROGRESS", "text-text"],
] as const)("styles Cloud Batch state %s with %s", async (state, tone) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
    format: 1,
    refinement_logs: {
      progress: [],
      activity: [],
      batch: { state, created_at: "2026-12-30T19:39:00Z", timestamps: {} },
    },
  })));
  render(<RefinementLogs workflowId={workflowId} selector={selector} />);
  fireEvent.click(screen.getByRole("button", { name: "Logs" }));
  const badge = await screen.findByText(state);
  expect(badge).toHaveClass(tone);
  if (state === "DELETION_IN_PROGRESS") expect(badge).not.toHaveClass("text-err");
});

it("aborts an in-flight read on scope change without aborting a click started under the new scope", async () => {
  const signals: AbortSignal[] = [];
  const first = Promise.withResolvers<Response>();
  const second = Promise.withResolvers<Response>();
  const fetch = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
    signals.push(init!.signal!);
    return signals.length === 1 ? first.promise : second.promise;
  });
  vi.stubGlobal("fetch", fetch);

  /** Exercise `useRefinementLogs` across scope changes, optionally clicking before passive cleanup runs. */
  function Harness({ resetKey, clickOnLayout = false }: { resetKey: string; clickOnLayout?: boolean }) {
    const { trigger, panel } = useRefinementLogs(workflowId, selector, { resetKey });
    useLayoutEffect(() => {
      if (clickOnLayout) {
        const btn = document.querySelector<HTMLButtonElement>('button[aria-expanded]');
        btn?.click();
      }
    }, [resetKey, clickOnLayout]);
    return <div>{trigger}{panel}</div>;
  }

  const { rerender } = render(<Harness resetKey="run-1" />);
  fireEvent.click(screen.getByRole("button", { name: "Logs" }));
  expect(screen.getByRole("status")).toHaveTextContent("Loading logs");

  // Scope changes while run-1's read is pending, and a click fires under run-2 before run-1's passive cleanup.
  rerender(<Harness resetKey="run-2" clickOnLayout />);
  expect(signals).toHaveLength(2);
  expect(signals[0]!.aborted).toBe(true);
  expect(signals[1]!.aborted).toBe(false);

  await act(async () => {
    first.resolve(Response.json({ format: 1, refinement_logs: { progress: [], activity: [{ phase: "plan", text: "Stale run-1" }] } }));
    second.resolve(Response.json({ format: 1, refinement_logs: { progress: [], activity: [{ phase: "plan", text: "Fresh run-2" }] } }));
  });
  expect(screen.getByText("Fresh run-2")).toBeVisible();
  expect(screen.queryByText("Stale run-1")).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
});

it("never repopulates the new scope if the previous scope resolves before passive cleanup", async () => {
  const first = Promise.withResolvers<Response>();
  vi.stubGlobal("fetch", vi.fn(() => first.promise));

  /** Minimal split caller to exercise `resetKey` scope transitions before passive effects flush. */
  function Harness({ resetKey, onLayout, onEffect }: { resetKey: string; onLayout?: () => void; onEffect?: () => void }) {
    const { trigger, panel } = useRefinementLogs(workflowId, selector, { resetKey });
    useLayoutEffect(() => { onLayout?.(); }, [resetKey, onLayout]);
    useEffect(() => { onEffect?.(); }, [resetKey, onEffect]);
    return <div>{trigger}{panel}</div>;
  }

  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  try {
    await act(async () => { root.render(<Harness resetKey="run-1" />); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Logs" })); });
    expect(screen.getByRole("status")).toHaveTextContent("Loading logs");

    // Non-discrete commit outside act(): run-2 commits and resolves run-1's fetch during layout
    // so run-1's microtask settles before React's deferred passive cleanup aborts it.
    const previousActEnv = (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT;
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
    const passiveFlushed = Promise.withResolvers<void>();
    try {
      let resolved = false;
      root.render(<Harness
        resetKey="run-2"
        onLayout={() => {
          if (resolved) return;
          resolved = true;
          first.resolve(Response.json({
            format: 1,
            refinement_logs: { progress: [], activity: [{ phase: "plan", text: "Stale run-1 logs" }] },
          }));
        }}
        onEffect={() => passiveFlushed.resolve()}
      />);
      await passiveFlushed.promise;
    } finally {
      (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = previousActEnv;
    }
    await act(async () => {});

    expect(screen.queryByText("Stale run-1 logs")).toBeNull();
    expect(screen.queryByRole("region", { name: "Refinement logs" })).toBeNull();
  } finally {
    await act(async () => { root.unmount(); });
    host.remove();
  }
});
