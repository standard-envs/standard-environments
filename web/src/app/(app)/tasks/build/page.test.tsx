import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as qa from "@/data/task-qa-client";
import BuildBenchmarkPage from "./page";

const capabilities = vi.hoisted(() => ({ isAdmin: true, canWrite: true }));

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "admin" }, capabilities }),
}));
vi.mock("@/data/custom-benchmark-leaderboard", /** The real module with only the summary read mocked, so the schemas other modules import stay defined. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/custom-benchmark-leaderboard")>(),
  fetchLeaderboardGroupsSummary: vi.fn(),
}));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/task-qa-client")>(),
  qaRequest: vi.fn(),
  qaStream: vi.fn(() => vi.fn()),
}));

/** A builder conversation as the session read returns it. */
const row: qa.QaSession = {
  session_id: "chat",
  title: "Benchmark builder",
  plugin_title: "Benchmark builder",
  evidence: false,
  built_benchmark_id: null,
  context: { task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: [] },
  context_revision: 1,
  status: "idle",
  model: "codex",
  error: null,
  turns: [],
  proposals: [{
    kind: "benchmark_picks",
    proposal_id: "list",
    turn_id: null,
    status: "proposed",
    picks: [{ task_id: "one", name: "acme/ledger", title: "Ledger", benchmark: "finance-work", reason: "Fits", required_keys: [] }],
    keep: [],
    benchmark: {
      name: "Ledger work",
      description: "Ledger tasks.",
      domain_keys: [],
      capability_keys: [],
      environment_keys: [],
      tags: [],
    },
    build: {},
  }],
  cursor: 0,
  artifacts: [],
};

/** Render the page under a fresh query cache. */
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}><BuildBenchmarkPage /></QueryClientProvider>,
  );
}

/** Calls the page made to one path prefix. */
function calls(prefix: string) {
  return vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path.startsWith(prefix));
}

beforeEach(() => {
  localStorage.clear();
  capabilities.isAdmin = true;
  capabilities.canWrite = true;
  vi.mocked(qa.qaRequest).mockReset();
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method) => {
    if (path === "/sessions" && method === "POST") return row;
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    return row;
  });
});

describe("the builder page", () => {
  it.each([
    ["a non-admin", { isAdmin: false, canWrite: true }],
    ["an account that cannot write", { isAdmin: true, canWrite: false }],
  ])("is closed to %s", async (_label, held) => {
    Object.assign(capabilities, held);

    mount();

    expect(screen.getByRole("alert")).toHaveTextContent("for admins for now");
    expect(qa.qaRequest).not.toHaveBeenCalled();
  });

  it("hydrates the server's markup when a chat was saved in this browser", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const page = <QueryClientProvider client={client}><BuildBenchmarkPage /></QueryClientProvider>;
    const container = document.body.appendChild(document.createElement("div"));
    container.innerHTML = renderToString(page);
    localStorage.setItem("ge.task-qa:admin:benchmark-builder", "chat");
    const onRecoverableError = vi.fn();

    const root = await act(async () => hydrateRoot(container, page, { onRecoverableError }));

    expect(onRecoverableError).not.toHaveBeenCalled();
    await waitFor(() => expect(calls("/sessions/chat").length).toBeGreaterThan(0));
    await act(async () => root.unmount());
    container.remove();
  });

  it("reads and starts only builder chats", async () => {
    mount();

    await userEvent.click(await screen.findByRole("button", { name: "Start conversation" }));

    await waitFor(() => expect(calls("/sessions?")[0][0]).toContain("plugin=benchmark-builder"));
    await waitFor(() => expect(calls("/sessions").some(([, method]) => method === "POST")).toBe(true));
    const [, , body] = calls("/sessions").find(([, method]) => method === "POST")!;
    expect(body).toMatchObject({ plugin: "benchmark-builder", benchmark_id: null });
  });

  it("keeps its last conversation apart from Task QA's", async () => {
    localStorage.setItem("ge.task-qa:admin:my-tasks", "task-qa-chat");
    localStorage.setItem("ge.task-qa:admin:benchmark-builder", "chat");

    mount();

    await waitFor(() => expect(calls("/sessions/chat").length).toBeGreaterThan(0));
    expect(calls("/sessions/task-qa-chat")).toEqual([]);
  });

  it("never says a chat with no evidence is reading evidence", async () => {
    localStorage.setItem("ge.task-qa:admin:benchmark-builder", "chat");
    const turn = {
      turn_id: "turn", message: "Measure ledger work", answer: "", status: "running",
      context_revision: 1, usage: {}, evidence: [], feedback: null,
    };
    vi.mocked(qa.qaRequest).mockImplementation(async (path) => (path.startsWith("/sessions?")
      ? { items: [], next_offset: null }
      : { ...row, status: "running", proposals: [], turns: [turn] }));
    vi.mocked(qa.qaStream).mockImplementationOnce((_id, _cursor, onEvent) => {
      onEvent({ sequence: 1, kind: "activity", turn_id: "turn", payload: {} } as Parameters<typeof onEvent>[0]);
      return vi.fn();
    });

    mount();

    expect(await screen.findByText("Working…")).toBeInTheDocument();
    expect(screen.getByText("Benchmark builder is working…")).toBeInTheDocument();
    expect(screen.queryByText(/evidence/)).not.toBeInTheDocument();
  });

  it("offers a plugin with evidence off no selection, refinement or prompt card", async () => {
    localStorage.setItem("ge.task-qa:admin:benchmark-builder", "chat");

    mount();

    expect(await screen.findByRole("region", { name: "Benchmark list: Ledger work" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Attached evidence" })).not.toBeInTheDocument();
    expect(screen.queryByRole("complementary", { name: "Task QA controls" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Message action" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Prompt proposal/)).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Message Benchmark builder" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Export conversation" })).toBeInTheDocument();
  });
});
