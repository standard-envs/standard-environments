import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import type { CorpusTask, CorpusTaskPage } from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";

import { mockPageDefaults, mockTaskLists, ownTask, renderPage } from "./page.test-support";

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

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

beforeEach(mockPageDefaults);

afterEach(() => {
  launcherCap.max = 500;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("TasksPage selection runs", () => {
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
