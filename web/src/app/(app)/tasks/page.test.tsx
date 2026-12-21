import type { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as authoringApi from "@/data/authoring-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import type { CorpusTaskPage } from "@/data/dataset-client";
import * as organizationsApi from "@/data/organizations-client";
import * as orgsApi from "@/data/orgs-client";
import * as personNamesApi from "@/data/person-names-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as tracesApi from "@/data/traces-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as identityStore from "@/lib/identity-store";

import { EMPTY_PAGE, mockPageDefaults, mockTaskLists, ownTask, renderPage } from "./page.test-support";

const routerPush = vi.hoisted(() => vi.fn());
const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
/** Move the viewport near its bottom without changing the document scroll position. */
function scrollTasks(viewport: HTMLElement) {
  Object.defineProperties(viewport, {
    clientHeight: { configurable: true, value: 270 },
    scrollHeight: { configurable: true, value: 3_000 },
  });
  fireEvent.scroll(viewport, { target: { scrollTop: 2_700 } });
}

/** A task list large enough to continue beyond its initial request. */
function manyTasks(count = 60): readonly datasetApi.CorpusTask[] {
  return Array.from({ length: count }, (_, index) => ownTask({
    id: `task-${index}`,
    name: `task-${index}`,
    title: `Task ${index}`,
    contributorId: "dev-contributor",
  }));
}

/** A connected repository with no benchmark yet, as `GET /repo-sources` returns it. */
const REPO_SOURCE: repoSourcesApi.RepoSource = {
  source_id: "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11",
  installation_id: 169715718,
  github_repo_id: 747019986,
  full_name: "davidbzyk/code_review",
  default_branch: "main",
  manifest_path: "se.toml",
  created_at: "2026-10-09T18:00:00Z",
  snapshot: null,
  snapshot_stale_at: null,
  benchmarks: [],
};
/** The repository's one eval set, its root `se.toml`, as `GET .../manifest` reads it. */
const ONE_SET: repoSourcesApi.RepoManifestStatus = {
  status: "found",
  commit: "1a49895",
  reason: null,
  sets: [{ path: "se.toml", status: "found", reason: null }],
  full_name: "davidbzyk/code_review",
  default_branch: "main",
};

const builderAccess = vi.hoisted(() => ({ known: true, shown: true, needsPick: false }));
vi.mock("@/data/chat-access", () => ({ useChatAccess: () => builderAccess }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

function taskPage(offset: number, title: string): CorpusTaskPage {
  return {
    items: [
      ownTask({
        id:
          offset === 0
            ? "138920ac-ccea-4887-b7f7-d8e53cd0d2f3"
            : "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        name: offset === 0 ? "page-zero" : "page-one",
        title,
      }),
    ],
    total: 2,
    limit: 1,
    offset,
  };
}

beforeEach(mockPageDefaults);

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  routerPush.mockReset();
});

describe("TasksPage", () => {
  it.each([
    ["an admin", identityStore.PRESETS.admin],
    ["a contributor, once the builder is set to Everyone", identityStore.PRESETS.contributor],
  ])("offers Build with agent to %s", async (_label, preset) => {
    mockTaskLists(() => taskPage(0, "Mine"));
    builderAccess.shown = true;
    identityStore.setIdentity(preset);

    renderPage();

    const buildWithAgent = await screen.findByRole("link", { name: "Build with agent" });
    expect(buildWithAgent).toHaveAttribute("href", "/tasks/build");
    expect(buildWithAgent).toHaveAttribute("data-docs-target", "tasks-build-agent");
    expect(screen.getByRole("button", { name: "Create custom benchmark" })).toHaveAttribute(
      "data-docs-target",
      "tasks-create-benchmark",
    );
  });

  it("shows the Agent traces section with the caller's folders on My tasks", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    builderAccess.shown = true;
    const folder = { folder_id: "f-1", owner_id: identityStore.PRESETS.contributor.userId, name: "Refactors", created_at: "2026-12-04T10:00:00Z" };
    vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
    vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...folder, groups: [] });

    renderPage();

    const section = await screen.findByRole("region", { name: "Agent traces" });
    expect(await within(section).findByRole("listitem", { name: "Refactors" })).toBeInTheDocument();
  });

  it("keeps Build with agent from a caller the builder's launch switch keeps out", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    builderAccess.shown = false;
    identityStore.setIdentity(identityStore.PRESETS.contributor);

    renderPage();

    await screen.findByRole("button", { name: "Create custom benchmark" });
    expect(screen.queryByRole("link", { name: "Build with agent" })).not.toBeInTheDocument();
    builderAccess.shown = true;
  });

  it("does not show the global Task QA entrypoint on My Tasks", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    identityStore.setIdentity(identityStore.PRESETS.admin);

    renderPage({ section: "tasks" });

    await screen.findByText("Mine");
    expect(screen.queryByRole("button", { name: "Task QA" })).not.toBeInTheDocument();
    expect(screen.queryByRole("complementary", { name: "Task QA" })).not.toBeInTheDocument();
  });

  /** The viewport measures four rows while retaining the remaining rows for scrolling. */
  it("scrolls My tasks after four rows without paging controls", async () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return { height: this.tagName === "THEAD" ? 30 : 60 } as DOMRect;
    });
    mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: 60,
      items: Array.from({ length: 6 }, (_, index) => ownTask({ id: `task-${index}`, name: `task-${index}` })),
    }));

    renderPage({ section: "tasks" });

    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    expect(viewport).toHaveStyle({ maxHeight: "270px" });
    expect(viewport).toHaveAttribute("tabindex", "0");
    expect(within(viewport).getAllByRole("row")).toHaveLength(7);
    expect(viewport.querySelector("thead")).toHaveClass("sticky", "top-0");
    expect(screen.queryByRole("navigation", { name: "Task pages" })).not.toBeInTheDocument();
  });

  /** Credit comes from each task's contributor, including a shared namespace. */
  it("resolves Author from the task creator rather than its organization or viewer", async () => {
    const names = vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(new Map([
      ["task-creator", { name: "Ada Lovelace", role: "contributor" }],
    ]));
    mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: 1,
      items: [ownTask({ org: "code-review-team", contributorId: "task-creator" })],
    }));

    renderPage({ section: "tasks" });

    const table = await screen.findByRole("table", { name: "Evaluations" });
    expect(await within(table).findByText("Ada Lovelace")).toBeInTheDocument();
    expect(names).toHaveBeenCalledWith(["code-review-team", "task-creator"], expect.any(AbortSignal));
    expect(within(table).queryByRole("cell", { name: "code-review-team" })).not.toBeInTheDocument();
  });

  /** Issue 1494's case: a fork kept in the caller's own org reads as the caller, with the raw org/name on hover. */
  it("reads a personal org in the Evaluations and Forks tables as the person", async () => {
    vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(new Map([
      ["dev-contributor", { name: "Dev Contributor", role: "contributor" }],
    ]));
    const fork = ownTask({
      id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      org: "dev-contributor",
      name: "q3-ledger-reconcile-1-fork",
      provenance: "benchmark_reference",
    });
    mockTaskLists(() => ({ ...EMPTY_PAGE, total: 1, items: [{ ...fork, id: ownTask().id }] }), {
      ...EMPTY_PAGE,
      total: 1,
      items: [fork],
    });

    renderPage({ section: "tasks" });

    for (const name of ["Evaluations", "Forks"]) {
      const table = await screen.findByRole("table", { name });
      const label = await within(table).findByTitle("dev-contributor/q3-ledger-reconcile-1-fork");
      expect(label).toHaveTextContent("Dev Contributor/q3-ledger-reconcile-1-fork");
    }
  });

  /** A first draft defaults to the caller's own org, so its card must read as the caller too. */
  it("reads a personal org on a draft card as the person", async () => {
    vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(new Map([
      ["dev-contributor", { name: "Dev Contributor", role: "contributor" }],
    ]));
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([
      {
        draftId: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
        org: "dev-contributor",
        name: "my-first-task",
        state: "draft",
        updatedAt: "2026-10-12T12:00:00Z",
      },
    ]);
    mockTaskLists(() => EMPTY_PAGE);

    renderPage({ section: "tasks" });

    const card = await screen.findByTitle("dev-contributor/my-first-task");
    expect(card).toHaveTextContent("Dev Contributor/my-first-task");
  });

  /** A missing account name never falls back to an organization or account id. */
  it("shows Unnamed when the creator has no saved name", async () => {
    vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(new Map([
      ["task-creator", { name: null, role: "contributor" }],
    ]));
    mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: 1,
      items: [ownTask({ org: "code-review-team", contributorId: "task-creator" })],
    }));

    renderPage({ section: "tasks" });

    const table = await screen.findByRole("table", { name: "Evaluations" });
    expect(await within(table).findByText("Unnamed")).toBeInTheDocument();
    expect(within(table).queryByText("task-creator")).not.toBeInTheDocument();
  });

  /** Missing creator evidence never credits the viewer or namespace instead. */
  it.each(["missing creator", "failed name lookup"])("shows a dash for %s", async (reason) => {
    const names = vi.mocked(personNamesApi.fetchPersonNames).mockRejectedValue(new Error("Names unavailable"));
    mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: 1,
      items: [ownTask({ org: "code-review-team", contributorId: reason === "missing creator" ? undefined : "task-creator" })],
    }));

    renderPage({ section: "tasks" });

    const table = await screen.findByRole("table", { name: "Evaluations" });
    const author = within(within(table).getAllByRole("row")[1]).getAllByRole("cell")[4];
    expect(author).toHaveTextContent("—");
    await waitFor(() => expect(names).toHaveBeenCalledWith(
      reason === "missing creator" ? ["code-review-team"] : ["code-review-team", "task-creator"],
      expect.any(AbortSignal),
    ));
    expect(within(table).queryByRole("cell", { name: "code-review-team" })).not.toBeInTheDocument();
  });

  /** Retained generation output keeps its authoring state in the task list. */
  it("lists retained Skill2Env drafts as tasks with their actual state", async () => {
    const page = taskPage(0, "Skill2Env python-dotenv review");
    mockTaskLists(() => ({
      ...page,
      items: [{ ...page.items[0]!, state: "draft" }],
    }));

    renderPage({ section: "tasks" });

    const row = (await screen.findByText("Skill2Env python-dotenv review")).closest("tr")!;
    expect(within(row).getByText("draft")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: /page-zero/ })).toHaveAttribute(
      "href", "/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    );
    expect(screen.queryByText(/only you can see/)).not.toBeInTheDocument();
  });

  /** Scrolling appends a bounded request and retains the selection and creator names. */
  it("loads beyond 50 tasks on scroll without replacing existing rows", async () => {
    vi.stubGlobal("IntersectionObserver", undefined);
    const rows = manyTasks();
    let resolveNext!: (page: CorpusTaskPage) => void;
    const next = new Promise<CorpusTaskPage>((resolve) => { resolveNext = resolve; });
    const fetch = mockTaskLists((offset) => offset === 0
      ? { items: rows.slice(0, 50), total: 60, limit: 50, offset }
      : next);
    const names = vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(new Map([
      ["dev-contributor", { name: "Ada Lovelace", role: "contributor" }],
    ]));
    const user = userEvent.setup();
    renderPage({ section: "tasks" });

    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    expect(within(viewport).getAllByRole("row")).toHaveLength(51);
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0]);
    await user.click(within(viewport).getByRole("checkbox", { name: "Select Task 0" }));
    scrollTasks(viewport);
    scrollTasks(viewport);
    await screen.findByRole("status");
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => [query.offset, query.limit])).toEqual([[0, 50], [50, 50]]);
    await act(async () => resolveNext({ items: rows.slice(50), total: 60, limit: 50, offset: 50 }));

    expect(await within(viewport).findByText("Task 59")).toBeInTheDocument();
    expect(within(viewport).getAllByRole("row")).toHaveLength(61);
    expect(within(viewport).getByRole("checkbox", { name: "Select Task 0" })).toBeChecked();
    expect(viewport.scrollTop).toBe(2_700);
    expect(await within(viewport).findAllByText("Ada Lovelace")).toHaveLength(60);
    expect(names).toHaveBeenCalledTimes(1);
    expect(names).toHaveBeenCalledWith(["acme", "dev-contributor"], expect.any(AbortSignal));
    expect(screen.queryByRole("button", { name: /^(Previous|Next) page$/ })).not.toBeInTheDocument();
    scrollTasks(viewport);
    expect(fetch.mock.calls.filter(([query]) => !query.forked)).toHaveLength(2);
  });

  /** Browsers with observer support continue only from the sentinel, never from scroll events. */
  it("uses only the intersection observer when supported and keeps one creator lookup across pages", async () => {
    let notify!: IntersectionObserverCallback;
    let observerOptions: IntersectionObserverInit | undefined;
    vi.stubGlobal("IntersectionObserver", class {
      /** Retain the latest observer callback so the test controls intersection timing. */
      constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        notify = callback;
        observerOptions = options;
      }
      observe = vi.fn();
      disconnect = vi.fn();
    });
    const rows = manyTasks(120);
    const fetch = mockTaskLists((offset) => ({ items: rows.slice(offset, offset + 50), total: rows.length, limit: 50, offset }));
    const names = vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(new Map([
      ["dev-contributor", { name: "Ada Lovelace", role: "contributor" }],
    ]));
    renderPage({ section: "tasks" });
    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    expect(observerOptions?.root).toBe(viewport);
    expect(observerOptions?.rootMargin).toBe("0px 0px 100px 0px");
    scrollTasks(viewport);
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0]);
    act(() => notify([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver));
    expect(await within(viewport).findByText("Task 99")).toBeInTheDocument();
    scrollTasks(viewport);
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0, 50]);
    act(() => notify([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver));
    expect(await within(viewport).findByText("Task 119")).toBeInTheDocument();

    expect(within(viewport).getAllByRole("row")).toHaveLength(121);
    expect(await within(viewport).findAllByText("Ada Lovelace")).toHaveLength(120);
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0, 50, 100]);
    expect(names).toHaveBeenCalledTimes(1);
    expect(names).toHaveBeenCalledWith(["acme", "dev-contributor"], expect.any(AbortSignal));
  });

  /** A failed continuation leaves loaded tasks usable and waits for an explicit retry. */
  it("retains loaded rows on a continuation failure and retries the same offset", async () => {
    const rows = manyTasks();
    let attempts = 0;
    const fetch = mockTaskLists((offset) => {
      if (offset > 0 && attempts++ === 0) return Promise.reject(new Error("More tasks unavailable"));
      return { items: rows.slice(offset, offset + 50), total: rows.length, limit: 50, offset };
    });
    const user = userEvent.setup();
    renderPage({ section: "tasks" });

    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    scrollTasks(viewport);
    expect(await screen.findByRole("alert")).toHaveTextContent("More tasks unavailable");
    expect(within(viewport).getByText("Task 0")).toBeInTheDocument();
    expect(within(viewport).getAllByRole("row")).toHaveLength(51);
    scrollTasks(viewport);
    expect(attempts).toBe(1);
    await user.click(screen.getByRole("button", { name: "Retry tasks" }));
    expect(await within(viewport).findByText("Task 59")).toBeInTheDocument();
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0, 50, 50]);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  /** Failed first reads offer the same recovery as a failed continuation. */
  it("retries the initial task list after a failed read", async () => {
    let failed = true;
    mockTaskLists(() => {
      if (failed) return Promise.reject(new Error("Tasks unavailable"));
      return taskPage(0, "Mine");
    });
    const user = userEvent.setup();
    renderPage({ section: "tasks" });
    expect(await screen.findByRole("alert")).toHaveTextContent("Tasks unavailable");
    failed = false;
    await user.click(screen.getByRole("button", { name: "Retry tasks" }));
    expect(await screen.findByText("Mine")).toBeInTheDocument();
  });

  /** Task invalidations reread every retained page rather than keeping stale appended rows. */
  it("refreshes loaded pages after invalidation without duplicate rows", async () => {
    let rows = [...manyTasks()];
    const fetch = mockTaskLists((offset) => ({ items: rows.slice(offset, offset + 50), total: rows.length, limit: 50, offset }));
    const { client } = renderPage({ section: "tasks" });
    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    scrollTasks(viewport);
    await within(viewport).findByText("Task 59");
    rows = rows.filter((row) => row.name !== "task-0").map((row) => row.name === "task-59" ? { ...row, title: "Updated last task" } : row);
    await act(async () => { await client.invalidateQueries({ queryKey: ["tasks", "dev-contributor"] }); });

    expect(await within(viewport).findByText("Updated last task")).toBeInTheDocument();
    expect(within(viewport).queryByText("Task 0")).not.toBeInTheDocument();
    expect(within(viewport).getAllByRole("row")).toHaveLength(60);
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0, 50, 0, 50]);
  });

  /** A delayed continuation from another viewer cannot append into the new viewer's table. */
  it("isolates appended rows and selection when the identity changes", async () => {
    const rows = manyTasks();
    let resolveNext!: (page: CorpusTaskPage) => void;
    const fetch = vi.spyOn(datasetApi, "fetchOwnTaskPage").mockImplementation(async (query) => {
      if (query.forked) return EMPTY_PAGE;
      if (query.contributorId === "dev-admin") return { ...EMPTY_PAGE, items: [ownTask({ title: "Admin task" })], total: 1 };
      if (query.offset > 0) return new Promise<CorpusTaskPage>((resolve) => { resolveNext = resolve; });
      return { items: rows.slice(0, 50), total: 60, limit: 50, offset: 0 };
    });
    const user = userEvent.setup();
    renderPage({ section: "tasks" });
    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    await user.click(within(viewport).getByRole("checkbox", { name: "Select Task 0" }));
    scrollTasks(viewport);
    await waitFor(() => expect(resolveNext).toBeDefined());
    const previousSignal = fetch.mock.calls.find(([query]) => query.offset === 50)?.[1];
    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    expect(await screen.findByText("Admin task")).toBeInTheDocument();
    expect(previousSignal?.aborted).toBe(true);
    await act(async () => resolveNext({ items: rows.slice(50), total: 60, limit: 50, offset: 50 }));
    expect(screen.queryByText("Task 59")).not.toBeInTheDocument();
    expect(screen.queryByText("Task 0")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Run selection" })).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Evaluations" }).scrollTop).toBe(0);
  });

  it("creates a blank draft and opens its workbench", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const create = vi
      .spyOn(authoringApi, "createNewDraft")
      .mockResolvedValue({
        draftId: "7f9f0f9a-a9f9-4f6e-9a55-0d9f6a1b2c3d",
        revisionId: "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
        org: "dev-contributor",
        name: "my-first-task",
      });
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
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
      expect.anything(),
    );
    expect(routerPush).toHaveBeenCalledWith(
      "/tasks/drafts/7f9f0f9a-a9f9-4f6e-9a55-0d9f6a1b2c3d",
    );
  });


  it("refreshes my orgs once a draft claims an unused one", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(authoringApi, "createNewDraft").mockResolvedValue({
      draftId: "7f9f0f9a-a9f9-4f6e-9a55-0d9f6a1b2c3d",
      revisionId: "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
      org: "brand-new",
      name: "first",
    });
    const orgs = vi.spyOn(orgsApi, "fetchOrgs");
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");
    await user.click(screen.getByRole("button", { name: "New task" }));
    const before = orgs.mock.calls.length;
    await user.type(screen.getByRole("textbox", { name: "name" }), "first");
    await user.click(screen.getByRole("button", { name: "Create draft" }));

    await waitFor(() => expect(orgs.mock.calls.length).toBeGreaterThan(before));
  });

  it("suggests the orgs I belong to for a new task", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(orgsApi, "fetchOrgs").mockResolvedValue({
      orgs: [{
        name: "general-environments",
        displayName: "Standard Environments",
        githubLogin: null,
        role: "member",
        members: [],
      }],
      githubOrganizations: [],
    });
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");
    await user.click(screen.getByRole("button", { name: "New task" }));

    const org = screen.getByRole("combobox", { name: "org" });
    const list = document.getElementById(org.getAttribute("list") ?? "");
    await waitFor(() =>
      expect(within(list as HTMLElement).getByText("Standard Environments")).toHaveAttribute(
        "value",
        "general-environments",
      ),
    );
  });

  it("lists my benchmarks, or says how to make one", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockResolvedValueOnce([])
      .mockResolvedValue([customBenchmark({ taskCount: 12 })]);

    const first = renderPage();
    expect(
      await screen.findByText(/No custom benchmarks yet/),
    ).toBeInTheDocument();
    first.unmount();

    renderPage();
    const section = await screen.findByRole("region", { name: "My benchmarks" });
    expect(await screen.findByRole("link", { name: /Tuning set/ })).toHaveTextContent(
      "12 tasks",
    );
    expect(section).toHaveTextContent("1");
  });

  // Code review, PR 577: a create that finished after the reader left My tasks
  // still pulled them onto the new benchmark.
  it("drops a pending benchmark create's navigation once the page unmounts", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    let finish: (benchmark: ReturnType<typeof customBenchmark>) => void = () => undefined;
    const create = vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Tuning set");
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));
    cleanup();
    finish(customBenchmark());
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(routerPush).not.toHaveBeenCalled();
    expect(create.mock.calls[0]?.[1]?.aborted).toBe(true);
  });

  // Code review, PR 577: the header toggle closed the form mid-create, which then
  // still created the benchmark and navigated to it.
  it("holds the header toggle while a benchmark create is in flight", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
      new Promise(() => undefined),
    );
    const user = userEvent.setup();

    renderPage();
    const toggle = await screen.findByRole("button", { name: "Create custom benchmark" });
    await user.click(toggle);
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Tuning set");
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    expect(toggle).toBeDisabled();
  });

  // Code review, PR 577: a benchmark create could start while a new task was still
  // being created, and whichever finished last decided where the page went.
  it("holds each create flow while the other is in flight", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
      new Promise(() => undefined),
    );
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Tuning set");
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    expect(screen.getByRole("button", { name: /New task/ })).toBeDisabled();
  });

  it("creates a custom benchmark and opens it", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const create = vi
      .spyOn(customBenchmarksApi, "createCustomBenchmark")
      .mockResolvedValue(customBenchmark());
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    const submit = within(form).getByRole("button", { name: "Create benchmark" });
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Tuning set");
    expect(submit).toBeDisabled();
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    await user.click(submit);

    expect(create).toHaveBeenCalledWith(
      {
        name: "Tuning set",
        description: "",
        domainKeys: ["software_computing"],
        capabilityKeys: ["coding_software_maintenance"],
        environmentKeys: [],
        tags: [],
      },
      expect.any(AbortSignal),
    );
    expect(routerPush).toHaveBeenCalledWith(
      "/benchmarks/custom/5d0c1e2f-0000-4000-8000-00000000c0de",
    );
  });

  /** Open the create form, pick the repository and fill the required fields. */
  let lastClient: QueryClient;

  async function fillRepositoryBenchmark(user: ReturnType<typeof userEvent.setup>) {
    vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockResolvedValue(customBenchmark());
    vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([REPO_SOURCE]);
    vi.spyOn(repoSourcesApi, "fetchRepoManifest").mockResolvedValue(ONE_SET);
    lastClient = renderPage().client;
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Repository" }),
      "davidbzyk/code_review",
    );
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Code review");
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    return form;
  }

  it("creates a benchmark from a repository, keeps it on its imports and imports", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    const link = vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockResolvedValue({
      benchmark_id: BENCHMARK_ID,
      source_id: REPO_SOURCE.source_id,
      manifest_path: "se.toml",
      import_id: null,
    });
    const started = {
      import_id: "5d1e2f3a-0b4c-4d5e-8f60-718293a4b5c6",
      state: "running",
    } as repoSourcesApi.RepoImport;
    const start = vi.spyOn(repoSourcesApi, "startRepoImport").mockResolvedValue(started);
    const form = await fillRepositoryBenchmark(user);
    const seed = vi.spyOn(lastClient, "setQueryData");
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    expect(link).toHaveBeenCalledWith(REPO_SOURCE.source_id, BENCHMARK_ID, "se.toml");
    expect(start).toHaveBeenCalledWith(REPO_SOURCE.source_id, "se.toml");
    await vi.waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith(`/benchmarks/custom/${BENCHMARK_ID}`),
    );
    // The benchmark page sees the import running, so its finish rereads the members.
    const [key, update] = seed.mock.calls.find(([queryKey]) => queryKey.includes("imports"))!;
    expect(key).toContain(REPO_SOURCE.source_id);
    expect(key.at(-1)).toBe("se.toml");
    expect((update as (earlier: undefined) => unknown)(undefined)).toEqual([started]);
  });

  it("offers each eval set no benchmark keeps and links the one picked", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    const [kept, free] = [
      "packages/plugins/code-review/se.toml",
      "packages/plugins/run-analysis/se.toml",
    ];
    vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockResolvedValue(customBenchmark());
    vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([
      {
        ...REPO_SOURCE,
        benchmarks: [{ manifest_path: kept, benchmark_id: "b", current_import_id: null }],
      },
    ]);
    vi.spyOn(repoSourcesApi, "fetchRepoManifest").mockResolvedValue({
      ...ONE_SET,
      sets: [kept, free].map((path) => ({ path, status: "found" as const, reason: null })),
    });
    const link = vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockResolvedValue({
      benchmark_id: BENCHMARK_ID,
      source_id: REPO_SOURCE.source_id,
      manifest_path: free,
      import_id: null,
    });
    const start = vi
      .spyOn(repoSourcesApi, "startRepoImport")
      .mockResolvedValue({ state: "running" } as repoSourcesApi.RepoImport);
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    const picker = within(form).getByRole("combobox", { name: "Repository" });

    await within(form).findByRole("option", { name: `davidbzyk/code_review · ${free}` });
    expect(within(picker).getAllByRole("option")).toHaveLength(2);
    await user.selectOptions(picker, `davidbzyk/code_review · ${free}`);
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Analysis");
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    await vi.waitFor(() =>
      expect(link).toHaveBeenCalledWith(REPO_SOURCE.source_id, BENCHMARK_ID, free),
    );
    expect(start).toHaveBeenCalledWith(REPO_SOURCE.source_id, free);
  });

  it("says why a repository benchmark's import did not start and links the benchmark", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockResolvedValue({
      benchmark_id: BENCHMARK_ID,
      source_id: REPO_SOURCE.source_id,
      manifest_path: "se.toml",
      import_id: null,
    });
    vi.spyOn(repoSourcesApi, "startRepoImport").mockRejectedValue(
      new Error("no folder under evals/ holds a task.toml at 1a49895"),
    );
    const form = await fillRepositoryBenchmark(user);
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    expect(
      await within(form).findByText(
        "Created the benchmark, but its import did not start: no folder under evals/ holds a task.toml at 1a49895",
      ),
    ).toBeInTheDocument();
    expect(within(form).getByRole("link", { name: "Open the benchmark" })).toHaveAttribute(
      "href",
      `/benchmarks/custom/${BENCHMARK_ID}`,
    );
    expect(within(form).getByRole("button", { name: "Create benchmark" })).toBeDisabled();
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("says when the repositories could not be read, with a Retry", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    const read = vi
      .spyOn(repoSourcesApi, "fetchRepoSources")
      .mockRejectedValueOnce(new Error("Service Unavailable"))
      .mockResolvedValue([REPO_SOURCE]);
    vi.spyOn(repoSourcesApi, "fetchRepoManifest").mockResolvedValue(ONE_SET);
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });

    const alert = await within(form).findByRole("alert");
    expect(alert).toHaveTextContent("Your repositories could not be read.");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));

    expect(
      await within(form).findByRole("option", { name: "davidbzyk/code_review" }),
    ).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("names a repository whose eval sets could not be read, with a Retry", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([REPO_SOURCE]);
    const read = vi
      .spyOn(repoSourcesApi, "fetchRepoManifest")
      .mockRejectedValueOnce(new Error("GitHub did not answer"))
      .mockResolvedValue(ONE_SET);
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });

    const alert = await within(form).findByRole("alert");
    expect(alert).toHaveTextContent("davidbzyk/code_review");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));

    expect(
      await within(form).findByRole("option", { name: "davidbzyk/code_review" }),
    ).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("forgets the repository when the form closes, so a reopened form links nothing", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    const link = vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockResolvedValue({
      benchmark_id: BENCHMARK_ID,
      source_id: REPO_SOURCE.source_id,
      manifest_path: "se.toml",
      import_id: null,
    });
    vi.spyOn(repoSourcesApi, "startRepoImport").mockRejectedValue(new Error("down"));
    const form = await fillRepositoryBenchmark(user);
    vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([
      {
        ...REPO_SOURCE,
        benchmarks: [
          { manifest_path: "se.toml", benchmark_id: BENCHMARK_ID, current_import_id: null },
        ],
      },
    ]);
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));
    await within(form).findByText(/its import did not start: down/);

    const toggle = screen.getByRole("button", { name: "Create custom benchmark" });
    await user.click(toggle);
    await user.click(toggle);
    const reopened = screen.getByRole("region", { name: "New custom benchmark" });
    await user.click(within(reopened).getByRole("button", { name: "Create benchmark" }));

    await vi.waitFor(() =>
      expect(vi.mocked(customBenchmarksApi.createCustomBenchmark)).toHaveBeenCalledTimes(2),
    );
    await vi.waitFor(() => expect(routerPush).toHaveBeenCalled());
    expect(link).toHaveBeenCalledTimes(1);
  });

  it("keeps a benchmark whose repository link failed instead of creating another", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockRejectedValue(
      new Error("the repository or the benchmark already belongs to another pair"),
    );
    const start = vi.spyOn(repoSourcesApi, "startRepoImport");
    const form = await fillRepositoryBenchmark(user);
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    expect(
      await within(form).findByText(
        "Created the benchmark, but could not link the repository: the repository or the benchmark already belongs to another pair",
      ),
    ).toBeInTheDocument();
    expect(start).not.toHaveBeenCalled();
    expect(within(form).getByRole("link", { name: "Open the benchmark" })).toBeInTheDocument();
    expect(routerPush).not.toHaveBeenCalled();
  });

  // Code review, PR 577: the list stayed fresh for 30 seconds without the new one.
  it("refetches the benchmark list after a create", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockResolvedValue(customBenchmark());
    const list = vi.mocked(customBenchmarksApi.fetchCustomBenchmarks);
    const user = userEvent.setup();

    renderPage();
    await screen.findByText(/No custom benchmarks yet/);
    const fetchesBefore = list.mock.calls.length;
    await user.click(screen.getByRole("button", { name: "Create custom benchmark" }));
    const form = screen.getByRole("region", { name: "New custom benchmark" });
    await user.type(within(form).getByRole("textbox", { name: "name" }), "Tuning set");
    await user.selectOptions(
      await within(form).findByRole("combobox", { name: "Add domain" }),
      "software_computing",
    );
    await user.selectOptions(
      within(form).getByRole("combobox", { name: "Add capability" }),
      "coding_software_maintenance",
    );
    await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

    await waitFor(() => expect(routerPush).toHaveBeenCalled());
    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(fetchesBefore));
  });

  // Code review, PR 577: a failed list read the same as having no benchmarks.
  it("says the benchmark list failed, and retries it", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockRejectedValueOnce(new Error("Custom benchmark request failed with status 503"))
      .mockResolvedValue([customBenchmark({ taskCount: 12 })]);
    const user = userEvent.setup();

    renderPage();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not load your benchmarks");
    expect(screen.queryByText(/No custom benchmarks yet/)).toBeNull();

    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("link", { name: /Tuning set/ })).toBeInTheDocument();
  });

  it("lists the caller's drafts above the task table", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([
      {
        draftId: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
        org: "acme",
        name: "half-built",
        state: "draft",
        updatedAt: "2026-08-26T12:00:00Z",
      },
    ]);

    renderPage({ section: "tasks" });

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
    const load = mockTaskLists(() => taskPage(0, "Mine"));

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");

    expect(load).toHaveBeenCalledWith(
      {
        contributorId: "dev-contributor",
        provenance: "contributed",
        forked: undefined,
        limit: 50,
        offset: 0,
      },
      expect.anything(),
    );
    // Forks keep benchmark provenance, so they are asked for separately.
    expect(load).toHaveBeenCalledWith(
      {
        contributorId: "dev-contributor",
        provenance: "benchmark_reference",
        forked: true,
        limit: 50,
        offset: 0,
      },
      expect.anything(),
    );
  });

  it("keeps task namespaces and offers no Fork on any row", async () => {
    mockTaskLists(() => ({
      items: [
        ownTask({
          id: "5d0c1e2f-0000-4000-8000-00000000a9e1",
          org: "apex-agents",
          name: "research-scenario1",
          title: "Research scenario 1",
          state: "draft",
          provenance: "benchmark_reference",
        }),
        taskPage(0, "Page zero").items[0]!,
      ],
      total: 2,
      limit: 50,
      offset: 0,
    }));

    renderPage({ section: "tasks" });

    await screen.findByText("Research scenario 1");
    expect(screen.getByText("Page zero")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Fork/ })).not.toBeInTheDocument();
    expect(screen.getByText("apex-agents/")).toBeInTheDocument();
    expect(screen.getByText("acme/")).toBeInTheDocument();
    // An imported row's wire state is an ingest default, not a review status.
    expect(screen.queryByText("draft")).not.toBeInTheDocument();
    expect(screen.getByText("accepted")).toBeInTheDocument();
  });

  // Code review, PR 576: a failed forks query hid the section as if there were none.
  it("says the forks list failed, and retries it", async () => {
    let calls = 0;
    mockTaskLists(
      () => EMPTY_PAGE,
      async () => {
        calls += 1;
        if (calls === 1) throw new Error("Task list request failed with status 503");
        return {
          items: [{ ...taskPage(0, "Reconcile the ledger").items[0]!, name: "apex-0001-fork" }],
          total: 1,
          limit: 50,
          offset: 0,
        };
      },
    );
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    const alert = (await screen.findByText(/Could not load your forks/)).closest(
      "[role=alert]",
    ) as HTMLElement;
    expect(alert).not.toBeNull();
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("region", { name: "Forks" })).toBeInTheDocument();
  });

  it("lists the caller's forks apart from their own tasks", async () => {
    mockTaskLists(
      () => EMPTY_PAGE,
      {
        items: [
          {
            ...taskPage(0, "Reconcile the ledger").items[0]!,
            id: "5d0c1e2f-0000-4000-8000-0000000f0f0f",
            org: "dev-contributor",
            name: "apex-0001-fork",
            provenance: "benchmark_reference",
          },
        ],
        total: 1,
        limit: 50,
        offset: 0,
      },
    );

    renderPage({ section: "tasks" });

    const forks = await screen.findByRole("region", { name: "Forks" });
    expect(forks).toHaveTextContent("1");
    // Code review, PR 576: the header counted only authored tasks above the forks.
    expect(screen.getByText("0 tasks · 1 fork")).toBeInTheDocument();
    expect(forks).not.toHaveTextContent("private");
    expect(screen.getByRole("link", { name: /apex-0001-fork/ })).toHaveAttribute(
      "href",
      "/tasks/5d0c1e2f-0000-4000-8000-0000000f0f0f",
    );
  });

  it("renders empty and failed source pages without fixture fallback", async () => {
    const load = vi.spyOn(datasetApi, "fetchOwnTaskPage").mockResolvedValue(EMPTY_PAGE);

    const empty = renderPage({ section: "tasks" });
    expect(
      await screen.findByText(/You haven't authored any tasks yet/),
    ).toBeInTheDocument();
    expect(screen.queryByText("EMR Intake Summarisation")).not.toBeInTheDocument();
    empty.unmount();

    load.mockRejectedValue(new Error("Task request failed with HTTP 503"));
    renderPage({ section: "tasks" });
    // Both listings failed, so both say so: the task table and the Forks list.
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
    expect(screen.getByText("Task request failed with HTTP 503")).toHaveAttribute("role", "alert");
    expect(screen.getByText(/Could not load your forks/)).toBeInTheDocument();
    expect(screen.queryByText("EMR Intake Summarisation")).not.toBeInTheDocument();
  });

  it("deletes a benchmark from its card's menu", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockResolvedValueOnce([customBenchmark()])
      .mockResolvedValue([]);
    vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue({
      preview_token: "token",
      expires_at: "2099-10-12T12:10:00Z",
      deletable: 4,
      later: 0,
      still_running: 0,
      held_back: 0,
      last_activity_at: "2026-10-12T12:00:00Z",
    });
    const remove = vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
      deleted_job_ids: [],
      failed_job_ids: [],
      remaining: 0,
      outcome: "deleted",
    });
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: /^Actions for Tuning set/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete…" }));
    expect(await screen.findByText(/Delete it and 4 runs/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Delete" }));

    expect(remove).toHaveBeenCalledWith(customBenchmark().benchmarkId, "token");
    // Review (PR 890): the deleted card leaves the list once it is read again.
    await waitFor(() =>
      expect(screen.queryByRole("link", { name: /Tuning set/ })).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("deletes a task version from its row's menu, naming what goes first", async () => {
    let deleted = false;
    mockTaskLists(() =>
      deleted ? { ...taskPage(0, "Mine"), items: [], total: 0 } : taskPage(0, "Mine"),
    );
    vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockResolvedValue({
      name: "page-zero",
      version: 1,
      runCount: 2,
      trialCount: 2,
      benchmarkCount: 0,
      runGroupCount: 0,
      previewToken: "task-token",
    });
    const remove = vi.spyOn(customBenchmarksApi, "deleteTask").mockImplementation(async () => {
      deleted = true;
    });
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    await user.click(await screen.findByRole("button", { name: /^Actions for .*page-zero/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete task…" }));
    expect(await screen.findByText(/Delete page-zero v1 with 2 runs/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Delete task" }));

    expect(remove).toHaveBeenCalledWith(expect.any(String), "task-token");
    // Review (PR 890): the deleted row leaves the list once it is read again.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /^Actions for .*page-zero/ })).toBeNull(),
    );
  });

  it("keeps a partial delete's note and a link back once the archived card leaves the list", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockResolvedValueOnce([customBenchmark()])
      .mockResolvedValue([]);
    vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue({
      preview_token: "token",
      expires_at: "2099-10-12T12:10:00Z",
      deletable: 200,
      later: 40,
      still_running: 0,
      held_back: 0,
      last_activity_at: "2026-10-12T12:00:00Z",
    });
    vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
      deleted_job_ids: [],
      failed_job_ids: [],
      remaining: 40,
      outcome: "archived",
    });
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: /^Actions for Tuning set/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete…" }));
    await user.click(await screen.findByRole("button", { name: "Delete" }));

    expect(await screen.findByText(/40 runs still to remove/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Actions for Tuning set/ })).toBeNull();
    expect(screen.getByRole("link", { name: "Open it to delete again" })).toHaveAttribute(
      "href",
      `/benchmarks/custom/${customBenchmark().benchmarkId}`,
    );
  });

  // Review (delete menus): a ticked task deleted from its row still reached the run section.
  it("drops a task deleted from its row out of the run selection", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockResolvedValue({
      name: "page-zero",
      version: 1,
      runCount: 0,
      trialCount: 0,
      benchmarkCount: 0,
      runGroupCount: 0,
      previewToken: "task-token",
    });
    vi.spyOn(customBenchmarksApi, "deleteTask").mockResolvedValue(undefined);
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));
    expect(await screen.findByRole("region", { name: "Run selection" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Actions for .*page-zero/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete task…" }));
    await user.click(await screen.findByRole("button", { name: "Delete task" }));

    await waitFor(() => expect(screen.queryByRole("region", { name: "Run selection" })).toBeNull());
  });

  // An appended last page may disappear when its final task is deleted.
  it("keeps earlier rows when a delete empties the final loaded page", async () => {
    let secondDeleted = false;
    mockTaskLists((offset) =>
      offset === 0
        ? { ...taskPage(0, "Mine"), total: secondDeleted ? 1 : 2 }
        : secondDeleted
          ? { ...EMPTY_PAGE, total: 1, limit: 1, offset }
          : taskPage(1, "Second"),
    );
    vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockResolvedValue({
      name: "page-one",
      version: 1,
      runCount: 0,
      trialCount: 0,
      benchmarkCount: 0,
      runGroupCount: 0,
      previewToken: null,
    });
    vi.spyOn(customBenchmarksApi, "deleteTask").mockImplementation(async () => {
      secondDeleted = true;
    });
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");
    scrollTasks(await screen.findByRole("region", { name: "Evaluations" }));
    await user.click(await screen.findByRole("button", { name: /^Actions for .*page-one/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete task…" }));
    await user.click(await screen.findByRole("button", { name: "Delete task" }));

    // The delete refreshes the retained pages and drops the now-empty final page.
    expect(await screen.findByText("Mine")).toBeInTheDocument();
    expect(screen.queryByText("Second")).toBeNull();
    expect(screen.queryByText(/You haven't authored any tasks yet/)).toBeNull();
  });

  // Review (PR 890): the API deletes a public benchmark only for an admin.
  it("offers a contributor no delete on a public benchmark's card", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([
      customBenchmark({ visibility: "public" }),
    ]);

    renderPage();
    await screen.findByRole("link", { name: /Tuning set/ });

    // A published card offers no Share either, so nothing is left for a menu to hold.
    expect(screen.queryByRole("button", { name: /^Actions for Tuning set/ })).toBeNull();
  });

  // Review (PR 890): an admin may delete a public benchmark, so its card offers Delete.
  it("offers an admin delete on a public benchmark's card", async () => {
    identityStore.setIdentity(identityStore.PRESETS.admin);
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([
      customBenchmark({ visibility: "public" }),
    ]);
    const preview = vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue({
      preview_token: "token",
      expires_at: "2099-10-12T12:10:00Z",
      deletable: 0,
      later: 0,
      still_running: 0,
      held_back: 0,
      last_activity_at: "2026-10-12T12:00:00Z",
    });
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: /^Actions for Tuning set/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete…" }));

    expect(await screen.findByText(/Delete it and 0 runs/)).toBeInTheDocument();
    expect(preview).toHaveBeenCalledWith(customBenchmark().benchmarkId);
  });

  // Review (PR 890): a kept benchmark changed under the delete, so no retry is offered.
  it("offers no retry link when a delete kept the benchmark", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    // A kept benchmark still exists: here it went public while its runs were deleted.
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockResolvedValueOnce([customBenchmark()])
      .mockResolvedValue([customBenchmark({ visibility: "public" })]);
    vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue({
      preview_token: "token",
      expires_at: "2099-10-12T12:10:00Z",
      deletable: 1,
      later: 0,
      still_running: 0,
      held_back: 0,
      last_activity_at: "2026-10-12T12:00:00Z",
    });
    vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
      deleted_job_ids: [],
      failed_job_ids: [],
      remaining: 0,
      outcome: "kept",
    });
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: /^Actions for Tuning set/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete…" }));
    await user.click(await screen.findByRole("button", { name: "Delete" }));

    expect(await screen.findByText(/changed meanwhile and was kept/)).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /^Actions for Tuning set/ })).toBeNull(),
    );
    expect(screen.getByRole("link", { name: /Tuning set/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Open it to delete again" })).toBeNull();
  });

  // Review (PR 890): a task whose visibility is unknown offers no Delete.
  it("offers no Delete task when a version's visibility is unknown", async () => {
    mockTaskLists(() => ({
      ...taskPage(0, "Mine"),
      items: [ownTask({ title: "Mine", visibility: undefined })],
    }));

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");

    expect(screen.queryByRole("button", { name: /^Actions for .*page-zero/ })).toBeNull();
  });

  // Review (PR 890): the Forks table steps back too when a delete empties its page.
  it("steps back a page when a delete empties a later fork page", async () => {
    let secondDeleted = false;
    vi.spyOn(datasetApi, "fetchOwnTaskPage").mockImplementation(async (query) => {
      if (!query.forked) return EMPTY_PAGE;
      if (query.offset === 0) return { ...taskPage(0, "First fork"), total: secondDeleted ? 1 : 2 };
      return secondDeleted
        ? { ...EMPTY_PAGE, total: 1, limit: 1, offset: query.offset }
        : taskPage(1, "Second fork");
    });
    vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockResolvedValue({
      name: "page-one",
      version: 1,
      runCount: 0,
      trialCount: 0,
      benchmarkCount: 0,
      runGroupCount: 0,
      previewToken: null,
    });
    vi.spyOn(customBenchmarksApi, "deleteTask").mockImplementation(async () => {
      secondDeleted = true;
    });
    const user = userEvent.setup();

    renderPage({ section: "tasks" });
    await screen.findByText("First fork");
    await user.click(screen.getByRole("button", { name: "Next forks" }));
    await user.click(await screen.findByRole("button", { name: /^Actions for .*page-one/ }));
    await user.click(screen.getByRole("menuitem", { name: "Delete task…" }));
    await user.click(await screen.findByRole("button", { name: "Delete task" }));

    expect(await screen.findByText("First fork")).toBeInTheDocument();
    expect(screen.queryByText("Second fork")).toBeNull();
  });

  // Review (PR 890): the API deletes private versions only, so others offer no Delete.
  it("offers Delete task only on a private version", async () => {
    mockTaskLists(() => ({
      ...taskPage(0, "Mine"),
      items: [ownTask({ title: "Mine", visibility: "listed" })],
    }));

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");

    expect(screen.queryByRole("button", { name: /^Actions for .*page-zero/ })).toBeNull();
  });

  it("offers no delete menus to a read-only identity", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([customBenchmark()]);

    renderPage({ section: "tasks" });
    await screen.findByText("Mine");

    expect(screen.queryByRole("button", { name: /^Actions for / })).toBeNull();
  });

  it("offers Share above Delete on an owned benchmark card and opens the share dialog", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([customBenchmark({ canShare: true })]);
    vi.spyOn(customBenchmarksApi, "fetchBenchmarkShares").mockResolvedValue([]);
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: /^Actions for Tuning set/ }));
    const items = screen.getAllByRole("menuitem").map((item) => item.textContent);
    expect(items).toEqual(["Share…", "Delete…"]);
    await user.click(screen.getByRole("menuitem", { name: "Share…" }));

    expect(await screen.findByRole("dialog", { name: "Share benchmark" })).toBeInTheDocument();
  });

  it("keeps Share but not Delete for an owner without write access", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    mockTaskLists(() => taskPage(0, "Mine"));
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([
      customBenchmark({ ownerId: identityStore.PRESETS.lab.userId, canShare: true }),
    ]);
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: /^Actions for Tuning set/ }));

    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Share…"]);
  });

  /** Drafts uses a 4-row grid viewport so many drafts scroll cleanly instead of stretching the page. */
  it("scrolls Drafts after four visual rows", async () => {
    const originalComputedStyle = window.getComputedStyle.bind(window);
    vi.spyOn(window, "getComputedStyle").mockImplementation((element: Element, pseudo?: string | null) => {
      const style = originalComputedStyle(element, pseudo);
      if (element.tagName === "UL" && element.closest('section[aria-label="Drafts"]')) {
        return new Proxy(style, {
          /** Supply measured Drafts grid gap and vertical padding values in jsdom. */
          get(target, prop) {
            if (prop === "rowGap") return "8px";
            if (prop === "paddingTop" || prop === "paddingBottom") return "12px";
            const value = Reflect.get(target, prop, target);
            return typeof value === "function" ? value.bind(target) : value;
          },
        });
      }
      return style;
    });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.hasAttribute("data-draft-row")) {
        const index = Math.max(0, Array.from(this.parentElement?.children ?? []).indexOf(this));
        const row = Math.floor(index / 3);
        return {
          height: row === 0 ? 80 : 40,
          top: row === 0 ? 12 : 100 + (row - 1) * 48,
          left: 12 + (index % 3) * 200,
        } as DOMRect;
      }
      return { height: this.tagName === "THEAD" ? 30 : 60, top: 0, left: 0 } as DOMRect;
    });
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue(
      Array.from({ length: 15 }, (_, index) => ({
        draftId: `draft-${index}`,
        org: "dev-contributor",
        name: `seed-draft-${index}`,
        state: "draft" as const,
        updatedAt: "2026-10-12T12:00:00Z",
      })),
    );
    mockTaskLists(() => EMPTY_PAGE);

    renderPage({ section: "tasks" });

    const viewport = await screen.findByRole("region", { name: "Draft cards" });
    expect(viewport).toHaveAttribute("tabindex", "0");
    expect(within(viewport).getAllByRole("listitem")).toHaveLength(15);
    // 12 padTop + (80 + 40 + 40 + 40) rows + 3 * 8 gaps = 236 (without grid, 4 cards sum to 304).
    expect(viewport).toHaveStyle({ maxHeight: "236px" });
  });

  /** Collapsing Tasks disconnects its IntersectionObserver and pauses paging until expanded again. */
  it("pauses and disconnects the task intersection observer while collapsed and re-observes on expand", async () => {
    let notify!: IntersectionObserverCallback;
    const observe = vi.fn();
    const disconnect = vi.fn();
    vi.stubGlobal("IntersectionObserver", class {
      /** Retain the latest observer callback so the test controls intersection timing. */
      constructor(callback: IntersectionObserverCallback) {
        notify = callback;
      }
      observe = observe;
      disconnect = disconnect;
    });
    const rows = manyTasks(120);
    const fetch = mockTaskLists((offset) => ({
      items: rows.slice(offset, offset + 50),
      total: rows.length,
      limit: 50,
      offset,
    }));
    const user = userEvent.setup();

    renderPage({ section: "tasks" });

    const viewport = await screen.findByRole("region", { name: "Evaluations" });
    const sentinel = viewport.querySelector('[aria-hidden="true"]') as HTMLElement;
    expect(sentinel).not.toBeNull();
    expect(observe).toHaveBeenCalledTimes(1);
    expect(observe).toHaveBeenCalledWith(sentinel);
    expect(disconnect).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Collapse tasks" }));
    expect(disconnect).toHaveBeenCalledTimes(1);
    act(() => notify([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver));
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0]);

    await user.click(screen.getByRole("button", { name: "Expand tasks" }));
    expect(observe).toHaveBeenCalledTimes(2);
    expect(observe).toHaveBeenLastCalledWith(sentinel);
    act(() => notify([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver));

    expect(await within(viewport).findByText("Task 99")).toBeInTheDocument();
    expect(within(viewport).getByText("Task 0")).toBeInTheDocument();
    expect(within(viewport).getAllByRole("row")).toHaveLength(101);
    expect(fetch.mock.calls.filter(([query]) => !query.forked).map(([query]) => query.offset)).toEqual([0, 50]);
  });

  /** Operators can collapse and expand Drafts, Forks, and Tasks sections without persisting across reloads. */
  it("collapses and expands drafts, tasks, and forks", async () => {
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([
      {
        draftId: "draft-0",
        org: "dev-contributor",
        name: "draft-alpha",
        state: "draft",
        updatedAt: "2026-10-12T12:00:00Z",
      },
    ]);
    mockTaskLists(
      () => ({ ...EMPTY_PAGE, total: 2, items: [ownTask({ id: "t-1", name: "task-alpha" })] }),
      {
        items: [
          {
            ...ownTask({
              id: "f-1",
              name: "fork-alpha",
              provenance: "benchmark_reference",
            }),
          },
        ],
        total: 60,
        limit: 50,
        offset: 0,
      },
    );
    const user = userEvent.setup();

    renderPage({ section: "tasks" });

    await screen.findByRole("region", { name: "Draft cards" });
    await screen.findByRole("region", { name: "Fork tasks" });
    await screen.findByRole("navigation", { name: "Fork pages" });
    await screen.findByRole("region", { name: "Evaluations" });

    // Collapse Drafts
    const collapseDrafts = screen.getByRole("button", { name: "Collapse drafts" });
    expect(collapseDrafts).toHaveAttribute("aria-expanded", "true");
    await user.click(collapseDrafts);
    const expandDrafts = screen.getByRole("button", { name: "Expand drafts" });
    expect(expandDrafts).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "Draft cards" })).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Fork tasks" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Evaluations" })).toBeInTheDocument();
    await user.click(expandDrafts);
    expect(screen.getByRole("button", { name: "Collapse drafts" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("region", { name: "Draft cards" })).toBeInTheDocument();

    // Collapse Forks (including pagination nav)
    const collapseForks = screen.getByRole("button", { name: "Collapse forks" });
    expect(collapseForks).toHaveAttribute("aria-expanded", "true");
    await user.click(collapseForks);
    const expandForks = screen.getByRole("button", { name: "Expand forks" });
    expect(expandForks).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "Fork tasks" })).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Fork pages" })).not.toBeInTheDocument();
    await user.click(expandForks);
    expect(screen.getByRole("button", { name: "Collapse forks" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("region", { name: "Fork tasks" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Fork pages" })).toBeInTheDocument();

    // Collapse Tasks
    const collapseTasks = screen.getByRole("button", { name: "Collapse tasks" });
    expect(collapseTasks).toHaveAttribute("aria-expanded", "true");
    await user.click(collapseTasks);
    const expandTasks = screen.getByRole("button", { name: "Expand tasks" });
    expect(expandTasks).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "Evaluations" })).not.toBeInTheDocument();
    await user.click(expandTasks);
    expect(screen.getByRole("button", { name: "Collapse tasks" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("region", { name: "Evaluations" })).toBeInTheDocument();
  });
});

it("offers a recipient no Share on a benchmark shared with them", async () => {
  mockPageDefaults();
  mockTaskLists(() => EMPTY_PAGE);
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
    customBenchmark({ name: "Team benchmark", ownerId: "another-account", canShare: false }),
  ]);
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("tab", { name: /Shared with me/ }));
  const section = await screen.findByRole("region", { name: "Shared with me" });
  await within(section).findByRole("link", { name: /Team benchmark/ });
  expect(within(section).queryByRole("button", { name: /Actions/ })).not.toBeInTheDocument();
});

it("shows a member of a shared organization what its other members made", async () => {
  mockPageDefaults();
  mockTaskLists(() => EMPTY_PAGE);
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
    organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
    invitations: [],
  });
  vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([customBenchmark({ name: "Team benchmark", ownerId: "another-account", canShare: false })]);
  vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue(EMPTY_PAGE);
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("tab", { name: /My organization/ }));
  const section = await screen.findByRole("region", { name: "My organization" });
  expect(within(section).getByRole("link", { name: /Team benchmark/ })).toBeVisible();
  expect(within(section).queryByRole("button", { name: /Actions/ })).not.toBeInTheDocument();
});

it("lists a recipient's benchmark in Shared with me without a delete action", async () => {
  mockPageDefaults();
  mockTaskLists(() => EMPTY_PAGE);
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([customBenchmark({ name: "Team benchmark", ownerId: "another-account" })]);
  renderPage({ tab: "shared" });
  const section = await screen.findByRole("region", { name: "Shared with me" });
  expect(within(section).getByRole("link", { name: /Team benchmark/ })).toHaveAttribute("href", `/benchmarks/custom/${BENCHMARK_ID}`);
  expect(within(section).queryByRole("button", { name: /Actions/ })).not.toBeInTheDocument();
});
