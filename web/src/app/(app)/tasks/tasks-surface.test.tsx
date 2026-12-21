import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TRACE_TO_SKILL } from "@/components/agent-traces";
import * as analysesApi from "@/data/analyses-client";
import * as authoringApi from "@/data/authoring-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import * as organizationsApi from "@/data/organizations-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";

import { EMPTY_PAGE, mockPageDefaults, mockTaskLists, ownTask, renderPage } from "./page.test-support";
import { TasksSurface } from "./tasks-surface";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

beforeEach(mockPageDefaults);

afterEach(() => {
  vi.restoreAllMocks();
  routerPush.mockReset();
});

describe("TasksSurface sidebar and category views", () => {
  it("defaults to My benchmarks with sidebar links, counts, and aria-current", async () => {
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Suite A" }),
      customBenchmark({ benchmarkId: "b-2", name: "Suite B" }),
    ]);
    mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: 12,
      items: [ownTask({ title: "Authored task" })],
    }));

    renderPage();

    const nav = screen.getByRole("navigation", { name: "Evaluations sections" });
    const links = within(nav).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/tasks",
      "/tasks?section=tasks",
      "/tasks?section=evals",
      "/tasks?section=workflows",
    ]);
    const [benchmarksLink, tasksLink, evalsLink, workflowsLink] = links;
    expect(benchmarksLink).toHaveAttribute("aria-current", "page");
    expect(tasksLink).not.toHaveAttribute("aria-current");
    expect(evalsLink).toHaveTextContent(/^Evals$/);
    expect(workflowsLink).toHaveTextContent(/^Workflows$/);
    expect(await within(benchmarksLink!).findByText("2")).toBeVisible();
    expect(await within(tasksLink!).findByText("12")).toBeVisible();
    expect(screen.queryByRole("tablist", { name: "Benchmark views" })).not.toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Evaluations" })).not.toBeInTheDocument();
  });

  it("isolates organization benchmark and task queries to their owning categories", async () => {
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });
    const orgBenchmarks = vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "org-b", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    const orgTasks = vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue({
      items: [ownTask({ id: "org-t", title: "Org task", contributorId: "teammate" })],
      total: 1,
      limit: 50,
      offset: 0,
    });
    mockTaskLists(() => EMPTY_PAGE);

    const benchView = renderPage({ section: "benchmarks" });
    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /My organization 1/ })).toBeVisible();
    expect(orgBenchmarks).toHaveBeenCalledTimes(1);
    expect(orgTasks).not.toHaveBeenCalled();
    benchView.unmount();

    orgBenchmarks.mockClear();
    orgTasks.mockClear();

    renderPage({ section: "tasks" });
    const nav = screen.getByRole("navigation", { name: "Evaluations sections" });
    expect(within(nav).getByRole("link", { name: /Tasks/ })).toHaveAttribute("aria-current", "page");
    const tasksTabs = await screen.findByRole("tablist", { name: "Tasks views" });
    const orgTab = await within(tasksTabs).findByRole("tab", { name: /My organization 1/ });
    await userEvent.setup().click(orgTab);
    expect(await screen.findByRole("table", { name: "Organization tasks" })).toBeVisible();
    expect(orgTasks).toHaveBeenCalledTimes(1);
    expect(orgBenchmarks).not.toHaveBeenCalled();
  });

  it("switches My benchmarks sub-tabs in place while preserving docs query params", async () => {
    window.history.replaceState(null, "", "/tasks?docs=tasks&docsBlock=");
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite" }),
    ]);
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-shared", name: "Shared suite", ownerId: "other", canShare: false }),
    ]);
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });
    vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "b-org", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage();

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();

    await user.click(within(tablist).getByRole("tab", { name: /Shared with me 1/ }));
    expect(within(tablist).getByRole("tab", { name: /Shared with me 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Shared suite/ })).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&tab=shared");

    await user.click(within(tablist).getByRole("tab", { name: /My organization 1/ }));
    expect(within(tablist).getByRole("tab", { name: /My organization 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Org suite/ })).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&tab=organization");

    await user.click(within(tablist).getByRole("tab", { name: /My benchmarks 1/ }));
    expect(window.location.search).toBe("?docs=tasks&docsBlock=");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
  });

  it("keeps My benchmarks active when organization lookup resolves after leaving ?tab=shared", async () => {
    window.history.replaceState(null, "", "/tasks?tab=shared");
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite" }),
    ]);
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-shared", name: "Shared suite", ownerId: "other", canShare: false }),
    ]);
    let resolveOrgs!: (value: organizationsApi.BillingOrganizations) => void;
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockImplementation(
      () => new Promise((resolve) => { resolveOrgs = resolve; }),
    );
    vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "b-org", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage({ tab: "shared" });

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /Shared with me 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Shared suite/ })).toBeVisible();

    await user.click(within(tablist).getByRole("tab", { name: /My benchmarks 1/ }));
    expect(window.location.search).toBe("");
    expect(within(tablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();

    resolveOrgs({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });

    await screen.findByRole("tab", { name: /My organization 1/ });
    const updatedTablist = screen.getByRole("tablist", { name: "Benchmark views" });
    expect(within(updatedTablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
    expect(screen.queryByRole("link", { name: /Shared suite/ })).not.toBeInTheDocument();
    expect(window.location.search).toBe("");
  });

  it("initializes the active benchmark tab from the current URL even when initialTab is retained", async () => {
    window.history.replaceState(null, "", "/tasks");
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite" }),
    ]);
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-shared", name: "Shared suite", ownerId: "other", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <TasksSurface tab="shared" />
      </QueryClientProvider>,
    );

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
    expect(screen.queryByRole("link", { name: /Shared suite/ })).not.toBeInTheDocument();
  });

  it("keeps owned benchmark card interactions mounted when organization lookup resolves", async () => {
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite", canShare: true }),
    ]);
    let resolveOrgs!: (value: organizationsApi.BillingOrganizations) => void;
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockImplementation(
      () => new Promise((resolve) => { resolveOrgs = resolve; }),
    );
    vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "b-org", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage();

    const actionsButton = await screen.findByRole("button", { name: "Actions for Owned suite" });
    await user.click(actionsButton);
    expect(screen.getByRole("menu")).toBeVisible();

    resolveOrgs({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });

    await screen.findByRole("tab", { name: /My organization 1/ });
    expect(screen.getByRole("menu")).toBeVisible();
  });

  it("consolidates Tasks, Drafts, Forks, and conditional My organization into sub-tabs with URL sync", async () => {
    window.history.replaceState(null, "", "/tasks?docs=tasks&docsBlock=");
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([
      { draftId: "d-1", org: "dev-contributor", name: "draft-one", state: "draft", updatedAt: "2026-10-12T12:00:00Z" },
    ]);
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });
    vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue({
      items: [ownTask({ id: "org-t", title: "Org task", contributorId: "teammate" })],
      total: 1,
      limit: 50,
      offset: 0,
    });
    mockTaskLists(
      () => ({ items: [ownTask({ id: "t-1", title: "Owned task" })], total: 1, limit: 50, offset: 0 }),
      { items: [ownTask({ id: "f-1", title: "Forked task", provenance: "benchmark_reference" })], total: 1, limit: 50, offset: 0 },
    );
    const user = userEvent.setup();

    renderPage({ section: "tasks" });

    const tablist = await screen.findByRole("tablist", { name: "Tasks views" });
    expect(within(tablist).getByRole("tab", { name: /Tasks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Owned task")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Collapse / })).not.toBeInTheDocument();

    await user.click(within(tablist).getByRole("tab", { name: /Drafts 1/ }));
    expect(within(tablist).getByRole("tab", { name: /Drafts 1/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("link", { name: /draft-one/ })).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks&tab=drafts");

    await user.click(within(tablist).getByRole("tab", { name: /Forks 1/ }));
    expect(within(tablist).getByRole("tab", { name: /Forks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Forked task")).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks&tab=forks");

    const orgTab = await within(tablist).findByRole("tab", { name: /My organization 1/ });
    await user.click(orgTab);
    expect(orgTab).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Org task")).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks&tab=organization");

    await user.click(within(tablist).getByRole("tab", { name: /Tasks 1/ }));
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks");
    expect(await screen.findByText("Owned task")).toBeVisible();
  });

  it("renders clean empty states and Retry alerts on Drafts and Forks tabs", async () => {
    mockTaskLists(() => EMPTY_PAGE, EMPTY_PAGE);
    const user = userEvent.setup();

    const emptyView = renderPage({ section: "tasks" });
    const tablist = await screen.findByRole("tablist", { name: "Tasks views" });
    expect(within(tablist).queryByRole("tab", { name: /My organization/ })).not.toBeInTheDocument();

    await user.click(within(tablist).getByRole("tab", { name: /Drafts 0/ }));
    expect(await screen.findByText("No drafts yet.")).toBeVisible();

    await user.click(within(tablist).getByRole("tab", { name: /Forks 0/ }));
    expect(await screen.findByText(/No forks yet\./)).toBeVisible();
    expect(screen.getByRole("link", { name: "benchmark" })).toHaveAttribute("href", "/benchmarks");
    emptyView.unmount();

    vi.spyOn(authoringApi, "fetchDraftList").mockRejectedValueOnce(new Error("drafts down")).mockResolvedValue([]);
    renderPage({ section: "tasks", tab: "drafts" });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not load your drafts.");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No drafts yet.")).toBeVisible();
  });

  it("keeps open task actions and Tasks tab active when organization lookup resolves", async () => {
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockImplementation(
      () => new Promise((resolve) => {
        resolveOrgs = resolve;
      }),
    );
    let resolveOrgs!: (value: organizationsApi.BillingOrganizations) => void;
    vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue({
      items: [ownTask({ id: "org-t", title: "Org task", contributorId: "teammate" })],
      total: 1,
      limit: 50,
      offset: 0,
    });
    mockTaskLists(() => ({ items: [ownTask({ id: "t-1", title: "Owned task" })], total: 1, limit: 50, offset: 0 }));
    const user = userEvent.setup();

    renderPage({ section: "tasks", tab: "forks" });
    await user.click(await screen.findByRole("tab", { name: /Tasks 1/ }));
    expect(window.location.search).toBe("?section=tasks");

    const actions = await screen.findByRole("button", { name: /^Actions for .*page-zero/ });
    await user.click(actions);
    expect(screen.getByRole("menu")).toBeVisible();

    resolveOrgs({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });

    await screen.findByRole("tab", { name: /My organization 1/ });
    expect(screen.getByRole("tab", { name: /Tasks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("menu")).toBeVisible();
    expect(window.location.search).toBe("?section=tasks");
  });

  it("keeps inline header creation forms usable from the Tasks section", async () => {
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage({ section: "tasks" });

    await user.click(screen.getByRole("button", { name: "New task" }));
    expect(screen.getByRole("button", { name: "Create draft" })).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Create custom benchmark" }));
    expect(screen.getByRole("region", { name: "New custom benchmark" })).toBeVisible();
  });

  it("preserves SelectionRun across section switches", async () => {
    const task = ownTask({ id: "t-1", title: "Selected task" });
    mockTaskLists(() => ({ items: [task], total: 1, limit: 50, offset: 0 }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });
    const user = userEvent.setup();

    const view = render(
      <QueryClientProvider client={client}>
        <TasksSurface section="tasks" />
      </QueryClientProvider>,
    );

    await user.click(await screen.findByRole("checkbox", { name: "Select Selected task" }));
    expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version");

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="benchmarks" />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version"),
    );
    expect(screen.getByRole("region", { name: "My benchmarks" })).toBeVisible();
  });

  it("surfaces shared and organization benchmark read errors inline with Retry", async () => {
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockRejectedValueOnce(new Error("down"));
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockRejectedValueOnce(new Error("down"));
    mockTaskLists(() => EMPTY_PAGE);

    renderPage();

    const alerts = await screen.findAllByRole("alert");
    expect(alerts.map((node) => node.textContent)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("Could not load shared benchmarks."),
        expect.stringContaining("Could not load your organization's work."),
      ]),
    );
  });

  it("resets selection and forms cleanly when identity changes on benchmarks", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    mockTaskLists(() => EMPTY_PAGE);

    renderPage();

    expect(await screen.findByText(/Read-only identity/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "New task" })).not.toBeInTheDocument();
  });

  it("renders Evals blank without drafts, org, or trace fetches and keeps header creation forms usable", async () => {
    const draftsSpy = vi.spyOn(authoringApi, "fetchDraftList");
    const orgsSpy = vi.spyOn(organizationsApi, "fetchBillingOrganizations");
    const tracesSpy = vi.spyOn(tracesApi, "fetchTraceFolders");
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage({ section: "evals" });

    const nav = screen.getByRole("navigation", { name: "Evaluations sections" });
    expect(within(nav).getByRole("link", { name: "Evals" })).toHaveAttribute("aria-current", "page");
    const evalsSection = screen.getByRole("region", { name: "Evals" });
    expect(evalsSection).toBeEmptyDOMElement();
    expect(draftsSpy).not.toHaveBeenCalled();
    expect(orgsSpy).not.toHaveBeenCalled();
    expect(tracesSpy).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "New task" }));
    expect(screen.getByRole("button", { name: "Create draft" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Create custom benchmark" }));
    expect(screen.getByRole("region", { name: "New custom benchmark" })).toBeVisible();
  });

  it("renders Workflows blank when trace-to-skill is unavailable or admin-hidden, and shows Agent traces when open", async () => {
    mockTaskLists(() => EMPTY_PAGE);

    const hiddenView = renderPage({ section: "workflows" });
    const nav = screen.getByRole("navigation", { name: "Evaluations sections" });
    expect(within(nav).getByRole("link", { name: "Workflows" })).toHaveAttribute("aria-current", "page");
    const workflowsSection = screen.getByRole("region", { name: "Workflows" });
    await waitFor(() => expect(workflowsSection).toBeEmptyDOMElement());
    expect(screen.queryByRole("region", { name: "Agent traces" })).not.toBeInTheDocument();
    hiddenView.unmount();

    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockImplementation(async (signal, plugin) => {
      if (plugin === TRACE_TO_SKILL) return { plugin: TRACE_TO_SKILL, version: "0.1.0", targets: [], refusal: null };
      throw new datasetApi.DatasetRequestError("unknown_plugin", 404);
    });
    const folder = {
      folder_id: "f-1",
      owner_id: identityStore.PRESETS.contributor.userId,
      name: "Workflow traces",
      created_at: "2026-12-04T10:00:00Z",
    };
    vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
    vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...folder, groups: [] });

    // Agent traces no longer renders under My benchmarks.
    const benchmarksView = renderPage({ section: "benchmarks" });
    await waitFor(() => expect(screen.queryByRole("region", { name: "Agent traces" })).not.toBeInTheDocument());
    benchmarksView.unmount();

    // Agent traces renders under Workflows when trace-to-skill allows the caller.
    const user = userEvent.setup();
    renderPage({ section: "workflows" });
    const tracesSection = await screen.findByRole("region", { name: "Agent traces" });
    expect(await within(tracesSection).findByRole("listitem", { name: "Workflow traces" })).toBeVisible();

    await user.click(screen.getByRole("button", { name: "New task" }));
    expect(screen.getByRole("button", { name: "Create draft" })).toBeVisible();
  });
});
