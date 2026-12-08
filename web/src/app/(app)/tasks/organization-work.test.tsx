import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import type { CorpusTaskPage } from "@/data/dataset-client";
import * as organizationsApi from "@/data/organizations-client";
import type { BillingKind } from "@/data/organizations-client";
import * as personNamesApi from "@/data/person-names-client";
import { PRESETS } from "@/lib/identity-store";

import { OrganizationWork } from "./organization-work";
import { EMPTY_PAGE, ownTask } from "./page.test-support";

/** A teammate's task page from *offset*, of *total*. */
function taskPage(offset: number, total: number): CorpusTaskPage {
  const task = ownTask({ id: `00000000-0000-4000-8000-${String(offset).padStart(12, "0")}`, contributorId: "ana", title: `Task ${offset}` });
  return { items: [task], total, limit: 50, offset };
}

/** Render the section for an account in organizations of these *kinds*. */
function renderWork(...kinds: BillingKind[]) {
  vi.spyOn(organizationsApi, "fetchBillingOrganizations").mockResolvedValue({
    organizations: kinds.map((kind) => ({ organizationId: kind, name: kind, kind, role: "member" })),
    invitations: [],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(<QueryClientProvider client={client}><OrganizationWork identity={PRESETS.contributor} /></QueryClientProvider>);
  return client;
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map([["ana", { name: "Ana Reyes", role: "contributor" }]]));
  vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([customBenchmark({ name: "Team benchmark", ownerId: "ana", canEdit: false, canShare: false })]);
  vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockImplementation(async ({ offset }) => taskPage(offset, 1));
});

it("lists a shared organization's benchmarks and tasks, with who made each task", async () => {
  renderWork("personal", "shared");

  const section = await screen.findByRole("region", { name: "My organization" });
  expect(await within(section).findByRole("link", { name: /Team benchmark/ })).toHaveAttribute("href", "/benchmarks/custom/5d0c1e2f-0000-4000-8000-00000000c0de");
  const tasks = await within(section).findByRole("table", { name: "Organization tasks" });
  expect(within(tasks).getByRole("link", { name: "Open" })).toHaveAttribute("href", "/tasks/00000000-0000-4000-8000-000000000000");
  expect(await within(tasks).findByText("Ana Reyes")).toBeVisible();
  expect(within(tasks).queryByRole("checkbox")).not.toBeInTheDocument();
});

it("shows nothing and reads nothing for an account in no shared organization", async () => {
  const client = renderWork("personal", "internal");

  await waitFor(() => expect(organizationsApi.fetchBillingOrganizations).toHaveBeenCalled());
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByRole("region", { name: "My organization" })).not.toBeInTheDocument();
  expect(customBenchmarksApi.fetchOrganizationBenchmarks).not.toHaveBeenCalled();
  expect(datasetApi.fetchOrganizationTaskPage).not.toHaveBeenCalled();
});

it("shows no empty section before a teammate has made anything", async () => {
  vi.mocked(customBenchmarksApi.fetchOrganizationBenchmarks).mockResolvedValue([]);
  vi.mocked(datasetApi.fetchOrganizationTaskPage).mockResolvedValue(EMPTY_PAGE);
  const client = renderWork("shared");

  await waitFor(() => expect(datasetApi.fetchOrganizationTaskPage).toHaveBeenCalled());
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByRole("region", { name: "My organization" })).not.toBeInTheDocument();
});

it("pages through the tasks, and steps back from a last page that empties", async () => {
  vi.mocked(datasetApi.fetchOrganizationTaskPage).mockImplementation(async ({ offset }) => taskPage(offset, 51));
  const client = renderWork("shared");
  const user = userEvent.setup();

  await user.click(await screen.findByRole("button", { name: "Next tasks" }));
  expect(await screen.findByText("Task 50")).toBeVisible();
  expect(screen.getByRole("button", { name: "Next tasks" })).toBeDisabled();

  vi.mocked(datasetApi.fetchOrganizationTaskPage).mockImplementation(async ({ offset }) =>
    offset === 0 ? taskPage(0, 1) : { items: [], total: 1, limit: 50, offset });
  await client.invalidateQueries({ queryKey: ["tasks"] });
  expect(await screen.findByText("Task 0")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Next tasks" })).not.toBeInTheDocument();
});

it("says the lists could not be read, and reads the failed one again", async () => {
  vi.mocked(datasetApi.fetchOrganizationTaskPage).mockRejectedValueOnce(new Error("down"));
  renderWork("shared");

  await userEvent.setup().click(await screen.findByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Task 0")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(customBenchmarksApi.fetchOrganizationBenchmarks).toHaveBeenCalledTimes(1);
});

it("says so when the organizations themselves could not be read, and reads them again", async () => {
  vi.spyOn(organizationsApi, "fetchBillingOrganizations").mockRejectedValueOnce(new Error("down"));
  renderWork("shared");

  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your organization's work.");
  expect(datasetApi.fetchOrganizationTaskPage).not.toHaveBeenCalled();
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Task 0")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("shows none of one organization's work to a member of another while that one's is still being read", async () => {
  const client = renderWork("shared");
  expect(await screen.findByText("Task 0")).toBeVisible();
  expect(await screen.findByRole("link", { name: /Team benchmark/ })).toBeVisible();

  vi.mocked(datasetApi.fetchOrganizationTaskPage).mockReturnValue(new Promise(() => undefined));
  vi.mocked(customBenchmarksApi.fetchOrganizationBenchmarks).mockReturnValue(new Promise(() => undefined));
  vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
    organizations: [{ organizationId: "another", name: "Another", kind: "shared", role: "member" }],
    invitations: [],
  });
  void client.invalidateQueries();

  await waitFor(() => expect(screen.queryByText("Task 0")).not.toBeInTheDocument());
  expect(screen.queryByRole("link", { name: /Team benchmark/ })).not.toBeInTheDocument();
});
