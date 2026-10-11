import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as authoringApi from "@/data/authoring-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import type { CorpusTask, CorpusTaskPage } from "@/data/dataset-client";
import * as orgsApi from "@/data/orgs-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as skill2envApi from "@/data/skill2env-client";
import { TEST_TAXONOMY, customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as identityStore from "@/lib/identity-store";

import TasksPage from "./page";

const routerPush = vi.hoisted(() => vi.fn());
const launcherCap = vi.hoisted(() => ({ max: 500 }));

// The launcher has its own tests; here it shows which benchmark and how many tasks it got.
vi.mock("../runs/benchmark-run-launcher", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../runs/benchmark-run-launcher")>()),
  get MAX_SUBSET_TASKS() {
    return launcherCap.max;
  },
  BenchmarkRunLauncher: (props: {
    source: { id: string };
    selectedTaskCount?: number;
    taskSelection?: unknown;
    onLaunchingChange?: (launching: boolean) => void;
  }) => (
    <div data-testid="run-launcher" data-selection={JSON.stringify(props.taskSelection)}>
      {props.source.id}:{props.selectedTaskCount}
      <button type="button" onClick={() => props.onLaunchingChange?.(true)}>
        Start the launch
      </button>
      <button type="button" onClick={() => props.onLaunchingChange?.(false)}>
        Finish the launch
      </button>
    </div>
  ),
}));

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
/** A connected repository with no benchmark yet, as `GET /repo-sources` returns it. */
const REPO_SOURCE: repoSourcesApi.RepoSource = {
  source_id: "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11",
  installation_id: 169715718,
  github_repo_id: 747019986,
  full_name: "davidbzyk/code_review",
  default_branch: "main",
  manifest_path: "ge.toml",
  created_at: "2026-10-09T18:00:00Z",
  benchmark_id: null,
  current_import_id: null,
};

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

/** One of the caller's task versions as the task listing returns it. */
function ownTask(overrides: Partial<CorpusTask> = {}): CorpusTask {
  return {
    id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    org: "acme",
    name: "page-zero",
    title: "Page zero",
    domain: "finance",
    category: null,
    difficulty: null,
    state: "accepted",
    version: 1,
    digest: `sha256:${"a".repeat(64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "contributed",
    ...overrides,
  };
}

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

const EMPTY_PAGE: CorpusTaskPage = { items: [], total: 0, limit: 50, offset: 0 };

/** Answers the own-tasks listing with `mine` and the forks listing with `forks`. */
function mockTaskLists(
  mine: (offset: number) => CorpusTaskPage,
  forks: CorpusTaskPage | (() => Promise<CorpusTaskPage>) = EMPTY_PAGE,
) {
  return vi
    .spyOn(datasetApi, "fetchOwnTaskPage")
    .mockImplementation(async (query) => {
      if (!query.forked) return mine(query.offset);
      return typeof forks === "function" ? forks() : forks;
    });
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(skill2envApi, "fetchSkill2EnvConfig").mockResolvedValue({
    enabled: false,
    default_model: "gpt-5.6-sol",
    default_effort: "xhigh",
    max_upload_bytes: 32 * 1024 * 1024,
    reasoning_efforts: ["low", "medium", "high", "xhigh", "max"],
  });
  // Every render mounts the drafts strip's query; default it to empty so
  // task-list tests stay about the task list.
  vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(orgsApi, "fetchOrgs").mockResolvedValue({ orgs: [], githubOrganizations: [] });
});

afterEach(() => {
  launcherCap.max = 500;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  routerPush.mockReset();
});

describe("TasksPage", () => {
  /** Retained generation output keeps its authoring state in the task list. */
  it("lists retained Skill2Env drafts as tasks with their actual state", async () => {
    const page = taskPage(0, "Skill2Env python-dotenv review");
    mockTaskLists(() => ({
      ...page,
      items: [{ ...page.items[0]!, state: "draft" }],
    }));

    renderPage();

    const row = (await screen.findByText("Skill2Env python-dotenv review")).closest("tr")!;
    expect(within(row).getByText("draft")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: /page-zero/ })).toHaveAttribute(
      "href", "/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    );
    expect(screen.queryByText(/only you can see/)).not.toBeInTheDocument();
  });

  it("keeps only the current bounded visible page", async () => {
    mockTaskLists((offset) =>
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

    renderPage();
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
        displayName: "General Environments",
        githubLogin: null,
        role: "member",
        members: [],
      }],
      githubOrganizations: [],
    });
    const user = userEvent.setup();

    renderPage();
    await screen.findByText("Mine");
    await user.click(screen.getByRole("button", { name: "New task" }));

    const org = screen.getByRole("combobox", { name: "org" });
    const list = document.getElementById(org.getAttribute("list") ?? "");
    await waitFor(() =>
      expect(within(list as HTMLElement).getByText("General Environments")).toHaveAttribute(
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

    expect(link).toHaveBeenCalledWith(REPO_SOURCE.source_id, BENCHMARK_ID);
    expect(start).toHaveBeenCalledWith(REPO_SOURCE.source_id);
    await vi.waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith(`/benchmarks/custom/${BENCHMARK_ID}`),
    );
    // The benchmark page sees the import running, so its finish rereads the members.
    const [key, update] = seed.mock.calls.find(([queryKey]) => queryKey.at(-1) === "imports")!;
    expect(key).toContain(REPO_SOURCE.source_id);
    expect((update as (earlier: undefined) => unknown)(undefined)).toEqual([started]);
  });

  it("says why a repository benchmark's import did not start and links the benchmark", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockResolvedValue({
      benchmark_id: BENCHMARK_ID,
      source_id: REPO_SOURCE.source_id,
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

  it("forgets the repository when the form closes, so a reopened form links nothing", async () => {
    mockTaskLists(() => taskPage(0, "Mine"));
    const user = userEvent.setup();
    const link = vi.spyOn(repoSourcesApi, "linkRepoBenchmark").mockResolvedValue({
      benchmark_id: BENCHMARK_ID,
      source_id: REPO_SOURCE.source_id,
      import_id: null,
    });
    vi.spyOn(repoSourcesApi, "startRepoImport").mockRejectedValue(new Error("down"));
    const form = await fillRepositoryBenchmark(user);
    vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([
      { ...REPO_SOURCE, benchmark_id: BENCHMARK_ID },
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
    const load = mockTaskLists(() => taskPage(0, "Mine"));

    renderPage();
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

  it("shows the org as author and offers no Fork on any row", async () => {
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

    renderPage();

    await screen.findByText("Research scenario 1");
    expect(screen.getByText("Page zero")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Fork/ })).not.toBeInTheDocument();
    expect(screen.getByText("apex-agents")).toBeInTheDocument();
    expect(screen.getByText("acme")).toBeInTheDocument();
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

    renderPage();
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

    renderPage();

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

    const empty = renderPage();
    expect(
      await screen.findByText(/You haven't authored any tasks yet/),
    ).toBeInTheDocument();
    expect(screen.queryByText("EMR Intake Summarisation")).not.toBeInTheDocument();
    empty.unmount();

    load.mockRejectedValue(new Error("Task request failed with HTTP 503"));
    renderPage();
    // Both listings failed, so both say so: the task table and the Forks list.
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
    expect(screen.getByText("Task request failed with HTTP 503")).toHaveAttribute("role", "alert");
    expect(screen.getByText(/Could not load your forks/)).toBeInTheDocument();
    expect(screen.queryByText("EMR Intake Summarisation")).not.toBeInTheDocument();
  });

  describe("selection runs", () => {
    const MINE = ownTask({
      title: "Mine",
      primaryDomainKey: "finance",
      primaryCapabilityKey: "coding_software_maintenance",
    });
    const FORK = ownTask({
      id: "5d0c1e2f-0000-4000-8000-0000000f0f0f",
      name: "apex-0001-fork",
      title: "Forked one",
      digest: `sha256:${"b".repeat(64)}`,
      provenance: "benchmark_reference",
      primaryDomainKey: "finance",
      primaryCapabilityKey: "coding_software_maintenance",
    });
    const BLOCKED = ownTask({
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      name: "page-one",
      title: "Blocked one",
      runReadiness: {
        runnable: false,
        admission: "blocked",
        reason: "image not approved",
        canTrust: false,
      },
    });
    /** A one-page listing holding *items*. */
    const page = (items: CorpusTask[]): CorpusTaskPage => ({
      items,
      total: items.length,
      limit: 50,
      offset: 0,
    });

    beforeEach(() => {
      vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockResolvedValue(null);
    });

    /** Renders the page and ticks My tasks' and Forks' runnable rows. */
    async function selectBoth() {
      mockTaskLists(() => page([MINE, BLOCKED]), page([FORK]));
      const user = userEvent.setup();
      renderPage();
      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));
      await user.click(await screen.findByRole("checkbox", { name: "Select Forked one" }));
      return user;
    }

    it("selects across My tasks and Forks, and never an unrunnable row", async () => {
      await selectBoth();

      const bar = screen.getByRole("region", { name: "Run selection" });
      expect(bar).toHaveTextContent("2 task versions");
      const blocked = screen.getByRole("checkbox", { name: "Select Blocked one" });
      expect(blocked).toBeDisabled();
      expect(blocked).toHaveAttribute("title", "image not approved");
    });

    it("stops at the run cap across both tables", async () => {
      launcherCap.max = 1;
      mockTaskLists(() => page([MINE]), page([FORK]));
      const user = userEvent.setup();
      renderPage();

      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));

      expect(await screen.findByRole("checkbox", { name: "Select Forked one" })).toBeDisabled();
    });

    it("runs the benchmark that holds exactly the selection, creating none", async () => {
      const held = customBenchmark({ benchmarkId: "held-benchmark", name: "Held", taskCount: 2 });
      const find = vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockResolvedValue(held);
      const create = vi.spyOn(customBenchmarksApi, "createCustomBenchmark");
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));

      expect(await screen.findByTestId("run-launcher")).toHaveTextContent("held-benchmark:2");
      // The picked versions by id, so a benchmark changed since the match is refused.
      expect(screen.getByTestId("run-launcher")).toHaveAttribute(
        "data-selection",
        JSON.stringify({ mode: "subset", taskIds: [MINE.id, FORK.id] }),
      );
      expect(screen.getByRole("link", { name: "Held" })).toHaveAttribute(
        "href",
        "/benchmarks/custom/held-benchmark",
      );
      expect(find).toHaveBeenCalledWith(
        [
          { taskId: MINE.id, digest: MINE.digest },
          { taskId: FORK.id, digest: FORK.digest },
        ],
        expect.anything(),
      );
      expect(create).not.toHaveBeenCalled();
    });

    it("creates a benchmark for the selection, adds its exact versions in order, then runs it", async () => {
      const created = customBenchmark({ benchmarkId: "new-benchmark", taskCount: 0 });
      const create = vi
        .spyOn(customBenchmarksApi, "createCustomBenchmark")
        .mockResolvedValue(created);
      const append = vi
        .spyOn(customBenchmarksApi, "appendOwnedTasks")
        .mockResolvedValue({ ...created, taskCount: 2 });
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      const name = await screen.findByLabelText(/name/i);
      expect(name).toHaveValue(
        `Selection ${new Date().toLocaleDateString("en-CA")} (2 tasks)`,
      );
      await user.click(screen.getByRole("button", { name: "Create and configure run" }));

      expect(await screen.findByTestId("run-launcher")).toHaveTextContent("new-benchmark:2");
      expect(create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: `Selection ${new Date().toLocaleDateString("en-CA")} (2 tasks)`,
          domainKeys: ["finance"],
          capabilityKeys: ["coding_software_maintenance"],
        }),
        expect.anything(),
      );
      expect(append).toHaveBeenCalledWith(
        "new-benchmark",
        [
          { taskId: MINE.id, digest: MINE.digest },
          { taskId: FORK.id, digest: FORK.digest },
        ],
        expect.anything(),
      );
    });

    it("holds the selection while its benchmark is created and filled", async () => {
      const created = customBenchmark({ benchmarkId: "new-benchmark", taskCount: 0 });
      let finishCreate: (benchmark: CustomBenchmark) => void = () => undefined;
      vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
        new Promise((resolve) => {
          finishCreate = resolve;
        }),
      );
      const append = vi
        .spyOn(customBenchmarksApi, "appendOwnedTasks")
        .mockResolvedValue({ ...created, taskCount: 2 });
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Create and configure run" }));

      expect(screen.getByRole("checkbox", { name: "Select Mine" })).toBeDisabled();
      expect(screen.getByRole("checkbox", { name: "Select Forked one" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Clear selection" })).toBeDisabled();
      expect(screen.getByRole("button", { name: /New task/ })).toBeDisabled();
      await act(async () => finishCreate(created));

      expect(await screen.findByTestId("run-launcher")).toHaveTextContent("new-benchmark:2");
      expect(append).toHaveBeenCalledWith(
        "new-benchmark",
        [
          { taskId: MINE.id, digest: MINE.digest },
          { taskId: FORK.id, digest: FORK.digest },
        ],
        expect.anything(),
      );
      expect(screen.getByRole("checkbox", { name: "Select Mine" })).toBeEnabled();
    });

    it("holds the launcher while another create on the page is in flight", async () => {
      const held = customBenchmark({ benchmarkId: "held-benchmark", name: "Held", taskCount: 2 });
      vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockResolvedValue(held);
      vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
        new Promise(() => undefined),
      );
      const user = await selectBoth();
      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      expect(await screen.findByRole("button", { name: "Start the launch" })).toBeEnabled();

      await user.click(screen.getByRole("button", { name: "Create custom benchmark" }));
      const form = screen.getByRole("region", { name: "New custom benchmark" });
      await user.type(within(form).getByRole("textbox", { name: "name" }), "Other");
      await user.selectOptions(
        await within(form).findByRole("combobox", { name: "Add domain" }),
        "software_computing",
      );
      await user.selectOptions(
        within(form).getByRole("combobox", { name: "Add capability" }),
        "coding_software_maintenance",
      );
      await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

      expect(screen.getByRole("button", { name: "Start the launch" })).toBeDisabled();
    });

    it("holds the selection while the launcher submits", async () => {
      const held = customBenchmark({ benchmarkId: "held-benchmark", name: "Held", taskCount: 2 });
      vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockResolvedValue(held);
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Start the launch" }));

      expect(screen.getByRole("checkbox", { name: "Select Mine" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Clear selection" })).toBeDisabled();
      expect(screen.getByTestId("run-launcher")).toBeInTheDocument();
    });

    it("keeps a launch in flight through a refetch that drops a pick", async () => {
      const held = customBenchmark({ benchmarkId: "held-benchmark", name: "Held", taskCount: 2 });
      vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockResolvedValue(held);
      let mine = page([MINE, BLOCKED]);
      mockTaskLists(() => mine, page([FORK]));
      const user = userEvent.setup();
      const { client } = renderPage();
      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));
      await user.click(await screen.findByRole("checkbox", { name: "Select Forked one" }));
      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Start the launch" }));

      mine = page([{ ...MINE, runReadiness: BLOCKED.runReadiness }, BLOCKED]);
      await act(() => client.invalidateQueries());

      await waitFor(() => expect(screen.getAllByText(/not runnable/)).toHaveLength(2));
      expect(screen.getByTestId("run-launcher")).toHaveTextContent("held-benchmark:2");

      // Settled, its result stays on screen until the picks next change.
      await user.click(screen.getByRole("button", { name: "Finish the launch" }));
      expect(screen.getByRole("checkbox", { name: "Select Forked one" })).toBeEnabled();
      expect(screen.getByTestId("run-launcher")).toHaveTextContent("held-benchmark:2");
      await user.click(screen.getByRole("checkbox", { name: "Select Forked one" }));
      expect(screen.queryByTestId("run-launcher")).toBeNull();
    });

    it("keeps an append in flight through a refetch that drops a pick", async () => {
      const created = customBenchmark({ benchmarkId: "new-benchmark", taskCount: 0 });
      let finishCreate: (benchmark: CustomBenchmark) => void = () => undefined;
      vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
        new Promise((resolve) => {
          finishCreate = resolve;
        }),
      );
      // What the append was sent, and whether its request was already aborted.
      const sent: { count: number; aborted: boolean | undefined }[] = [];
      vi.spyOn(customBenchmarksApi, "appendOwnedTasks").mockImplementation(
        async (_id, versions, signal) => {
          sent.push({ count: versions.length, aborted: signal?.aborted });
          return { ...created, taskCount: 2 };
        },
      );
      let mine = page([MINE, BLOCKED]);
      mockTaskLists(() => mine, page([FORK]));
      const user = userEvent.setup();
      const { client } = renderPage();
      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));
      await user.click(await screen.findByRole("checkbox", { name: "Select Forked one" }));
      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Create and configure run" }));

      mine = page([{ ...MINE, runReadiness: BLOCKED.runReadiness }, BLOCKED]);
      await act(() => client.invalidateQueries());
      await waitFor(() => expect(screen.getAllByText(/not runnable/)).toHaveLength(2));
      await act(async () => finishCreate(created));

      await waitFor(() => expect(sent).toEqual([{ count: 2, aborted: false }]));
    });

    it("leaves a pick that turned unrunnable out of the run, ticked to untick", async () => {
      let mine = page([MINE, BLOCKED]);
      mockTaskLists(() => mine, page([FORK]));
      const user = userEvent.setup();
      const { client } = renderPage();
      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));
      await user.click(await screen.findByRole("checkbox", { name: "Select Forked one" }));

      mine = page([{ ...MINE, runReadiness: BLOCKED.runReadiness }, BLOCKED]);
      await act(() => client.invalidateQueries());

      // Both My tasks rows now say why they cannot run.
      await waitFor(() => expect(screen.getAllByText(/not runnable/)).toHaveLength(2));
      const bar = screen.getByRole("region", { name: "Run selection" });
      expect(bar).toHaveTextContent("1 task version");
      const stale = screen.getByRole("checkbox", { name: "Select Mine" });
      expect(stale).toBeChecked();
      expect(stale).toBeEnabled();
    });

    it("counts only runnable picks against the cap, so a blocked pick can be replaced", async () => {
      launcherCap.max = 1;
      let mine = page([MINE]);
      mockTaskLists(() => mine, page([FORK]));
      const user = userEvent.setup();
      const { client } = renderPage();
      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));
      expect(await screen.findByRole("checkbox", { name: "Select Forked one" })).toBeDisabled();

      mine = page([{ ...MINE, runReadiness: BLOCKED.runReadiness }]);
      await act(() => client.invalidateQueries());

      await waitFor(() =>
        expect(screen.getByRole("checkbox", { name: "Select Forked one" })).toBeEnabled(),
      );
      await user.click(screen.getByRole("checkbox", { name: "Select Forked one" }));
      const bar = () => screen.getByRole("region", { name: "Run selection" });
      expect(bar()).toHaveTextContent("1 task version");

      // The blocked pick runs again: nothing is cut to fit, the run waits for an untick.
      mine = page([MINE]);
      await act(() => client.invalidateQueries());
      await waitFor(() => expect(bar()).toHaveTextContent("2 task versions"));
      expect(within(bar()).getByRole("alert")).toHaveTextContent(
        "A run holds at most 1 tasks; untick 1 to configure it.",
      );
      expect(screen.getByRole("button", { name: "Configure run (2)" })).toBeDisabled();
    });

    it("clears a pick that turned unrunnable from the page header", async () => {
      let mine = page([MINE]);
      mockTaskLists(() => mine, page([FORK]));
      const user = userEvent.setup();
      const { client } = renderPage();
      await user.click(await screen.findByRole("checkbox", { name: "Select Mine" }));

      mine = page([{ ...MINE, runReadiness: BLOCKED.runReadiness }]);
      await act(() => client.invalidateQueries());
      await screen.findByText(/not runnable/);
      const header = screen.getByRole("checkbox", { name: "Select this page of tasks" });
      expect(header).toBeEnabled();
      await user.click(header);

      expect(screen.getByRole("checkbox", { name: "Select Mine" })).not.toBeChecked();
      expect(screen.queryByRole("region", { name: "Run selection" })).toBeNull();
    });

    it("starts no selection create while another create is in flight", async () => {
      vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockReturnValue(
        new Promise(() => undefined),
      );
      const user = await selectBoth();
      await user.click(screen.getByRole("button", { name: "Create custom benchmark" }));
      const form = screen.getByRole("region", { name: "New custom benchmark" });
      await user.type(within(form).getByRole("textbox", { name: "name" }), "Other");
      await user.selectOptions(
        await within(form).findByRole("combobox", { name: "Add domain" }),
        "software_computing",
      );
      await user.selectOptions(
        within(form).getByRole("combobox", { name: "Add capability" }),
        "coding_software_maintenance",
      );
      await user.click(within(form).getByRole("button", { name: "Create benchmark" }));

      expect(screen.getByRole("button", { name: "Configure run (2)" })).toBeDisabled();
    });

    it("runs an exact match for an identity that cannot write, but creates none", async () => {
      identityStore.setIdentity(identityStore.PRESETS.lab);
      vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockResolvedValue(null);
      const create = vi.spyOn(customBenchmarksApi, "createCustomBenchmark");
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));

      expect(await screen.findByRole("alert")).toHaveTextContent("cannot create one");
      expect(screen.queryByRole("button", { name: "Create and configure run" })).toBeNull();
      expect(create).not.toHaveBeenCalled();
    });

    it("keeps a created benchmark whose append failed, holding its retry under another create", async () => {
      const created = customBenchmark({ benchmarkId: "new-benchmark", name: "Fresh", taskCount: 0 });
      const create = vi
        .spyOn(customBenchmarksApi, "createCustomBenchmark")
        .mockResolvedValue(created);
      const append = vi
        .spyOn(customBenchmarksApi, "appendOwnedTasks")
        .mockRejectedValue(new Error("conflict"));
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Create and configure run" }));

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Created Fresh, but its tasks were not added: conflict",
      );
      expect(screen.queryByTestId("run-launcher")).toBeNull();
      // Another create holds the retry too: its navigation would drop the append.
      create.mockReturnValue(new Promise(() => undefined));
      await user.click(screen.getByRole("button", { name: "Create custom benchmark" }));
      const form = screen.getByRole("region", { name: "New custom benchmark" });
      await user.type(within(form).getByRole("textbox", { name: "name" }), "Other");
      await user.selectOptions(
        await within(form).findByRole("combobox", { name: "Add domain" }),
        "software_computing",
      );
      await user.selectOptions(
        within(form).getByRole("combobox", { name: "Add capability" }),
        "coding_software_maintenance",
      );
      await user.click(within(form).getByRole("button", { name: "Create benchmark" }));
      expect(screen.getByRole("button", { name: "Add the tasks" })).toBeDisabled();
      expect(append).toHaveBeenCalledTimes(1);
    });

    it("adds the tasks on retry after a failed append", async () => {
      const created = customBenchmark({ benchmarkId: "new-benchmark", name: "Fresh", taskCount: 0 });
      const create = vi
        .spyOn(customBenchmarksApi, "createCustomBenchmark")
        .mockResolvedValue(created);
      const append = vi
        .spyOn(customBenchmarksApi, "appendOwnedTasks")
        .mockRejectedValueOnce(new Error("conflict"))
        .mockResolvedValue({ ...created, taskCount: 2 });
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Create and configure run" }));
      await user.click(await screen.findByRole("button", { name: "Add the tasks" }));

      expect(await screen.findByTestId("run-launcher")).toHaveTextContent("new-benchmark:2");
      expect(create).toHaveBeenCalledTimes(1);
      expect(append).toHaveBeenCalledTimes(2);
    });

    it("stops with the error when the match fails, offering no create", async () => {
      vi.spyOn(customBenchmarksApi, "findExactBenchmark").mockRejectedValue(new Error("offline"));
      const create = vi.spyOn(customBenchmarksApi, "createCustomBenchmark");
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));

      expect(await screen.findByRole("alert")).toHaveTextContent("offline");
      expect(screen.queryByRole("button", { name: "Create and configure run" })).toBeNull();
      expect(create).not.toHaveBeenCalled();
    });

    it("shows a create refusal under the form and adds nothing", async () => {
      vi.spyOn(customBenchmarksApi, "createCustomBenchmark").mockRejectedValue(
        new Error("name already used"),
      );
      const append = vi.spyOn(customBenchmarksApi, "appendOwnedTasks");
      const user = await selectBoth();

      await user.click(screen.getByRole("button", { name: "Configure run (2)" }));
      await user.click(await screen.findByRole("button", { name: "Create and configure run" }));

      expect(await screen.findByRole("alert")).toHaveTextContent("name already used");
      expect(append).not.toHaveBeenCalled();
      expect(screen.queryByTestId("run-launcher")).not.toBeInTheDocument();
    });
  });
});
