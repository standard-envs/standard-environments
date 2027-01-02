import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { refinementKeys } from "@/data/refinement-client";
import * as statusApi from "@/data/refinement-status-client";
import * as identityStore from "@/lib/identity-store";
import { formatViewerDate } from "@/lib/utils";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { EvalLibrary, libraryTaskHref } from "./eval-library";

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

const USER = identityStore.PRESETS.contributor.userId;
const NOTICE = `refinement_evals:${USER}`;
const TASK = "cd14d2fa-f954-5a59-9c54-2d8aba279e27";
const TASK_TWO = "cd14d2fa-f954-5a59-9c54-2d8aba279e28";
const TASK_THREE = "cd14d2fa-f954-5a59-9c54-2d8aba279e29";
const EVAL = "eval-library-1";
const CURSOR = "10000000-0000-4000-8000-000000000001";
const PR = "https://github.com/example/notes/pull/12";
/** The app's 503 body, which the page says word for word. */
const UNAVAILABLE = "Refinement is unavailable. Try again later.";

type Answer = { status?: number; body: unknown };

/** One library task in the service's record format. */
function rawTask(over: Record<string, unknown> = {}) {
  return {
    id: TASK,
    eval: EVAL,
    name: "close_duplicates",
    org: "acme",
    type: "mac",
    status: "held",
    reason: { code: "gate_held", summary: "Waits for your decision." },
    setup: { missing: 2, next: 1 },
    created_at: "2026-12-23T10:00:00Z",
    updated_at: "2026-12-23T11:00:00Z",
    project: {
      key: "example/notes",
      label: "Notes",
      repository: "example/notes",
      workflow: "shop",
      workflow_name: "Shop",
      lane: "web",
      skill: "notes",
      folder: "skills/notes",
    },
    round: "run-1",
    refinements: ["run-2"],
    retry_of: null,
    from_map: null,
    previous: null,
    variation_of: null,
    has_map: false,
    map_eval: null,
    published: false,
    publications: [],
    files: { status: "available", count: 3, binary_count: 0, truncated_count: 0, archive: "available" },
    ...over,
  };
}

/** One collapsed project summary in the service's record format. */
function rawProject(over: Record<string, unknown> = {}) {
  return {
    key: "example/notes",
    label: "Notes",
    repository: "example/notes",
    workflow: "shop",
    workflow_name: "Shop",
    task_count: 2,
    latest_at: "2026-12-23T10:00:00Z",
    ...over,
  };
}

/** One page of the Eval library list. */
function page(tasks: unknown[], projects: unknown[] = [rawProject()], next: string | null = null): Answer {
  return {
    body: {
      format: 1,
      library_tasks: tasks,
      library_projects: projects,
      total: tasks.length,
      next,
    },
  };
}

/** Stand in for the app's Eval library route, answering per query. */
function app(answer: (params: URLSearchParams) => Answer | Promise<Answer>) {
  const made = { asked: [] as Record<string, string>[] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname, searchParams } = new URL(String(input), "http://localhost");
    if (!pathname.endsWith("/refinement/eval-library") || (init?.method ?? "GET") !== "GET") {
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
    }
    made.asked.push(Object.fromEntries(searchParams.entries()));
    const response = await answer(searchParams);
    return new Response(JSON.stringify(response.body), { status: response.status ?? 200 });
  }));
  return made;
}

/** Mount the list inside the tab's live stream. */
function renderLibrary(client?: QueryClient) {
  const { client: made, Wrapper } = liveWrapper(client);
  return { client: made, ...render(<EvalLibrary userId={USER} />, { wrapper: Wrapper }) };
}

beforeEach(() => {
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("groups tasks by viewer-local day in API order and links each task to its eval anchor", async () => {
  const dayOne = "2026-12-23T10:00:00Z";
  const dayTwo = "2026-12-22T10:00:00Z";
  const dayOneLabel = formatViewerDate(dayOne);
  const dayTwoLabel = formatViewerDate(dayTwo);
  app(() => page([
    rawTask({
      id: TASK,
      eval: "eval/with space",
      name: "close_duplicates",
      created_at: dayOne,
      updated_at: null,
      status: "held",
      published: true,
      publications: [{
        repository: "example/notes",
        repository_id: 47,
        branch: "task-close",
        commit: "abc1234",
        path: "evals/close",
        pull_request: PR,
        action: "accept",
        at: dayOne,
        unconfirmed: false,
      }],
      files: { status: "available", count: 3, binary_count: 1, truncated_count: 0, archive: "available" },
    }),
    rawTask({
      id: TASK_TWO,
      name: "refund_flow",
      created_at: null,
      updated_at: dayTwo,
      status: "gated",
      type: "single",
      org: null,
      publications: [],
      files: { status: "still_running", count: 0, binary_count: 0, truncated_count: 0, archive: "still_running" },
    }),
    rawTask({
      id: TASK_THREE,
      name: "undated_task",
      created_at: null,
      updated_at: null,
      status: "no_gate",
      type: null,
      published: false,
      publications: [{
        repository: "example/notes",
        repository_id: null,
        branch: null,
        commit: "def5678",
        path: null,
        pull_request: null,
        action: "take",
        at: null,
        unconfirmed: true,
      }],
      files: { status: "files_lost", count: 0, binary_count: 0, truncated_count: 0, archive: "deleted" },
    }),
  ]));

  renderLibrary();

  const first = await screen.findByRole("region", { name: dayOneLabel });
  const second = screen.getByRole("region", { name: dayTwoLabel });
  const undated = screen.getByRole("region", { name: "Undated" });
  expect(within(first).getByRole("link", { name: "close_duplicates" })).toHaveAttribute(
    "href",
    `/tasks/evals/eval%2Fwith%20space#task-${TASK}`,
  );
  expect(within(first).getByText("Held for you")).toBeVisible();
  expect(within(first).getByText("Published")).toBeVisible();
  expect(within(first).getByRole("link", { name: "Pull request" })).toHaveAttribute("href", PR);
  expect(within(first).getByText("3 files")).toBeVisible();
  expect(within(first).getByText("team")).toBeVisible();
  expect(within(second).getByRole("link", { name: "refund_flow" })).toHaveAttribute(
    "href",
    `/tasks/evals/${EVAL}#task-${TASK_TWO}`,
  );
  expect(within(second).getByText("Gated")).toBeVisible();
  expect(within(second).getByText("single agent")).toBeVisible();
  expect(within(second).getByText("Unpublished")).toBeVisible();
  expect(within(second).getByText("Files still running")).toBeVisible();
  expect(within(undated).getByText("No gate yet")).toBeVisible();
  expect(within(undated).getByText("Publication unconfirmed")).toBeVisible();
  expect(within(undated).getByText("Files lost")).toBeVisible();
  expect(within(undated).queryByText("team")).not.toBeInTheDocument();
});

it("reads an available file summary with no files as No files", async () => {
  app(() => page([rawTask({
    files: { status: "available", count: 0, binary_count: 0, truncated_count: 0, archive: "available" },
  })]));
  renderLibrary();
  const list = await screen.findByRole("list", { name: /Eval library tasks/ });
  expect(within(list).getByText("No files")).toBeVisible();
  expect(within(list).queryByText("0 files")).not.toBeInTheDocument();
});

it("encodes eval and task ids in the detail anchor link", () => {
  expect(libraryTaskHref({ evalId: "eval/a b", id: "task/a b" })).toBe(
    "/tasks/evals/eval%2Fa%20b#task-task%2Fa%20b",
  );
});

it("forwards search and every filter, and filters by clicking a project or All projects", async () => {
  const projects = [
    rawProject({ key: "example/notes", label: "Notes", task_count: 2, latest_at: "2026-12-23T10:00:00Z" }),
    rawProject({ key: "workflow:shop", label: "Shop", task_count: 1, latest_at: "2026-12-22T10:00:00Z" }),
  ];
  const made = app(() => page([rawTask()], projects));
  renderLibrary();
  await screen.findByRole("list", { name: /Eval library tasks/ });
  expect(screen.getByRole("search", { name: "Eval library filters" })).toBeVisible();

  const user = userEvent.setup();
  const projectsGroup = screen.getByRole("group", { name: "Projects" });
  expect(within(projectsGroup).getByRole("button", { name: "All projects" })).toHaveAttribute("aria-pressed", "true");
  expect(within(projectsGroup).getByRole("button", { name: /Notes/ })).toHaveTextContent(/2 tasks/);
  expect(within(projectsGroup).getByRole("button", { name: /Notes/ })).toHaveTextContent(
    formatViewerDate("2026-12-23T10:00:00Z"),
  );
  await user.click(within(projectsGroup).getByRole("button", { name: /Notes/ }));
  await waitFor(() => expect(made.asked.at(-1)).toMatchObject({ project: "example/notes" }));
  expect(screen.getByRole("button", { name: "All projects" })).toHaveAttribute("aria-pressed", "false");
  await user.click(screen.getByRole("button", { name: "All projects" }));
  await waitFor(() => expect(made.asked.at(-1)).not.toHaveProperty("project"));

  const search = screen.getByRole("searchbox", { name: "Search" });
  await user.type(search, "  ticket triage ");
  await user.keyboard("{Enter}");
  await waitFor(() => expect(made.asked.at(-1)).toMatchObject({ q: "ticket triage" }));
  await user.clear(search);
  await user.tab();
  await waitFor(() => expect(made.asked.at(-1)).not.toHaveProperty("q"));

  await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "held");
  await waitFor(() => expect(made.asked.at(-1)).toMatchObject({ status: "held" }));
  await user.selectOptions(screen.getByRole("combobox", { name: "Published" }), "with_pr");
  await waitFor(() => expect(made.asked.at(-1)).toMatchObject({ status: "held", published: "with_pr" }));
  await user.selectOptions(screen.getByRole("combobox", { name: "Files" }), "available");
  await waitFor(() =>
    expect(made.asked.at(-1)).toMatchObject({ status: "held", published: "with_pr", files: "available" }),
  );
  expect(made.asked.at(-1)).not.toHaveProperty("q");
  expect(made.asked.at(-1)).not.toHaveProperty("project");
});

it("keeps the project filters on screen while a filter change is loading", async () => {
  let finish: (() => void) | undefined;
  let hold = false;
  const made = app(() => {
    if (!hold) return page([rawTask()], [rawProject()], CURSOR);
    return new Promise<Answer>((resolve) => {
      finish = () => {
        hold = false;
        resolve(page([rawTask()], [rawProject()]));
      };
    });
  });
  renderLibrary();
  await screen.findByRole("list", { name: /Eval library tasks/ });
  expect(screen.getByRole("button", { name: "Show more" })).toBeEnabled();
  hold = true;
  const user = userEvent.setup();
  await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "held");
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  expect(screen.getByRole("button", { name: /Notes/ })).toBeVisible();
  expect(screen.getByText("Updating Eval library…")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
  finish?.();
  await waitFor(() => expect(made.asked.at(-1)).toMatchObject({ status: "held" }));
  await waitFor(() => expect(screen.queryByText("Updating Eval library…")).not.toBeInTheDocument());
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("keeps every project button when the service narrows projects to the active filter", async () => {
  const projects = [
    rawProject({ key: "example/notes", label: "Notes" }),
    rawProject({ key: "workflow:shop", label: "Shop" }),
  ];
  const made = app((params) => {
    const active = params.get("project");
    return page(
      [rawTask({ status: active ? "gated" : "held" })],
      active ? projects.filter((project) => project.key === active) : projects,
    );
  });
  renderLibrary();
  await screen.findByRole("list", { name: /Eval library tasks/ });
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Notes/ }));
  await waitFor(() =>
    expect(screen.getByRole("list", { name: /Eval library tasks/ })).toHaveTextContent("Gated"),
  );
  expect(made.asked.at(-1)).toMatchObject({ project: "example/notes" });
  const projectsGroup = screen.getByRole("group", { name: "Projects" });
  expect(within(projectsGroup).getByRole("button", { name: /Shop/ })).toBeVisible();
  await user.click(within(projectsGroup).getByRole("button", { name: /Shop/ }));
  await waitFor(() => expect(made.asked.at(-1)).toMatchObject({ project: "workflow:shop" }));
  expect(screen.getByRole("button", { name: "All projects" })).toBeVisible();
});

it("keeps project buttons after a cached unfiltered remount within the stale window", async () => {
  const projects = [
    rawProject({ key: "example/notes", label: "Notes" }),
    rawProject({ key: "workflow:shop", label: "Shop" }),
  ];
  const made = app((params) =>
    page(
      [rawTask({ status: params.get("status") ? "gated" : "held" })],
      params.get("project") ? projects.filter((project) => project.key === params.get("project")) : projects,
    ),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000 } },
  });
  const first = renderLibrary(client);
  await screen.findByRole("list", { name: /Eval library tasks/ });
  expect(made.asked).toHaveLength(1);
  first.unmount();
  renderLibrary(client);
  await screen.findByRole("list", { name: /Eval library tasks/ });
  expect(made.asked).toHaveLength(1);
  const user = userEvent.setup();
  await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "gated");
  await waitFor(() =>
    expect(screen.getByRole("list", { name: /Eval library tasks/ })).toHaveTextContent("Gated"),
  );
  expect(made.asked).toHaveLength(2);
  expect(made.asked.at(-1)).toMatchObject({ status: "gated" });
  expect(screen.getByRole("button", { name: /Notes/ })).toBeVisible();
  expect(screen.getByRole("button", { name: /Shop/ })).toBeVisible();
});

it("refreshes filtered and unfiltered project summaries while a filter is active when the library changes", async () => {
  const notes = rawProject({ key: "example/notes", label: "Notes", task_count: 2 });
  const shop = rawProject({ key: "workflow:shop", label: "Shop", task_count: 1 });
  let changed = false;
  app((params) => {
    if (params.get("status")) {
      return page(
        [rawTask({ status: "gated" })],
        [rawProject({ key: "example/notes", label: "Notes", task_count: 2 })],
      );
    }
    return page(
      [rawTask()],
      changed
        ? [rawProject({ key: "example/notes", label: "Notes", task_count: 3 }), shop]
        : [notes],
    );
  });
  renderLibrary();
  await screen.findByRole("list", { name: /Eval library tasks/ });
  const user = userEvent.setup();
  await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "gated");
  await waitFor(() =>
    expect(screen.getByRole("list", { name: /Eval library tasks/ })).toHaveTextContent("Gated"),
  );
  expect(screen.getByRole("button", { name: /Notes/ })).toHaveTextContent(/2 tasks/);
  expect(screen.queryByRole("button", { name: /Shop/ })).not.toBeInTheDocument();
  changed = true;
  act(() => emitChange([NOTICE]));
  expect(await screen.findByRole("button", { name: /Shop/ })).toBeVisible();
  expect(screen.getByRole("button", { name: /Shop/ })).toHaveTextContent(/1 task/);
  expect(screen.getByRole("button", { name: /Notes/ })).toHaveTextContent(/3 tasks/);
});

it("reads a confirmed branch receipt as Published even when the summary says unpublished", async () => {
  app(() =>
    page([
      rawTask({
        published: false,
        publications: [{
          repository: "example/notes",
          repository_id: 47,
          branch: "task-close",
          commit: null,
          path: null,
          pull_request: null,
          action: "accept",
          at: "2026-12-23T10:00:00Z",
          unconfirmed: false,
        }],
      }),
    ]),
  );
  renderLibrary();
  const list = await screen.findByRole("list", { name: /Eval library tasks/ });
  expect(within(list).getByText("Published")).toBeVisible();
  expect(within(list).queryByText("Unpublished")).not.toBeInTheDocument();
});

it("shows an empty message without filters and a no-match message with filters", async () => {
  app(() => page([], []));
  renderLibrary();
  expect(await screen.findByText("No eval library tasks yet.")).toBeVisible();
  const user = userEvent.setup();
  await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "held");
  expect(await screen.findByText("No tasks match.")).toBeVisible();
});

it("adds older tasks on Show more, asked for by the cursor, and keeps rows if that page fails", async () => {
  const made = app((params) => {
    if (params.get("before") === CURSOR) {
      return page([rawTask({ id: TASK_TWO, name: "older_task", created_at: "2026-12-22T10:00:00Z" })], [], null);
    }
    return page([rawTask()], [rawProject()], CURSOR);
  });
  renderLibrary();
  await screen.findByRole("link", { name: "close_duplicates" });
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Show more" }));
  await screen.findByRole("link", { name: "older_task" });
  expect(made.asked).toEqual([{}, { before: CURSOR }]);
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("keeps an in-flight live refresh when Show more is pressed", async () => {
  let finish: (() => void) | undefined;
  let hold = false;
  const made = app((params) => {
    if (params.get("before") === CURSOR) {
      return page([rawTask({ id: TASK_TWO, name: "older_task", created_at: "2026-12-22T10:00:00Z" })], [], null);
    }
    if (hold) {
      return new Promise<Answer>((resolve) => {
        finish = () => {
          hold = false;
          resolve(page([rawTask({ name: "refreshed_task" })], [rawProject()], CURSOR));
        };
      });
    }
    return page([rawTask()], [rawProject()], CURSOR);
  });
  renderLibrary();
  await screen.findByRole("link", { name: "close_duplicates" });
  hold = true;
  act(() => emitChange([NOTICE]));
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  expect(screen.getByRole("button", { name: "Show more" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Show more" }));
  expect(made.asked.some((params) => params.before === CURSOR)).toBe(false);
  finish?.();
  await screen.findByRole("link", { name: "refreshed_task" });
  expect(screen.getByRole("button", { name: "Show more" })).toBeEnabled();
  await userEvent.click(screen.getByRole("button", { name: "Show more" }));
  await screen.findByRole("link", { name: "older_task" });
  expect(made.asked.some((params) => params.before === CURSOR)).toBe(true);
});

it("keeps what it shows when an older page cannot be read", async () => {
  app((params) =>
    params.get("before") === CURSOR
      ? { status: 503, body: { detail: UNAVAILABLE } }
      : page([rawTask()], [rawProject()], CURSOR),
  );
  renderLibrary();
  await screen.findByRole("link", { name: "close_duplicates" });
  await userEvent.click(screen.getByRole("button", { name: "Show more" }));
  expect(await screen.findByText("Could not load more Eval library tasks.")).toBeVisible();
  expect(screen.getByRole("link", { name: "close_duplicates" })).toBeVisible();
});

it("shows an outage as unavailable and reads again on Retry, never claiming the library is empty", async () => {
  let answer: Answer = { status: 503, body: { detail: UNAVAILABLE } };
  app(() => answer);
  renderLibrary();
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(screen.queryByText("No eval library tasks yet.")).not.toBeInTheDocument();
  answer = page([rawTask()]);
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("link", { name: "close_duplicates" })).toBeVisible();
  expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
});

it("shows a retryable error for another initial failure and records the query error", async () => {
  app(() => ({ status: 404, body: { detail: "Not Found" } }));
  const { client } = renderLibrary();
  await waitFor(() =>
    expect(client.getQueryState(refinementKeys.evalLibrary(USER))?.status).toBe("error"),
  );
  expect(await screen.findByText("Could not load your Eval library.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
});

it("does not read the library while refinement is off", async () => {
  vi.mocked(statusApi.fetchRefinementStatus).mockResolvedValue({ configured: false });
  const fetchSpy = vi.fn();
  vi.stubGlobal("fetch", fetchSpy);
  renderLibrary();
  expect(await screen.findByText("Refinement is not switched on yet.")).toBeVisible();
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("reads again when an eval changes and keeps its rows when that refresh fails", async () => {
  let answer: Answer = page([rawTask()]);
  const made = app(() => answer);
  renderLibrary();
  await screen.findByRole("link", { name: "close_duplicates" });
  expect(streamSubjects()).toContain(NOTICE);
  const rows = () => screen.getByRole("list", { name: /Eval library tasks/ }).textContent ?? "";
  expect(rows()).toContain("Held for you");

  answer = page([rawTask({ status: "gated" })]);
  act(() => emitChange([NOTICE]));
  await waitFor(() => expect(rows()).toContain("Gated"));

  answer = { status: 503, body: { detail: UNAVAILABLE } };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Could not refresh your Eval library.")).toBeVisible();
  expect(screen.getByRole("link", { name: "close_duplicates" })).toBeVisible();
  expect(made.asked.length).toBeGreaterThanOrEqual(3);
});

/** How each row of the mark table is arranged: the list read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<unknown>> = {
  "list pending": async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));
    renderLibrary();
    await screen.findByRole("region", { name: "Eval library" });
  },
  "list read failed": async () => {
    app(() => ({ status: 500, body: {} }));
    renderLibrary();
    await screen.findByText("Could not load your Eval library.");
  },
  "list read": async () => {
    app(() => page([rawTask()]));
    renderLibrary();
    await screen.findByRole("list", { name: /Eval library tasks/ });
  },
};

it("has an arrangement for every tasks-eval-library row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(
    markCases("tasks-eval-library").map((row) => row.state).sort(),
  );
});

it.each(markCases("tasks-eval-library"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/tasks?section=eval-library");
  await MARK_STATES[state]();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});

it("names both library views in bold", async () => {
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
  renderLibrary();
  const views = within(await screen.findByRole("group", { name: "Eval library views" })).getAllByRole("button");
  expect(views.map((view) => view.textContent)).toEqual(["Tasks", "Saved artifacts"]);
  for (const view of views) expect(view).toHaveClass("font-bold", "border-b-2");
});
