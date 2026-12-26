import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { qaRequest } from "@/data/task-qa-client";
import { mount, preparedRevision, row } from "./refinement-test-helpers";

vi.mock("@/data/task-qa-client", () => ({ qaRequest: vi.fn() }));
vi.mock("@/data/plugin-settings-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/plugin-settings-client")>(),
  fetchPluginSettings: vi.fn().mockResolvedValue([
    { plugin: "skill-refinement", agent: "claude-code", model: "sonnet" },
  ]),
}));
vi.mock("@/data/custom-benchmarks-client", () => ({
  fetchCustomBenchmark: vi.fn().mockResolvedValue({ benchmarkId: "benchmark", visibility: "private" }),
  fetchCustomBenchmarks: vi.fn().mockResolvedValue([]),
  fetchCustomBenchmarkMembers: vi.fn().mockResolvedValue({ items: [], total: 0 }),
}));
vi.mock("./experiment", () => ({ Experiment: () => <p>Comparison launcher</p> }));

/** Browsing an older proposal is explicit and does not activate or prepare it. */
it("defaults history to its latest revision and opens older revisions explicitly", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return ["Latest objective", "Older objective"].map((objective, index) => ({
      refinement_id: `revision-${index}`, objective, status: "prepared", candidate: {},
      feedback: [], experiment: null, evaluation: {}, target: {},
    }));
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Latest objective");
  expect(screen.queryByText("Older objective")).not.toBeInTheDocument();
  await userEvent.click(screen.getByText("Refinement history · newest first"));
  await userEvent.selectOptions(screen.getByLabelText("Saved revision"), "revision-1");
  expect(screen.getByRole("heading", { name: "Older objective" })).toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: "Latest objective" })).toBeInTheDocument();
  expect(screen.getAllByRole("heading", { name: "Latest objective" })).toHaveLength(1);
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/decision") || path.endsWith("/refinements"))).toBe(false);
});

/** A restored conversation keeps its newest proposal visible without opening the selector history. */
it("restores the newest proposal as the current card after remount", async () => {
  let objective = "First saved proposal";
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ ...preparedRevision({ objective, editable_paths: [], prompt_workspace: true }), refinement_id: objective }];
  });
  const view = mount();
  expect(await screen.findByRole("region", { name: "Current proposal" })).toHaveTextContent("First saved proposal");
  view.unmount();
  objective = "Newest saved proposal";
  mount();
  const current = await screen.findByRole("region", { name: "Current proposal" });
  expect(within(current).getByRole("heading", { name: "Newest saved proposal" })).toBeInTheDocument();
  expect(screen.getAllByRole("heading", { name: "Newest saved proposal" })).toHaveLength(1);
  expect(screen.getByText("Refine a skill").closest("details")).not.toHaveAttribute("open");
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/decision"))).toBe(false);
});

/** Explicitly opening history refreshes a stable shared page even while its cache is fresh. */
it("refreshes the shared first page when saved history opens", async () => {
  const revision = preparedRevision({ objective: "First saved proposal", editable_paths: [], prompt_workspace: true });
  let history = [revision];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") ? [] : history);
  /** How many times the page has read the refinement list. */
  const reads = () => vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements?")).length;
  const user = userEvent.setup();
  const { client } = mount({ staleTime: 30_000, refetchOnWindowFocus: false });
  await screen.findByRole("heading", { name: revision.objective });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(reads()).toBe(1);
  history = [{ ...revision, refinement_id: "remote", objective: "Newer proposal from another tab" }, revision];
  await user.click(screen.getByText("Refine a skill"));
  await user.click(screen.getByText("Refinement history · newest first"));
  await waitFor(() => expect(reads()).toBe(2));
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: history[0].objective })).toBeInTheDocument();
  await user.click(screen.getByText("Refinement history · newest first"));
  history = [{ ...revision, refinement_id: "newest", objective: "Newest proposal after reopening history" }, ...history];
  await user.click(screen.getByText("Refinement history · newest first"));
  await waitFor(() => expect(reads()).toBe(3));
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: history[0].objective })).toBeInTheDocument();
});

/** A local proposal survives history lag, then yields to newer revisions from another tab. */
it("reconciles a prepared proposal after server history contains it", async () => {
  const local = preparedRevision({ objective: "Local proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true });
  const remote = { ...local, refinement_id: "remote", objective: "Newer proposal from another tab" };
  let history: typeof local[] = [];
  vi.mocked(qaRequest).mockImplementation(async (path, _method, body) => {
    if (path.endsWith("refinement-targets")) return [{ key: "prompts", label: "Prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], default_paths: ["review/SKILL.md"] }];
    if (path.includes("/refinements?")) return history;
    if (path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  const user = userEvent.setup();
  const { client } = mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByLabelText("review/SKILL.md");
  await user.type(screen.getByLabelText("What should improve?"), local.objective);
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  const current = await screen.findByRole("region", { name: "Current proposal" });
  await waitFor(() => expect(client.isFetching({ queryKey: ["refinements", row.session_id] })).toBe(0));
  expect(within(current).getByRole("heading", { name: local.objective })).toBeInTheDocument();

  history = [local];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinements", row.session_id] }); });
  history = [remote, local];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinements", row.session_id] }); });

  expect(within(current).getByRole("heading", { name: remote.objective })).toBeInTheDocument();
  expect(within(current).queryByRole("heading", { name: local.objective })).not.toBeInTheDocument();
  history = [remote];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinements", row.session_id] }); });
  expect(within(current).getByRole("heading", { name: remote.objective })).toBeInTheDocument();
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/decision"))).toBe(false);
});

/** Failed proposal reads stay visible outside collapsed controls and can be retried. */
it("shows and retries restored proposal failures with collapsed controls", async () => {
  const proposal = preparedRevision({ objective: "Restored proposal", editable_paths: [], prompt_workspace: true });
  let available = false;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (!available) throw new Error("Proposal service unavailable");
    return [proposal];
  });
  const user = userEvent.setup();
  mount();

  const alert = await screen.findByRole("alert");
  const controls = screen.getByText("Refine a skill").closest("details");
  expect(controls).not.toHaveAttribute("open");
  expect(controls).not.toContainElement(alert);
  expect(alert).toHaveTextContent("Proposal service unavailable");
  await user.click(screen.getByText("Refine a skill"));
  expect(vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements?"))).toHaveLength(1);
  expect(screen.getAllByRole("alert")).toHaveLength(1);

  available = true;
  await user.click(screen.getByRole("button", { name: "Retry current proposal" }));

  expect(await screen.findByRole("region", { name: "Current proposal" })).toHaveTextContent("Restored proposal");
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
});

/** Restored proposal actions load their file choices before checking eligibility. */
it("loads skills before revising a restored proposal with collapsed controls", async () => {
  const candidate = { ...preparedRevision({ objective: "Restored proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }),
    refinement_id: "candidate", status: "proposed" };
  const options = [{ key: "prompts", label: "Prompts", prompt_workspace: true, paths: ["review/SKILL.md"] }];
  let finish!: (value: typeof options) => void;
  const loading = new Promise<typeof options>((resolve) => { finish = resolve; });
  vi.mocked(qaRequest).mockImplementation(async (path, _method, body) => {
    if (path.endsWith("refinement-targets")) return loading;
    if (path.endsWith("/refinements")) return preparedRevision(body);
    return [candidate];
  });
  const user = userEvent.setup();
  mount();
  await screen.findByRole("region", { name: "Current proposal" });
  expect(screen.getByText("Refine a skill").closest("details")).not.toHaveAttribute("open");
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("refinement-targets"))).toBe(false);
  try {
    await user.click(screen.getByRole("button", { name: "Revise proposal" }));
    expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("refinement-targets"))).toBe(true);
    expect(screen.queryByText(/outside the current Prompts selection/)).not.toBeInTheDocument();
  } finally { await act(async () => { finish(options); }); }
  expect(screen.getByRole("textbox", { name: "What should improve?" })).toHaveValue("Restored proposal");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST", expect.objectContaining({
    parent_id: "candidate", editable_paths: ["review/SKILL.md"],
  })));
});

/** Revision restoration must recheck server choices even when an earlier selection remains cached. */
it.each(["disabled files", "lookup failure"])("refreshes cached skill choices before revision restoration: %s", async (change) => {
  const candidate = { ...preparedRevision({ objective: "Restored proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }),
    refinement_id: "candidate", status: "proposed" };
  let changed = false;
  let targetRequests = 0;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) {
      targetRequests += 1;
      if (changed && change === "lookup failure") throw new Error("Current skills unavailable");
      return [{ key: "prompts", label: "Prompts", prompt_workspace: true,
        paths: changed ? ["security/SKILL.md"] : ["review/SKILL.md"] }];
    }
    return [candidate];
  });
  const user = userEvent.setup();
  mount({ staleTime: 30_000, refetchOnWindowFocus: false });
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByLabelText("review/SKILL.md");
  expect(targetRequests).toBe(1);
  changed = true;

  await user.click(screen.getByRole("button", { name: "Revise proposal" }));

  expect(await within(screen.getByRole("region", { name: "Current proposal" })).findByRole("alert"))
    .toHaveTextContent(change === "lookup failure" ? "Current skills unavailable" : "files no longer enabled in Prompts");
  expect(targetRequests).toBe(2);
  expect(screen.getByLabelText("What should improve?")).toHaveValue("");
  expect(screen.queryByText(/Using feedback from revision/)).not.toBeInTheDocument();
  if (change === "disabled files") expect(screen.getByLabelText("security/SKILL.md")).toBeChecked();
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/refinements"))).toBe(false);
});

/** Skill lookup failures stay visible on the restored card that initiated the action. */
it("shows restored proposal skill-loading failures beside its revision action", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) throw new Error("Could not load the current skills");
    return [{ ...preparedRevision({ objective: "Restored proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }), status: "proposed" }];
  });
  const user = userEvent.setup();
  mount();
  const current = await screen.findByRole("region", { name: "Current proposal" });
  await user.click(screen.getByRole("button", { name: "Revise proposal" }));
  expect(await within(current).findByRole("alert")).toHaveTextContent("Could not load the current skills");
  expect(within(current).queryByText(/outside the current Prompts selection/)).not.toBeInTheDocument();
});

/** Keep a visible history card when a refresh removes the selected revision. */
it("falls back to the first revision after the selected revision is rolled back", async () => {
  let rolledBack = false;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.endsWith("/decision")) { rolledBack = true; return { saved: true }; }
    const selected = {
      refinement_id: "selected-active", objective: "Selected active revision", status: "active",
      active_refinement_id: "selected-active", candidate: {}, feedback: [], experiment: null,
      evaluation: {}, target: {},
    };
    const latest = {
      refinement_id: "latest", objective: "Latest remaining revision", status: "prepared",
      active_refinement_id: null, candidate: {}, feedback: [], experiment: null,
      evaluation: {}, target: {},
    };
    return rolledBack ? [latest] : [latest, selected];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Latest remaining revision");
  await userEvent.selectOptions(screen.getByLabelText("Saved revision"), "selected-active");
  await userEvent.type(screen.getByPlaceholderText("Explain your decision, including quality and regressions."), "Restore the default");
  await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
  await screen.findByRole("heading", { name: "Latest remaining revision" });
  expect(screen.getByLabelText("Saved revision")).toHaveValue("latest");
  expect(screen.queryByRole("heading", { name: "Selected active revision" })).not.toBeInTheDocument();
});

it("pages saved revisions and explicitly opens active history", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    const active = path.includes("active_only=true");
    const older = path.includes("offset=20");
    return Array.from({ length: active || older ? 1 : 20 }, (_, i) => ({
      refinement_id: active ? "active" : older ? "old" : `recent-${i}`,
      objective: active ? "Active historical revision" : older ? "Older revision" : `Recent ${i}`,
      status: "prepared", candidate: {}, feedback: [], experiment: null, evaluation: {}, target: {},
    }));
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Recent 0");
  await userEvent.click(screen.getByRole("button", { name: "Older revisions" }));
  await screen.findByText("Older revision");
  expect(within(screen.getByText("Refinement history · newest first").closest("details")!).queryByText("Recent 0")).not.toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: "Recent 0" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Older revisions" })).toBeDisabled();
  await userEvent.click(screen.getByLabelText("Currently active only"));
  await screen.findByText("Active historical revision");
  expect(screen.getByRole("button", { name: "Newer revisions" })).toBeDisabled();
});
