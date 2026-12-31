import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { RefinementLogs } from "./refinement-logs";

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
