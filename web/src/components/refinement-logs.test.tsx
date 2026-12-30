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
