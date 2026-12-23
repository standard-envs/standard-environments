import { createEvent, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";

import { BENCHMARK_ID, member, renderDetail, rowNames, serve } from "./custom-benchmark-detail.test-support";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }), useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => window.location.pathname }));
vi.mock("../../../runs/benchmark-run-launcher", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../runs/benchmark-run-launcher")>()),
  /** The launcher, reduced to a button that reports a launch in flight. */
  BenchmarkRunLauncher: (props: { onLaunchingChange?: (launching: boolean) => void }) => (
    <button type="button" onClick={() => props.onLaunchingChange?.(true)}>
      Start mocked launch
    </button>
  ),
}));
vi.mock("../../../runs/benchmark-runs", () => ({ BenchmarkRuns: () => <p>runs</p> }));
// A test that pages lowers the default page size, so only the rows it asks about render.
const paging = vi.hoisted(() => ({ size: undefined as number | undefined }));
vi.mock("@/lib/zero-custom-members", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-custom-members")>();
  return {
    ...actual,
    /** The real default page size, unless the running test lowered it. */
    get DEFAULT_MEMBER_PAGE_SIZE() { return paging.size ?? actual.DEFAULT_MEMBER_PAGE_SIZE; },
  };
});

beforeEach(() => {
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
  paging.size = undefined;
});

/** Fires a drag event with a stand-in DataTransfer (jsdom has none); true when not cancelled. */
function drag(type: "dragStart" | "dragOver" | "drop" | "dragEnd", target: Element, clientY = 0): boolean {
  const transfer = { setData: vi.fn(), setDragImage: vi.fn(), effectAllowed: "all", dropEffect: "none", types: [] };
  const event = createEvent[type](target, { dataTransfer: transfer });
  Object.defineProperty(event, "clientY", { value: clientY });
  return fireEvent(target, event);
}

/** The table row that holds a fork's link. */
function rowOf(name: string): HTMLTableRowElement {
  const row = screen.getByRole("link", { name: new RegExp(name) }).closest("tr");
  if (!row) throw new Error(`no row for ${name}`);
  return row;
}

/** Drags over the top or bottom half of a 20px-tall row. */
function dragOverHalf(row: HTMLTableRowElement, half: "top" | "bottom"): boolean {
  vi.spyOn(row, "getBoundingClientRect").mockReturnValue({ top: 100, height: 20 } as DOMRect);
  return drag("dragOver", row, half === "top" ? 105 : 115);
}

/** The drag grip of a fork's row. */
function grip(name: string): HTMLElement {
  return screen.getByTitle(`Drag ${name} to reorder`);
}

/** Opens a member row's `⋯` menu and picks one of its actions. */
async function chooseRowAction(user: ReturnType<typeof userEvent.setup>, task: string, action: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${task}` }));
  await user.click(screen.getByRole("menuitem", { name: action }));
}

it("drags a row below another, marks where it lands, and saves the full order", async () => {
  serve([member(1), member(2), member(3), member(4)]);
  const order = vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await screen.findByTitle("Drag task-1-fork to reorder");
  expect(drag("dragStart", grip("task-1-fork"))).toBe(true);
  expect(rowOf("task-1-fork")).toHaveAttribute("data-dragging");
  expect(dragOverHalf(rowOf("task-3-fork"), "bottom")).toBe(false);
  expect(rowOf("task-3-fork")).toHaveAttribute("data-drop-edge", "after");
  drag("drop", rowOf("task-3-fork"), 115);
  drag("dragEnd", grip("task-1-fork"));

  expect(rowNames()).toEqual(["task-2-fork", "task-3-fork", "task-1-fork", "task-4-fork"]);
  expect(document.querySelector("[data-drop-edge], [data-dragging]")).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("Moved task-1-fork to position 3 of 4.");
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(order).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2), member(3), member(1), member(4)].map(({ task }) => task.id),
    [member(1), member(2), member(3), member(4)].map(({ task }) => task.id),
  );
});

it("drops above a row on its top half", async () => {
  serve([member(1), member(2), member(3)]);

  renderDetail();
  await screen.findByTitle("Drag task-3-fork to reorder");
  drag("dragStart", grip("task-3-fork"));
  dragOverHalf(rowOf("task-2-fork"), "top");
  expect(rowOf("task-2-fork")).toHaveAttribute("data-drop-edge", "before");
  drag("drop", rowOf("task-2-fork"), 105);

  expect(rowNames()).toEqual(["task-1-fork", "task-3-fork", "task-2-fork"]);
});

it("lands a drop on an expansion row after its parent", async () => {
  const first = { ...member(1), runCount: 1, gradedTrialCount: 1 };
  serve([first, member(2), member(3)]);
  vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[first.task.id, {
    items: [], configurations: [], gradeCounts: {}, scoresUpdating: false, scoresStale: false,
    hasMore: false, limit: 20, offset: 0,
  }]]));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "1 graded trial" }));
  const expansion = (await screen.findByText("No graded runs.")).closest("tr");
  if (!expansion) throw new Error("no expansion row");
  drag("dragStart", grip("task-3-fork"));
  dragOverHalf(expansion, "top");
  expect(expansion).toHaveAttribute("data-drop-edge", "after");
  expect(rowOf("task-1-fork")).not.toHaveAttribute("data-drop-edge");
  drag("drop", expansion, 105);

  expect(rowNames()).toEqual(["task-1-fork", "task-3-fork", "task-2-fork"]);
});

it("leaves no unsaved order when a drag ends without a drop", async () => {
  serve([member(1), member(2), member(3)]);

  renderDetail();
  await screen.findByTitle("Drag task-1-fork to reorder");
  drag("dragStart", grip("task-1-fork"));
  dragOverHalf(rowOf("task-3-fork"), "bottom");
  drag("dragEnd", grip("task-1-fork"));

  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork", "task-3-fork"]);
  expect(document.querySelector("[data-drop-edge], [data-dragging]")).toBeNull();
  expect(screen.queryByRole("button", { name: "Save order" })).toBeNull();
});

it("ignores a drag that did not start in the list, such as a file from the desktop", async () => {
  serve([member(1), member(2), member(3)]);

  renderDetail();
  await screen.findByTitle("Drag task-1-fork to reorder");
  expect(dragOverHalf(rowOf("task-2-fork"), "bottom")).toBe(true);
  expect(rowOf("task-2-fork")).not.toHaveAttribute("data-drop-edge");
  drag("drop", rowOf("task-2-fork"), 115);

  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork", "task-3-fork"]);
  expect(screen.queryByRole("button", { name: "Save order" })).toBeNull();
});

it("moves a row from page 2 to the top and back to the bottom, following it across pages", async () => {
  paging.size = 2;
  serve(Array.from({ length: 5 }, (_, index) => member(index + 1)));
  const order = vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  const pageSize = await screen.findByLabelText("per page");
  const pagination = screen.getByRole("navigation", { name: "Benchmark task pages" });
  const table = screen.getByRole("table");
  expect(pagination.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(Array.from((pageSize as HTMLSelectElement).options).map((option) => option.value)).toEqual([
    "50",
    "100",
    "200",
    "500",
  ]);
  await user.click(await screen.findByRole("button", { name: "Actions for task-1-fork" }));
  expect(screen.getByRole("menuitem", { name: "Move to top" })).toBeDisabled();
  expect(screen.getByRole("menuitem", { name: "Move to bottom" })).toBeEnabled();
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "Next page" }));
  await user.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("5–5 of 5")).toBeInTheDocument();
  await chooseRowAction(user, "task-5-fork", "Move to top");

  expect(screen.getByText("1–2 of 5")).toBeInTheDocument();
  expect(rowNames()[0]).toBe("task-5-fork");
  expect(screen.getByRole("status")).toHaveTextContent("Moved task-5-fork to position 1 of 5.");
  expect(screen.getByRole("button", { name: "Actions for task-5-fork" })).toHaveFocus();

  await chooseRowAction(user, "task-5-fork", "Move to bottom");
  expect(screen.getByText("5–5 of 5")).toBeInTheDocument();
  expect(rowNames().at(-1)).toBe("task-5-fork");
  expect(screen.getByRole("status")).toHaveTextContent("Moved task-5-fork to position 5 of 5.");

  await chooseRowAction(user, "task-5-fork", "Move to top");
  await user.click(screen.getByRole("button", { name: "Save order" }));
  const ids = Array.from({ length: 5 }, (_, index) => member(index + 1).task.id);
  expect(order).toHaveBeenCalledWith(BENCHMARK_ID, [ids[4], ...ids.slice(0, 4)], ids);
});

it("keeps selection and unsaved order when the page size changes", async () => {
  paging.size = 2;
  // 51 rows: the fewest where a missing return to page 1 shows, as 50 or fewer land there anyway.
  serve(Array.from({ length: 51 }, (_, index) => member(index + 1)));
  const order = vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  expect(screen.getByRole("button", { name: "Save order" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Next page" }));
  await user.selectOptions(await screen.findByLabelText("per page"), "50");

  expect(screen.getByText("1–50 of 51")).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
  expect(screen.getByRole("button", { name: "Save order" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Next page" }));
  await user.click(screen.getByRole("button", { name: "Previous page" }));
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
  expect(rowNames().slice(0, 2)).toEqual(["task-2-fork", "task-1-fork"]);

  await user.click(screen.getByRole("button", { name: "Save order" }));
  const ids = Array.from({ length: 51 }, (_, index) => member(index + 1).task.id);
  expect(order).toHaveBeenCalledWith(BENCHMARK_ID, [ids[1], ids[0], ...ids.slice(2)], ids);
});

it("keeps the page-size control available to a read-only viewer on a short list", async () => {
  serve(Array.from({ length: 80 }, (_, index) => member(index + 1)), true);
  const user = userEvent.setup();

  renderDetail();
  const pageSize = await screen.findByLabelText("per page");
  expect(pageSize).toBeEnabled();
  expect(pageSize).toHaveValue("100");
  expect(screen.getByText("1–80 of 80")).toBeInTheDocument();
  await user.selectOptions(pageSize, "50");

  expect(screen.getByText("1–50 of 80")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Next page" })).toBeEnabled();
  expect(screen.queryByTitle(/^Drag task-\d+-fork to reorder$/)).toBeNull();
});

it("announces an arrow move and keeps focus on the arrow", async () => {
  serve([member(1), member(2), member(3)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));

  expect(screen.getByRole("status")).toHaveTextContent("Moved task-1-fork to position 2 of 3.");
  expect(screen.getByRole("button", { name: "Move task-1-fork down" })).toHaveFocus();
});

it("takes no drag while the order saves", async () => {
  serve([member(1), member(2), member(3)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(screen.getByLabelText("per page")).toBeDisabled();
  expect(grip("task-3-fork")).toHaveAttribute("draggable", "false");
  expect(drag("dragStart", grip("task-3-fork"))).toBe(false);
  dragOverHalf(rowOf("task-2-fork"), "top");
  drag("drop", rowOf("task-2-fork"), 105);
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork", "task-3-fork"]);
});

it("takes no drag while a launch is in flight", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

  expect(screen.getByLabelText("per page")).toBeDisabled();
  expect(grip("task-2-fork")).toHaveAttribute("draggable", "false");
  expect(drag("dragStart", grip("task-2-fork"))).toBe(false);
});

it("takes no drag while an archive is in flight", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await screen.findByTitle("Drag task-2-fork to reorder");
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(drag("dragStart", grip("task-2-fork"))).toBe(false);
});

it("shows no grip and no move announcer to a reader who cannot edit", async () => {
  serve([member(1), member(2)], true);

  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  await waitFor(() => expect(rowNames()).toHaveLength(2));

  expect(screen.queryByTitle(/^Drag task-\d+-fork to reorder$/)).toBeNull();
  expect(screen.getAllByRole("status").map((status) => status.textContent)).toEqual([
    expect.stringContaining("Archived."),
  ]);
});
