import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as benchmarks from "@/data/custom-benchmarks-client";
import * as skill from "@/data/skill2env-client";
import { Skill2EnvTaskActions, TrialSelectionCheckbox } from "./skill2env-task-actions";

vi.mock("@/data/real", () => ({ listTrials: () => [{
  id: "corpus-trial", taskId: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3", taskDigest: null,
  agent: "corpus-only", model: null, reward: null, stepCount: null, toolCallCount: null,
  startedAt: null, finishedAt: "2026-10-01T12:00:00Z", costUsd: null, exceptionType: null,
}] }));
const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const digest = `sha256:${"a".repeat(64)}`;

/** Returns distinct production UUIDs across every page. */
function id(index: number) {
  return `00000000-0000-4000-8000-${index.toString(16).padStart(12, "0")}`;
}

/** Supplies list endpoint rows, including unfinished trials. */
function trial(index: number, completed = true) {
  return { trial_id: id(index), task_id: taskId, agent_name: `agent-${index}`,
    model_name: null as string | null, exception_type: null, started_at: null,
    finished_at: completed ? "2026-10-01T12:00:00Z" : null, cost_usd: null };
}

/** Constructs the actual server pagination envelope. */
function page(items: ReturnType<typeof trial>[], offset: number, total: number, limit = 50) {
  return { items, offset, total, limit };
}

/** Renders one exact task with independent query state and manual retries. */
function renderActions() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<QueryClientProvider client={client}>
    <Skill2EnvTaskActions taskId={taskId} digest={digest} name="task" userId="owner" canWrite />
  </QueryClientProvider>);
}

/** Opens trial selection after the owner request query resolves. */
async function openSelection() {
  const user = userEvent.setup();
  const open = await screen.findByRole("button", { name: "Request sharing" });
  await waitFor(() => expect(open).toBeEnabled());
  await user.click(open);
  await user.click(screen.getByRole("checkbox", { name: "Include selected completed trials" }));
  return user;
}

/** Selects one completed API trial by its visible label. */
function checkbox(index: number) {
  return screen.getByRole("checkbox", { name: new RegExp(`^agent-${index} ·`) });
}

/** Serves real client reads and captures actual sharing POST bodies. */
function apiPages(load: (offset: number, signal?: AbortSignal) => Promise<unknown>) {
  const posted: string[][] = [];
  const offsets: number[] = [];
  const fetch = vi.fn(async (input: string | URL | Request, options?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname.endsWith("/trials")) {
      expect(url.searchParams.get("task_id")).toBe(taskId);
      expect(url.searchParams.get("limit")).toBe("50");
      const offset = Number(url.searchParams.get("offset"));
      offsets.push(offset);
      return new Response(JSON.stringify(await load(offset, options?.signal ?? undefined)));
    }
    if (url.pathname.endsWith("/sharing-requests") && options?.method === "POST") {
      const ids = JSON.parse(String(options.body)).selected_trial_ids;
      posted.push(ids);
      return new Response(JSON.stringify({ request_id: "review", task_id: taskId, digest,
        status: "pending", selected_trial_ids: ids }));
    }
    throw new Error(`Unexpected API request ${input}`);
  });
  vi.stubGlobal("fetch", fetch);
  return { offsets, posted };
}

beforeEach(() => {
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(skill, "fetchSkillSharingRequests").mockResolvedValue([]);
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("loads older trials and submits deduplicated selections across pages", async () => {
  const api = apiPages(async (offset) => offset === 0
    ? page(Array.from({ length: 50 }, (_, n) => trial(n, n !== 49)), 0, 1051)
    : page([trial(0), trial(50), trial(51, false)], 50, 1051));
  renderActions();
  const user = await openSelection();
  await screen.findByRole("checkbox", { name: /^agent-0 ·/ });
  expect(screen.queryByText(/corpus-only/)).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: /^agent-49 ·/ })).not.toBeInTheDocument();
  await user.click(checkbox(0));
  expect(api.offsets).toEqual([0]);
  await user.click(screen.getByRole("button", { name: "Load more trials" }));
  await screen.findByRole("checkbox", { name: /^agent-50 ·/ });
  expect(screen.getAllByRole("checkbox", { name: /^agent-0 ·/ })).toHaveLength(1);
  expect(checkbox(0)).toBeChecked();
  expect(screen.queryByRole("checkbox", { name: /^agent-51 ·/ })).not.toBeInTheDocument();
  await user.click(checkbox(50));
  expect(api.offsets).toEqual([0, 50]);
  await user.click(screen.getByRole("button", { name: "Submit sharing request" }));
  await waitFor(() => expect(api.posted).toEqual([[id(0), id(50)]]));
});

it("labels a self-hosted trial by its bare model name, as every run list does", async () => {
  // self_hosted_canonical_model writes self-hosted/<server model id> as the trial's model_name.
  apiPages(async () => page([{ ...trial(0), model_name: "self-hosted/unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF" }], 0, 1));
  renderActions();
  await openSelection();
  expect(await screen.findByRole("checkbox", { name: /^agent-0 · NVIDIA-Nemotron-3\.5-Lightning-30B-A3B-GGUF ·/ })).toBeInTheDocument();
});

it("uses server limit even when the first page has no eligible trials", async () => {
  const api = apiPages(async (offset) => offset === 0
    ? page([trial(0, false)], 0, 26, 25) : page([trial(25)], 25, 26, 25));
  renderActions();
  const user = await openSelection();
  await screen.findByText("No completed trials for this version.");
  await user.click(screen.getByRole("button", { name: "Load more trials" }));
  await screen.findByRole("checkbox", { name: /^agent-25 ·/ });
  expect(api.offsets).toEqual([0, 25]);
  expect(screen.queryByRole("button", { name: "Load more trials" })).not.toBeInTheDocument();
});

it("retains selections after next-page failure and retries the same cursor", async () => {
  let failed = false;
  const api = apiPages(async (offset) => {
    if (offset === 0) return page([trial(0)], 0, 51);
    if (!failed) { failed = true; throw new Error("page unavailable"); }
    return page([trial(50)], 50, 51);
  });
  renderActions();
  const user = await openSelection();
  await screen.findByRole("checkbox", { name: /^agent-0 ·/ });
  await user.click(checkbox(0));
  await user.click(screen.getByRole("button", { name: "Load more trials" }));
  await screen.findByRole("button", { name: "Retry trials" });
  expect(checkbox(0)).toBeChecked();
  await user.click(screen.getByRole("button", { name: "Retry trials" }));
  await screen.findByRole("checkbox", { name: /^agent-50 ·/ });
  expect(checkbox(0)).toBeChecked();
  expect(api.offsets).toEqual([0, 50, 50]);
});

it("aborts an in-flight later page when task actions unmount", async () => {
  let later: AbortSignal | undefined;
  apiPages(async (offset, signal) => {
    if (offset === 0) return page([trial(0)], 0, 51);
    later = signal;
    return new Promise((_resolve, reject) => signal?.addEventListener("abort", () =>
      reject(new DOMException("Aborted", "AbortError"))));
  });
  const view = renderActions();
  const user = await openSelection();
  await screen.findByRole("checkbox", { name: /^agent-0 ·/ });
  await user.click(screen.getByRole("button", { name: "Load more trials" }));
  await waitFor(() => expect(later).toBeDefined());
  view.unmount();
  expect(later?.aborted).toBe(true);
});

it("selects across pages and submits a replacement", /** Retain and replace selections across page boundaries. */ async () => {
  const api = apiPages(/** Serve the requested page of completed trials. */ async (offset) => page(
    Array.from({ length: Math.min(50, 51 - offset) }, /** Build the trial at this offset. */ (_, n) => trial(offset + n)), offset, 51));
  renderActions();
  const user = await openSelection();
  await screen.findByRole("checkbox", { name: /^agent-0 ·/ });
  await user.click(checkbox(0));
  await user.click(checkbox(1));
  await user.click(screen.getByRole("button", { name: "Load more trials" }));
  await screen.findByRole("checkbox", { name: /^agent-50 ·/ });
  await user.click(checkbox(0));
  await user.click(checkbox(50));
  await user.click(screen.getByRole("button", { name: "Submit sharing request" }));
  await waitFor(/** Wait for the sharing request to reach the API. */ () => expect(api.posted).toHaveLength(1));
  expect(api.posted[0]).toEqual([id(1), id(50)]);
  expect(api.offsets).toEqual([0, 50]);
});

it("disables another trial at the limit until a selected trial is removed", /** Exercise the checkbox at the server limit without a thousand UI clicks. */ () => {
  const submit = vi.fn();
  const full = Array.from({length: 1000}, /** Name each selected trial. */ (_, index) => id(index));
  /** Render the same checkbox the sharing form uses with an existing selection. */
  function SelectionAtLimit() {
    const [ids, setIds] = useState(full);
    return <>
      <label>Selected trial<TrialSelectionCheckbox trialId={id(0)} ids={ids} setIds={setIds} /></label>
      <label>Next trial<TrialSelectionCheckbox trialId={id(1000)} ids={ids} setIds={setIds} /></label>
      <button onClick={/** Capture the chosen IDs after replacement. */ () => submit(ids)}>Capture selection</button>
    </>;
  }
  render(<SelectionAtLimit />);
  const selected = screen.getByRole("checkbox", { name: "Selected trial" });
  const next = screen.getByRole("checkbox", { name: "Next trial" });
  expect(selected).toBeChecked();
  expect(next).toBeDisabled();
  fireEvent.click(selected);
  expect(next).toBeEnabled();
  fireEvent.click(next);
  expect(next).toBeChecked();
  fireEvent.click(screen.getByRole("button", {name: "Capture selection"}));
  expect(submit).toHaveBeenCalledOnce();
  expect(submit.mock.calls[0][0]).toHaveLength(1000);
  expect(submit.mock.calls[0][0]).toContain(id(1000));
  expect(submit.mock.calls[0][0]).not.toContain(id(0));
});
