import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { DatasetRequestError } from "@/data/dataset-client";
import * as client from "@/data/eval-planner-client";
import * as tracesClient from "@/data/traces-client";

import { EvalPlannerTraces, InlineTracePicker } from "./eval-planner-traces";

const WORKFLOW = "11111111-1111-4111-8111-111111111111";
const WORKFLOW_B = "22222222-2222-4222-8222-222222222222";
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
  expect(screen.queryByRole("status")).toBeNull();
  rerender(wrap("not-a-guid"));
  expect(screen.getByText("Choose a workflow to see its recorded sessions.")).toBeTruthy();
  expect(screen.queryByRole("status")).toBeNull();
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
  expect(await screen.findByRole("status")).toHaveTextContent("Loading recorded sessions…");
  await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
  resolveNext(sessions([]));
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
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
  vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(
    sessions([{ id: "s1", title: "Pick me" }, { id: "s2", title: "Other" }]),
  );
  const { onSelect } = page({ selectedSessionId: "s1" });
  const selected = await screen.findByRole("button", { name: "Pick me" });
  const other = screen.getByRole("button", { name: "Other" });
  expect(selected).toHaveAttribute("aria-pressed", "true");
  expect(selected).toHaveClass("text-accent", "font-medium");
  expect(other).toHaveAttribute("aria-pressed", "false");
  expect(other).toHaveClass("text-text");
  expect(other).not.toHaveClass("text-accent");
  await userEvent.click(selected);
  expect(onSelect).toHaveBeenCalledWith("s1");
  await userEvent.click(screen.getByRole("button", { name: "Clear selection" }));
  expect(onSelect).toHaveBeenCalledWith(null);
});

it("resets the search draft and committed query when workflowId changes", async () => {
  const search = vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(sessions([]));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Render the picker with the given workflow id. */
  const wrap = (workflowId: string) => (
    <QueryClientProvider client={queryClient}>
      <EvalPlannerTraces userId="user-1" workflowId={workflowId} onSelect={vi.fn()} />
    </QueryClientProvider>
  );
  const { rerender } = render(wrap(WORKFLOW));
  await waitFor(() => expect(search).toHaveBeenCalledTimes(1));

  await userEvent.type(screen.getByLabelText("Search recorded sessions"), "lane");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  await waitFor(() => expect(search).toHaveBeenCalledTimes(2));
  expect(search.mock.calls[1]?.[0]).toMatchObject({ workflow_id: WORKFLOW, q: "lane" });

  rerender(wrap(WORKFLOW_B));
  await waitFor(() => expect(search).toHaveBeenCalledTimes(3));
  expect(screen.getByLabelText("Search recorded sessions")).toHaveValue("");
  expect(search.mock.calls[2]?.[0].workflow_id).toBe(WORKFLOW_B);
  expect(search.mock.calls[2]?.[0].q).toBeUndefined();
});

it("draws session controls with the exact session, and removes them when a refresh fails", async () => {
  const search = vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(sessions([{ id: "trace_1", title: "main · run 1" }]));
  page({ sessionAction: (session) => <span>{`Use ${session.id} as ${session.title}`}</span> });
  expect(await screen.findByText("Use trace_1 as main · run 1")).toBeVisible();
  search.mockRejectedValue(new DatasetRequestError("no", 503));
  await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(screen.getByRole("button", { name: "main · run 1" })).toBeVisible();
  expect(screen.queryByText("Use trace_1 as main · run 1")).toBeNull();
});

it("loads owned workflows and recorded sessions in InlineTracePicker and retries failures", async () => {
  vi.spyOn(tracesClient, "fetchTraceFolders").mockResolvedValue([
    { folder_id: WORKFLOW, owner_id: "user-1", name: "Owned", created_at: "2027-01-01T00:00:00Z" },
    { folder_id: WORKFLOW_B, owner_id: "other", name: "Shared", created_at: "2027-01-01T00:00:00Z" },
  ]);
  const search = vi
    .spyOn(client, "searchEvalPlannerTraces")
    .mockRejectedValueOnce(new DatasetRequestError("down", 503))
    .mockResolvedValueOnce(sessions([{ id: "trace-9", title: "Run 9" }]));
  const onChange = vi.fn();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <InlineTracePicker userId="user-1" workflowId="" sessionId="" onChange={onChange} />
    </QueryClientProvider>,
  );
  const wfSelect = await screen.findByLabelText("Workflow for recorded session");
  expect(wfSelect).toHaveValue(WORKFLOW);
  expect(wfSelect.querySelectorAll("option")).toHaveLength(1);
  const retry = await screen.findByRole("button", { name: "Retry traces" });
  await userEvent.click(retry);
  const traceSelect = screen.getByLabelText("Pick a recorded session");
  await waitFor(() => expect(search).toHaveBeenCalledTimes(2));
  expect(await screen.findByRole("option", { name: /Run 9/ })).toBeInTheDocument();
  await userEvent.selectOptions(traceSelect, "trace-9");
  expect(onChange).toHaveBeenCalledWith({ workflowId: WORKFLOW, sessionId: "trace-9" });
});

it("does not silently select the first workflow when multiple owned workflows exist", async () => {
  vi.spyOn(tracesClient, "fetchTraceFolders").mockResolvedValue([
    { folder_id: WORKFLOW, owner_id: "user-1", name: "First", created_at: "2027-01-01T00:00:00Z" },
    { folder_id: WORKFLOW_B, owner_id: "user-1", name: "Second", created_at: "2027-01-01T00:00:00Z" },
  ]);
  const search = vi.spyOn(client, "searchEvalPlannerTraces").mockResolvedValue(sessions([]));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <InlineTracePicker userId="user-1" workflowId="" sessionId="" onChange={vi.fn()} />
    </QueryClientProvider>,
  );
  const wfSelect = await screen.findByLabelText("Workflow for recorded session");
  expect(wfSelect).toHaveValue("");
  expect(screen.getByRole("option", { name: "Choose a workflow…" })).toBeInTheDocument();
  expect(search).not.toHaveBeenCalled();
});
