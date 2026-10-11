import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Page, TaskSummary } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as orgsApi from "@/data/orgs-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as runsApi from "@/data/runs-client";
import * as skill2envApi from "@/data/skill2env-client";
import { TEST_TAXONOMY, customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as identityStore from "@/lib/identity-store";

import TasksPage from "./page";

const routerPush = vi.hoisted(() => vi.fn());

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

const EMPTY_PAGE: Page<TaskSummary> = { items: [], total: 0, limit: 50, offset: 0 };

/** Answers the own-tasks listing with `mine` and the forks listing with `forks`. */
function mockTaskLists(
  mine: (offset: number) => Page<TaskSummary>,
  forks: Page<TaskSummary> | (() => Promise<Page<TaskSummary>>) = EMPTY_PAGE,
) {
  return vi
    .spyOn(api, "fetchTaskList")
    .mockImplementation(async (offset = 0, _limit, _signal, filters) => {
      if (!filters?.forked) return mine(offset);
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
    expect(within(row).getByRole("link")).toHaveAttribute(
      "href", "/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    );
    expect(screen.queryByText(/only you can see/)).not.toBeInTheDocument();
  });

  it("analyzes the selected tasks' latest finished runs as one report", async () => {
    mockTaskLists(() => taskPage(0, "Page zero"));
    const runs = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [{ jobId: "5f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10", status: "succeeded" }] as unknown as runsApi.Run[],
      total: 1,
      limit: 20,
      offset: 0,
    });
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
      plugin: "run-analysis",
      version: "0.3.0",
      targets: ["round", "run_group", "jobs"],
      refusal: null,
    });
    const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue({} as analysesApi.Analysis);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const user = userEvent.setup();

    renderPage();

    expect(screen.queryByRole("button", { name: /Analyze .* selected/ })).toBeNull();
    await user.click(await screen.findByRole("checkbox", { name: "Select acme/page-zero" }));
    await user.click(await screen.findByRole("button", { name: "Analyze 1 selected" }));

    await vi.waitFor(() =>
      expect(launch).toHaveBeenCalledWith({ kind: "jobs", jobIds: ["5f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10"] }),
    );
    expect(runs).toHaveBeenCalledWith(
      expect.objectContaining({ taskId: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3" }),
    );
  });

  it("analyzes tasks picked on different pages together (CI review, PR 819)", async () => {
    mockTaskLists((offset) => (offset === 0 ? taskPage(0, "Page zero") : taskPage(1, "Page one")));
    const runs = vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => ({
      items: [{ jobId: `job-${query?.taskId}`, status: "succeeded" }] as unknown as runsApi.Run[],
      total: 1,
      limit: 1,
      offset: 0,
    }));
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
      plugin: "run-analysis",
      version: "0.3.0",
      targets: ["round", "run_group", "jobs"],
      refusal: null,
    });
    const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue({} as analysesApi.Analysis);
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("checkbox", { name: "Select acme/page-zero" }));
    await user.click(screen.getByRole("button", { name: "Next page" }));
    await user.click(await screen.findByRole("checkbox", { name: "Select acme/page-one" }));
    await user.click(await screen.findByRole("button", { name: "Analyze 2 selected" }));

    await vi.waitFor(() => expect(launch).toHaveBeenCalled());
    expect(runs.mock.calls.map(([query]) => query?.taskId).sort()).toEqual([
      "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
    ]);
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
      0,
      50,
      expect.anything(),
      { contributorId: "dev-contributor", provenance: "contributed" },
    );
    // Forks keep benchmark provenance, so they are asked for separately.
    expect(load).toHaveBeenCalledWith(0, 50, expect.anything(), {
      contributorId: "dev-contributor",
      provenance: "benchmark_reference",
      forked: true,
    });
  });

  it("shows the org as author and offers no Fork on any row", async () => {
    mockTaskLists(() => ({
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
    const load = vi.spyOn(api, "fetchTaskList").mockResolvedValue(EMPTY_PAGE);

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
});
