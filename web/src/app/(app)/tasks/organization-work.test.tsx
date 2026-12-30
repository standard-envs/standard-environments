import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import * as authoringApi from "@/data/authoring-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { useCustomBenchmarks } from "@/data/custom-benchmarks-hooks";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import type { CorpusTaskPage } from "@/data/dataset-client";
import { useInfiniteOwnTaskRows, useOwnTaskRows } from "@/data/hooks";
import * as organizationsApi from "@/data/organizations-client";
import type { BillingKind } from "@/data/organizations-client";
import * as personNamesApi from "@/data/person-names-client";
import { PRESETS } from "@/lib/identity-store";

import { BenchmarksPane } from "./benchmarks-pane";
import { EMPTY_PAGE, ownTask } from "./page.test-support";
import { TasksPane } from "./tasks-pane";

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

const WRITE_CAPS = {
  canWrite: true,
  canReview: false,
  canRunBenchmarks: true,
  isAdmin: false,
  isDev: false,
  isOperator: false,
  isOwner: false,
  maySwitchRoles: false,
};

/** A teammate's task page from *offset*, of *total*. */
function taskPage(offset: number, total: number): CorpusTaskPage {
  const task = ownTask({
    id: `00000000-0000-4000-8000-${String(offset).padStart(12, "0")}`,
    contributorId: "ana",
    title: `Task ${offset}`,
  });
  return { items: [task], total, limit: 50, offset };
}

/** Seed billing organizations for *kinds* and return a fresh query client. */
function seedOrgs(...kinds: BillingKind[]): QueryClient {
  vi.spyOn(organizationsApi, "fetchBillingOrganizations").mockResolvedValue({
    organizations: kinds.map((kind) => ({ organizationId: kind, name: kind, kind, role: "member" })),
    invitations: [],
  });
  return new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
}

/** Harness mounting the shipped BenchmarksPane with the contributor's benchmark query. */
function OrganizationBenchmarksHarness() {
  const benchmarks = useCustomBenchmarks(PRESETS.contributor.userId);
  return <BenchmarksPane identity={PRESETS.contributor} benchmarks={benchmarks} initialTab="organization" actions={null} creationForm={null} />;
}

/** Harness mounting the shipped TasksPane at `?section=tasks&tab=organization`. */
function OrganizationTasksHarness() {
  const tasksQuery = useInfiniteOwnTaskRows(PRESETS.contributor.userId, 50, { provenance: "contributed" });
  const forks = useOwnTaskRows(PRESETS.contributor.userId, 0, 50, { provenance: "benchmark_reference", forked: true });
  return (
    <TasksPane
      identity={PRESETS.contributor}
      capabilities={WRITE_CAPS}
      initialTab="organization"
      tasksQuery={tasksQuery}
      forks={forks}
      setForkOffset={() => undefined}
      selectionFor={() => ({
        isSelected: () => false,
        isDisabled: () => false,
        onToggle: () => undefined,
        header: { label: "Select", checked: false, indeterminate: false, disabled: true, onToggle: () => undefined },
      })}
      unpick={() => undefined}
      selectionHeld={false}
    />
  );
}

/** Render the shipped BenchmarksPane at `?tab=organization` for an account in organizations of *kinds*. */
function renderOrgBenchmarks(...kinds: BillingKind[]) {
  window.history.replaceState(null, "", "/tasks?tab=organization");
  const client = seedOrgs(...kinds);
  render(
    <QueryClientProvider client={client}>
      <OrganizationBenchmarksHarness />
    </QueryClientProvider>,
  );
  return client;
}

/** Render the shipped TasksPane at `?section=tasks&tab=organization` for an account in organizations of *kinds*. */
function renderOrgTasks(...kinds: BillingKind[]) {
  window.history.replaceState(null, "", "/tasks?section=tasks&tab=organization");
  const client = seedOrgs(...kinds);
  render(
    <QueryClientProvider client={client}>
      <OrganizationTasksHarness />
    </QueryClientProvider>,
  );
  return client;
}

beforeEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/tasks");
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(
    new Map([["ana", { name: "Ana Reyes", role: "contributor" }]]),
  );
  vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchSharedCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
    customBenchmark({ name: "Team benchmark", ownerId: "ana", canEdit: false, canShare: false }),
  ]);
  vi.spyOn(datasetApi, "fetchOwnTaskPage").mockResolvedValue(EMPTY_PAGE);
  vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockImplementation(async ({ offset }) => taskPage(offset, 1));
});

describe("BenchmarksPane organization benchmarks", () => {
  it("lists a shared organization's benchmarks without reading organization tasks", async () => {
    renderOrgBenchmarks("personal", "shared");

    const section = await screen.findByRole("region", { name: "My organization" });
    expect(await within(section).findByRole("link", { name: /Team benchmark/ })).toHaveAttribute(
      "href",
      "/benchmarks/custom/5d0c1e2f-0000-4000-8000-00000000c0de",
    );
    expect(datasetApi.fetchOrganizationTaskPage).not.toHaveBeenCalled();
  });

  it("shows nothing and reads nothing for an account in no shared organization", async () => {
    const client = renderOrgBenchmarks("personal", "internal");

    await waitFor(() => expect(organizationsApi.fetchBillingOrganizations).toHaveBeenCalled());
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByRole("region", { name: "My organization" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /My organization/ })).not.toBeInTheDocument();
    expect(customBenchmarksApi.fetchOrganizationBenchmarks).not.toHaveBeenCalled();
  });

  it("shows no empty tab or section before a teammate has made a benchmark", async () => {
    vi.mocked(customBenchmarksApi.fetchOrganizationBenchmarks).mockResolvedValue([]);
    const client = renderOrgBenchmarks("shared");

    await waitFor(() => expect(customBenchmarksApi.fetchOrganizationBenchmarks).toHaveBeenCalled());
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByRole("region", { name: "My organization" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /My organization/ })).not.toBeInTheDocument();
  });

  it("retries failed organization benchmark reads and isolates organization switches", async () => {
    vi.mocked(customBenchmarksApi.fetchOrganizationBenchmarks).mockRejectedValueOnce(new Error("down"));
    const client = renderOrgBenchmarks("shared");

    await userEvent.setup().click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("link", { name: /Team benchmark/ })).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    vi.mocked(customBenchmarksApi.fetchOrganizationBenchmarks).mockReturnValue(new Promise(() => undefined));
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "another", name: "Another", kind: "shared", role: "member" }],
      invitations: [],
    });
    void client.invalidateQueries();
    await waitFor(() => expect(screen.queryByRole("link", { name: /Team benchmark/ })).not.toBeInTheDocument());
  });
});

describe("TasksPane organization tasks", () => {
  it("lists a shared organization's tasks with authors without reading organization benchmarks", async () => {
    renderOrgTasks("personal", "shared");

    const section = await screen.findByRole("region", { name: "My organization" });
    const tasks = await within(section).findByRole("table", { name: "Organization tasks" });
    expect(within(tasks).getByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      "/tasks/00000000-0000-4000-8000-000000000000",
    );
    expect(await within(tasks).findByText("Ana Reyes")).toBeVisible();
    expect(within(tasks).queryByRole("checkbox")).not.toBeInTheDocument();
    expect(customBenchmarksApi.fetchOrganizationBenchmarks).not.toHaveBeenCalled();
  });

  it("shows nothing and reads nothing for an account in no shared organization", async () => {
    const client = renderOrgTasks("personal", "internal");

    await waitFor(() => expect(organizationsApi.fetchBillingOrganizations).toHaveBeenCalled());
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByRole("region", { name: "My organization" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /My organization/ })).not.toBeInTheDocument();
    expect(datasetApi.fetchOrganizationTaskPage).not.toHaveBeenCalled();
  });

  it("shows no empty tab or section before a teammate has made a task", async () => {
    vi.mocked(datasetApi.fetchOrganizationTaskPage).mockResolvedValue(EMPTY_PAGE);
    const client = renderOrgTasks("shared");

    await waitFor(() => expect(datasetApi.fetchOrganizationTaskPage).toHaveBeenCalled());
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByRole("region", { name: "My organization" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /My organization/ })).not.toBeInTheDocument();
  });

  it("pages through the tasks, and steps back from a last page that empties", async () => {
    vi.mocked(datasetApi.fetchOrganizationTaskPage).mockImplementation(async ({ offset }) => taskPage(offset, 51));
    const client = renderOrgTasks("shared");
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Next tasks" }));
    expect(await screen.findByText("Task 50")).toBeVisible();
    expect(screen.getByRole("button", { name: "Next tasks" })).toBeDisabled();

    vi.mocked(datasetApi.fetchOrganizationTaskPage).mockImplementation(async ({ offset }) =>
      offset === 0 ? taskPage(0, 1) : { items: [], total: 1, limit: 50, offset },
    );
    await client.invalidateQueries({ queryKey: ["tasks"] });
    expect(await screen.findByText("Task 0")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Next tasks" })).not.toBeInTheDocument();
  });

  it("says when the tasks could not be read, and retries them", async () => {
    vi.mocked(datasetApi.fetchOrganizationTaskPage).mockRejectedValueOnce(new Error("down"));
    renderOrgTasks("shared");

    await userEvent.setup().click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Task 0")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says so when the organizations themselves could not be read, and reads them again", async () => {
    vi.spyOn(organizationsApi, "fetchBillingOrganizations").mockRejectedValueOnce(new Error("down"));
    renderOrgTasks("shared");

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your organization's work.");
    expect(datasetApi.fetchOrganizationTaskPage).not.toHaveBeenCalled();
    await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Task 0")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows none of one organization's tasks to a member of another while that one's are being read", async () => {
    const client = renderOrgTasks("shared");
    expect(await screen.findByText("Task 0")).toBeVisible();

    vi.mocked(datasetApi.fetchOrganizationTaskPage).mockReturnValue(new Promise(() => undefined));
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "another", name: "Another", kind: "shared", role: "member" }],
      invitations: [],
    });
    void client.invalidateQueries();

    await waitFor(() => expect(screen.queryByText("Task 0")).not.toBeInTheDocument());
  });
});
