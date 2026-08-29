import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Page, TaskSummary } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as identityStore from "@/lib/identity-store";

import TasksPage from "./page";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, ...render(<TasksPage />, { wrapper: Wrapper }) };
}

function taskPage(offset: number, title: string): Page<TaskSummary> {
  return {
    items: [
      {
        id:
          offset === 0
            ? "138920ac-ccea-4887-b7f7-d8e53cd0d2f3"
            : "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        org: "acme",
        name: offset === 0 ? "page-zero" : "page-one",
        title,
        domain: "finance",
        state: "accepted",
        version: "1",
        updatedAt: "2026-08-21T12:00:00Z",
        criteriaCount: null,
        lastScore: null,
        provenance: "contributed",
      },
    ],
    total: 2,
    limit: 1,
    offset,
  };
}

function forkSuccessPayload() {
  return {
    draft_id: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
    base_task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    forked_from_digest: `sha256:${"a".repeat(64)}`,
    org: "acme",
    name: "my-private-fork",
    current: {
      revision_id: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
      sequence: 1,
      manifest_digest: `sha256:${"b".repeat(64)}`,
      harbor_digest: `sha256:${"c".repeat(64)}`,
    },
    contributor_id: "dev-contributor",
    updated_at: "2026-08-22T12:00:00Z",
    state: "draft",
    submission_id: null,
    author_run_status: "not_run",
  };
}

function forkSuccessResponse(status = 201): Response {
  return new Response(
    JSON.stringify(forkSuccessPayload()),
    { status, headers: { "content-type": "application/json" } },
  );
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  // Every render mounts the drafts strip's query; default it to empty so
  // task-list tests stay about the task list.
  vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([]);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  routerPush.mockReset();
});

describe("TasksPage", () => {
  it("keeps only the current bounded visible page", async () => {
    vi.spyOn(api, "fetchTaskList").mockImplementation(
      async (_devUserId, offset) =>
        offset === 0 ? taskPage(0, "Page zero") : taskPage(1, "Page one"),
    );
    const user = userEvent.setup();

    renderPage();

    expect(await screen.findByText("Page zero")).toBeInTheDocument();
    expect(screen.queryByText("Page one")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next page" }));
    expect(await screen.findByText("Page one")).toBeInTheDocument();
    expect(screen.queryByText("Page zero")).not.toBeInTheDocument();
    expect(screen.getByText("2 tasks")).toBeInTheDocument();
  });

  it("creates a blank draft and opens its workbench", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Mine"));
    const create = vi
      .spyOn(authoringApi, "createNewDraft")
      .mockResolvedValue({
        draftId: "7f9f0f9a-a9f9-4f6e-9a55-0d9f6a1b2c3d",
        revisionId: "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
        org: "dev-contributor",
        name: "my-first-task",
      });
    const user = userEvent.setup();

    renderPage();
    await screen.findByText("Mine");
    await user.click(screen.getByRole("button", { name: "New task" }));
    await user.type(
      screen.getByRole("textbox", { name: "name" }),
      "my-first-task",
    );
    await user.click(screen.getByRole("button", { name: "Create draft" }));

    expect(create).toHaveBeenCalledWith(
      "dev-contributor",
      "my-first-task",
      "",
      "dev-contributor",
      expect.anything(),
    );
    expect(routerPush).toHaveBeenCalledWith(
      "/tasks/drafts/7f9f0f9a-a9f9-4f6e-9a55-0d9f6a1b2c3d",
    );
  });


  it("lists the caller's drafts above the task table", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Mine"));
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([
      {
        draftId: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
        org: "acme",
        name: "half-built",
        state: "draft",
        updatedAt: "2026-08-26T12:00:00Z",
      },
    ]);

    renderPage();

    await screen.findByText("half-built");
    const link = screen.getByRole("link", { name: /half-built/ });
    expect(link).toHaveAttribute(
      "href",
      "/tasks/drafts/bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
    );
  });

  it("asks for the caller's own contributed tasks, not the corpus", async () => {
    // My Tasks: the corpus lives under /benchmarks. This page must always
    // narrow to the signed-in contributor's own authored work.
    const load = vi
      .spyOn(api, "fetchTaskList")
      .mockResolvedValue(taskPage(0, "Mine"));

    renderPage();
    await screen.findByText("Mine");

    expect(load).toHaveBeenCalledWith(
      "dev-contributor",
      0,
      50,
      expect.anything(),
      { contributorId: "dev-contributor", provenance: "contributed" },
    );
  });

  it("shows the benchmark org as author instead of Fork, and no status chip", async () => {
    // provenance: benchmark_reference — an imported task, never forked by
    // anyone at this org, and its wire `state` is an ingest default rather
    // than a meaningful review status.
    vi.spyOn(api, "fetchTaskList").mockResolvedValue({
      items: [
        {
          id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
          org: "apex-agents",
          name: "research-scenario1",
          title: "Research scenario 1",
          domain: "finance",
          state: "draft",
          version: "1",
          updatedAt: "2026-08-21T12:00:00Z",
          criteriaCount: null,
          lastScore: null,
          provenance: "benchmark_reference",
        },
      ],
      total: 1,
      limit: 50,
      offset: 0,
    });

    renderPage();

    await screen.findByText("Research scenario 1");
    expect(
      screen.queryByRole("button", { name: /Fork apex-agents/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("apex-agents")).toBeInTheDocument();
    expect(screen.queryByText("draft")).not.toBeInTheDocument();
  });

  it("keeps Fork and the status chip for a contributed task", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Page zero"));

    renderPage();

    expect(
      await screen.findByRole("button", { name: "Fork acme/page-zero" }),
    ).toBeInTheDocument();
    expect(screen.getByText("accepted")).toBeInTheDocument();
  });

  it("renders empty and failed source pages without fixture fallback", async () => {
    const load = vi.spyOn(api, "fetchTaskList").mockResolvedValue({
      items: [],
      total: 0,
      limit: 50,
      offset: 0,
    });

    const empty = renderPage();
    expect(
      await screen.findByText(/You haven't authored any tasks yet/),
    ).toBeInTheDocument();
    expect(screen.queryByText("EMR Intake Summarisation")).not.toBeInTheDocument();
    empty.unmount();

    load.mockRejectedValue(new Error("Task request failed with HTTP 503"));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Task request failed with HTTP 503",
    );
    expect(screen.queryByText("EMR Intake Summarisation")).not.toBeInTheDocument();
  });

  it("forks the exact selected server UUID and exposes the returned draft UUID", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Page zero"));
    const fetch = vi.fn().mockResolvedValue(forkSuccessResponse());
    vi.stubGlobal("fetch", fetch);
    const user = userEvent.setup();

    renderPage();
    expect(await screen.findByText("Page zero")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Fork acme/page-zero" }));
    await user.clear(screen.getByLabelText("Fork name"));
    await user.type(screen.getByLabelText("Fork name"), "my-private-fork");
    await user.click(screen.getByRole("button", { name: "Create fork" }));

    expect(
      await screen.findByText("bc5c2804-e7c5-416f-b13f-5b6e61ef25cd"),
    ).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(
      "http://localhost:8000/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3/fork",
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Dev-User": "dev-contributor",
        },
        body: JSON.stringify({ name: "my-private-fork" }),
        signal: expect.any(AbortSignal),
      },
    );
  });

  it("submits one fork while pending", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Page zero"));
    let resolveResponse!: (response: Response) => void;
    const fetch = vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveResponse = resolve;
        }),
    );
    vi.stubGlobal("fetch", fetch);
    const user = userEvent.setup();

    renderPage();
    await user.click(
      await screen.findByRole("button", { name: "Fork acme/page-zero" }),
    );
    const submit = screen.getByRole("button", { name: "Create fork" });
    await user.click(submit);

    expect(submit).toBeDisabled();
    await user.click(submit);
    expect(fetch).toHaveBeenCalledTimes(1);

    resolveResponse(forkSuccessResponse());
    expect(
      await screen.findByText("bc5c2804-e7c5-416f-b13f-5b6e61ef25cd"),
    ).toBeInTheDocument();
  });

  it("keeps fork conflicts beside the editable name", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Page zero"));
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            code: "authoring_conflict",
            detail: "That name belongs to a different source task",
          }),
          { status: 409 },
        ),
      )
      .mockResolvedValueOnce(forkSuccessResponse(200));
    vi.stubGlobal("fetch", fetch);
    const user = userEvent.setup();

    renderPage();
    await user.click(
      await screen.findByRole("button", { name: "Fork acme/page-zero" }),
    );
    await user.click(screen.getByRole("button", { name: "Create fork" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "That name belongs to a different source task",
    );
    expect(routerPush).not.toHaveBeenCalled();

    await user.clear(screen.getByLabelText("Fork name"));
    await user.type(screen.getByLabelText("Fork name"), "my-private-fork");
    await user.click(screen.getByRole("button", { name: "Create fork" }));
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("navigates only to the returned draft UUID", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(taskPage(0, "Page zero"));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(forkSuccessResponse()));
    const user = userEvent.setup();

    renderPage();
    await user.click(
      await screen.findByRole("button", { name: "Fork acme/page-zero" }),
    );
    await user.click(screen.getByRole("button", { name: "Create fork" }));

    await waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith(
        "/tasks/drafts/bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
      ),
    );
    expect(routerPush).toHaveBeenCalledTimes(1);
  });

  it("hides writes and ignores stale fork success in the response navigation gap", async () => {
    vi.spyOn(api, "fetchTaskList").mockImplementation(async (devUserId) =>
      devUserId === "dev-contributor"
        ? taskPage(0, "Page zero")
        : { items: [], total: 0, limit: 50, offset: 0 },
    );
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        status: 201,
        json: async () => {
          act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
          return forkSuccessPayload();
        },
      } satisfies Partial<Response>),
    );
    const user = userEvent.setup();

    renderPage();
    await user.click(
      await screen.findByRole("button", { name: "Fork acme/page-zero" }),
    );
    await user.click(screen.getByRole("button", { name: "Create fork" }));

    expect(await screen.findByText(/Read-only identity/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Fork acme/page-zero" }),
    ).not.toBeInTheDocument();
    expect(routerPush).not.toHaveBeenCalled();
  });
});
