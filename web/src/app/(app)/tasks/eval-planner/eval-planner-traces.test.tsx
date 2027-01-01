import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { DatasetRequestError } from "@/data/dataset-client";
import * as client from "@/data/eval-planner-client";

import { EvalPlannerTraces } from "./eval-planner-traces";

const WORKFLOW = "11111111-1111-4111-8111-111111111111";
const UNAVAILABLE = "Refinement is unavailable. Try again later.";

/** Render the picker inside a fresh query client. */
function page(props: Partial<Parameters<typeof EvalPlannerTraces>[0]> = {}) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onSelect = vi.fn();
  const view = render(
    <QueryClientProvider client={queryClient}>
      <EvalPlannerTraces userId="user-1" workflowId={WORKFLOW} onSelect={onSelect} {...props} />
    </QueryClientProvider>,
  );
  return { ...view, onSelect };
}

/** One traces response holding these rows. */
function sessions(rows: Record<string, unknown>[]) {
  return { format: 1 as const, sessions: rows };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("makes no request when the workflow id is blank or not a guid", async () => {
  const search = vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(sessions([]));
  const queryClient = new QueryClient();
  /** Render the same client with another workflow id. */
  const wrap = (workflowId: string) => (
    <QueryClientProvider client={queryClient}>
      <EvalPlannerTraces userId="user-1" workflowId={workflowId} onSelect={vi.fn()} />
    </QueryClientProvider>
  );
  const { rerender } = render(wrap("  "));
  expect(await screen.findByText("Choose a workflow to see its recorded sessions.")).toBeTruthy();
  rerender(wrap("not-a-guid"));
  expect(screen.getByText("Choose a workflow to see its recorded sessions.")).toBeTruthy();
  expect(search).not.toHaveBeenCalled();
  rerender(wrap(WORKFLOW));
  expect(await screen.findByText("No recorded sessions.")).toBeTruthy();
  expect(search).toHaveBeenCalledTimes(1);
});

it("loads on a valid workflow and searches only on submit", async () => {
  const search = vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(
    sessions([{ id: "s1", title: "First session" }, { title: "no id" }, { id: 7 }]),
  );
  page();
  expect(await screen.findByRole("button", { name: "First session" })).toBeTruthy();
  expect(screen.queryByText("no id")).toBeNull();
  expect(search).toHaveBeenCalledTimes(1);
  expect(search.mock.calls[0]?.[1]?.signal).toBeInstanceOf(AbortSignal);

  await userEvent.type(screen.getByLabelText("Search recorded sessions"), "lane");
  expect(search).toHaveBeenCalledTimes(1);
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(search).toHaveBeenCalledTimes(2);
  expect(search.mock.calls[1]?.[0]).toMatchObject({ workflow_id: WORKFLOW, q: "lane" });
});

it("clears the committed search", async () => {
  let resolveNext: (value: ReturnType<typeof sessions>) => void = () => {};
  const search = vi.spyOn(client, "searchEvalPlannerTraces").mockImplementation(
    () => new Promise((resolve) => { resolveNext = resolve; }),
  );
  page();
  await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
  resolveNext(sessions([]));
  await userEvent.type(screen.getByLabelText("Search recorded sessions"), "lane");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  await waitFor(() => expect(search).toHaveBeenCalledTimes(2));
  expect(search.mock.calls[1]?.[0]).toMatchObject({ q: "lane" });
  resolveNext(sessions([]));
  await userEvent.click(screen.getByRole("button", { name: "Clear" }));
  await waitFor(() => expect(search).toHaveBeenCalledTimes(3));
  expect(search.mock.calls[2]?.[0].q).toBeUndefined();
});

it("keeps the same search's rows on a failed refresh and retries a 503", async () => {
  const search = vi
    .spyOn(client, "searchEvalPlannerTraces")
    .mockResolvedValue(sessions([{ id: "s1", title: "Kept session" }]));
  page();
  expect(await screen.findByRole("button", { name: "Kept session" })).toBeTruthy();

  search.mockRejectedValue(new DatasetRequestError("down", 503));
  await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(UNAVAILABLE);
  expect(screen.getByRole("button", { name: "Kept session" })).toBeTruthy();

  search.mockResolvedValue(sessions([{ id: "s2", title: "After retry" }]));
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "After retry" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();

  search.mockRejectedValue(new DatasetRequestError("down", 500));
  await userEvent.type(screen.getByLabelText("Search recorded sessions"), "lane");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load recorded sessions.");
  expect(screen.queryByRole("button", { name: "After retry" })).toBeNull();
});

it("selects a session and clears the selection", async () => {
  vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(sessions([{ id: "s1", title: "Pick me" }]));
  const { onSelect } = page({ selectedSessionId: "s1" });
  await userEvent.click(await screen.findByRole("button", { name: "Pick me" }));
  expect(onSelect).toHaveBeenCalledWith("s1");
  await userEvent.click(screen.getByRole("button", { name: "Clear selection" }));
  expect(onSelect).toHaveBeenCalledWith(null);
});
