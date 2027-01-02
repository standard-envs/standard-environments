import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import {
  benchmarkColumn,
  capabilityColumn,
  domainColumn,
  TaskRowActions,
  TaskSetTable,
  type TaskSetSelection,
} from "@/components/task-set-table";
import type { CorpusTask, RunReadiness } from "@/data/dataset-client";
import { PRESETS } from "@/lib/identity-store";

/** A corpus row with the readiness the case needs. */
function task(index: number, runReadiness?: RunReadiness): CorpusTask {
  return {
    id: `0000000${index}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org: "acme",
    name: `task-${index}`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: null,
    state: "accepted",
    version: 1,
    digest: `sha256:${String(index).repeat(64).slice(0, 64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "benchmark_reference",
    ...(runReadiness ? { runReadiness } : {}),
  };
}

const BLOCKED: RunReadiness = {
  runnable: false,
  admission: "needs_trust",
  reason: "Trust this version with se push --trust.",
};

/** A selection over a set of ids that records toggles and refuses at `cap`. */
function selectionOver(
  picked: Set<string>,
  cap = Infinity,
  onToggle = vi.fn(),
): TaskSetSelection {
  return {
    isSelected: (id) => picked.has(id),
    isDisabled: (id) => !picked.has(id) && picked.size >= cap,
    onToggle,
    header: { label: "Select all", checked: false, onToggle: vi.fn() },
  };
}

/** Renders the table over the tasks with optional selection and actions, returning the render result. */
function renderTable(
  tasks: readonly CorpusTask[],
  selection?: TaskSetSelection,
  extra: { canFork?: boolean; onFork?: (task: CorpusTask) => void } = {},
) {
  return render(
    <TaskSetTable
      rows={tasks.map((row) => ({ task: row }))}
      selection={selection}
      columns={[domainColumn(), capabilityColumn()]}
      actions={({ task: row }) => (
        <TaskRowActions
          task={row}
          canFork={extra.canFork ?? false}
          onFork={extra.onFork ?? vi.fn()}
        />
      )}
      expansion={({ task: row }) => (row.name === "task-1" ? <p>expanded one</p> : null)}
    />,
  );
}

describe("TaskSetTable", () => {
  it("renders the shared columns and an em dash for a missing value", () => {
    renderTable([task(1)]);
    for (const name of ["Task", "Domain", "Capability"]) {
      expect(screen.getByRole("columnheader", { name })).toBeVisible();
    }
    const cells = within(screen.getAllByRole("row")[1]).getAllByRole("cell");
    expect(cells[1]).toHaveTextContent("finance");
    expect(cells[2]).toHaveTextContent("—");
  });

  it("names a fork's benchmark without its org, shows pending ellipsis while loading, and leaves anything else with an em dash", () => {
    render(
      <TaskSetTable
        rows={[
          { task: { ...task(1), sourceBenchmark: "acme/suite" } },
          { task: { ...task(2), isFork: true, sourceBenchmark: undefined }, forkFactsPending: true },
          { task: task(3) },
        ]}
        columns={[benchmarkColumn()]}
        actions={() => null}
      />,
    );
    expect(screen.getByRole("columnheader", { name: "Benchmark" })).toBeVisible();
    const [, forkRow, pendingRow, otherRow] = screen.getAllByRole("row");
    expect(within(forkRow).getAllByRole("cell")[1]).toHaveTextContent(/^suite$/);
    expect(within(pendingRow).getAllByRole("cell")[1]).toHaveTextContent(/^…$/);
    expect(within(otherRow).getAllByRole("cell")[1]).toHaveTextContent("—");
  });

  it("says a fork is behind its origin with both versions, and nothing for a current fork or a non-fork", () => {
    render(
      <TaskSetTable
        rows={[
          { task: { ...task(1), forkOrigin: { version: 1, latestVersion: 3, canUpdate: false } } },
          { task: { ...task(2), forkOrigin: { version: 2, latestVersion: null, canUpdate: false } } },
          { task: task(3) },
        ]}
        columns={[]}
        actions={() => null}
      />,
    );
    const [, behindRow, currentRow, otherRow] = screen.getAllByRole("row");
    expect(within(behindRow).getByText("behind origin v1 → v3")).toBeVisible();
    for (const row of [currentRow, otherRow]) {
      expect(within(row).queryByText(/behind origin/)).toBeNull();
    }
    expect(screen.queryByRole("button", { name: /Update to/ })).toBeNull();
  });

  it("offers Update fork outside the row link and disables it for someone else's fork", () => {
    render(
      <TaskSetTable
        rows={[
          { task: { ...task(1), isFork: true, contributorId: PRESETS.contributor.userId, forkOrigin: null } },
          { task: { ...task(2), isFork: true, contributorId: "someone-else" } },
          { task: task(3) },
        ]}
        columns={[]}
        actions={() => null}
      />,
    );
    const [, ownRow, sharedRow, original] = screen.getAllByRole("row");
    const update = within(ownRow).getByRole("button", { name: "Update fork" });
    expect(update.closest("a")).toBeNull();
    expect(update).toBeEnabled();
    expect(within(sharedRow).getByRole("button", { name: "Update fork" })).toBeDisabled();
    expect(within(original).queryByRole("button", { name: "Update fork" })).toBeNull();
  });

  it("leaves Update to the row's menu where the page draws one, keeping the chip", () => {
    render(
      <TaskSetTable
        rows={[{ task: { ...task(1), isFork: true, forkOrigin: { version: 1, latestVersion: 3, canUpdate: true } } }]}
        columns={[]}
        actions={() => null}
        updateInRowMenu
      />,
    );
    const [, ownRow] = screen.getAllByRole("row");
    expect(within(ownRow).getByText(/behind origin/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Update fork" })).toBeNull();
  });

  it("reads a personal org as the person, keeps the raw org/name on hover, and leaves other orgs as written", () => {
    const personal = { ...task(1), org: "dev-contributor" };
    render(
      <TaskSetTable
        rows={[{ task: personal }, { task: task(2) }]}
        people={new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]])}
        columns={[]}
        actions={({ task: row }) => <TaskRowActions task={row} canFork onFork={vi.fn()} />}
      />,
    );
    const [, personalRow, otherRow] = screen.getAllByRole("row");
    expect(within(personalRow).getAllByRole("link")[0]).toHaveTextContent(/^Dev Contributor\/task-1v1/);
    expect(within(personalRow).getByTitle("dev-contributor/task-1")).toBeInTheDocument();
    expect(within(otherRow).getAllByRole("link")[0]).toHaveTextContent(/^acme\/task-2v1/);
    expect(screen.getByRole("button", { name: "Fork dev-contributor/task-1" })).toBeVisible();
  });

  it("links each task to its task page and draws the expansion under its row", () => {
    renderTable([task(1), task(2)]);
    expect(screen.getByRole("link", { name: /task-1/ })).toHaveAttribute(
      "href",
      `/tasks/${task(1).id}`,
    );
    expect(screen.getByText("expanded one").closest("td")).toHaveAttribute("colspan", "4");
  });

  it.each([false, true])("frames white rows with an opaque gray header and expansion band (scrolling %s)", (scrollContained) => {
    render(
      <TaskSetTable
        rows={[{ task: task(1) }]}
        columns={[domainColumn()]}
        actions={() => null}
        expansion={() => <p>expanded one</p>}
        scrollContained={scrollContained}
      />,
    );
    const table = screen.getByRole("table");
    expect(table).toHaveClass("bg-panel");
    expect(table.querySelector("thead")).toHaveClass("bg-elev");
    expect(table.querySelector("thead")!.classList.contains("sticky")).toBe(scrollContained);
    expect(screen.getByText("expanded one").closest("tr")).toHaveClass("bg-elev");
    expect(screen.getByRole("link", { name: /task-1/ }).closest("tr")).not.toHaveClass("bg-elev");
  });

  it("adds a page's row attributes to a row and its expansion row, keeping the row styles", () => {
    const rowProps = vi.fn((row: { task: CorpusTask }, part: "row" | "expansion", expanded: boolean) => ({
      className: "extra",
      "data-part": `${row.task.name}:${part}:${expanded}`,
    }));
    render(
      <TaskSetTable
        rows={[task(1), task(2)].map((row) => ({ task: row }))}
        columns={[domainColumn()]}
        actions={() => null}
        expansion={({ task: row }) => (row.name === "task-1" ? <p>expanded one</p> : null)}
        rowProps={rowProps}
      />,
    );
    const parts = Array.from(document.querySelectorAll("tbody tr")).map((row) => [
      row.getAttribute("data-part"),
      row.classList.contains("extra") && row.classList.contains("border-b"),
    ]);
    expect(parts).toEqual([
      ["task-1:row:true", true],
      ["task-1:expansion:true", true],
      ["task-2:row:false", true],
    ]);
  });

  it("renders no checkbox column without a selection", () => {
    renderTable([task(1)]);
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("reports toggles and disables unselected rows at the cap, never selected ones", async () => {
    const onToggle = vi.fn();
    const picked = new Set([task(1).id]);
    renderTable([task(1), task(2)], selectionOver(picked, 1, onToggle));
    const first = screen.getByRole("checkbox", { name: "Select Task 1" });
    expect(first).toBeChecked();
    expect(first).toBeEnabled();
    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeDisabled();
    await userEvent.click(first);
    expect(onToggle).toHaveBeenCalledWith(task(1).id);
  });

  it("drives the header checkbox from the page's header state", async () => {
    const onToggle = vi.fn();
    const selection = selectionOver(new Set());
    renderTable([task(1)], {
      ...selection,
      header: { label: "Select all tasks on this page", checked: false, indeterminate: true, title: "why", onToggle },
    });
    const header = screen.getByRole("checkbox", { name: "Select all tasks on this page" });
    expect((header as HTMLInputElement).indeterminate).toBe(true);
    expect(header).toHaveAttribute("title", "why");
    await userEvent.click(header);
    expect(onToggle).toHaveBeenCalledOnce();
  });

  it("shows Open to the task page always, and Fork only where the row may be forked", async () => {
    const onFork = vi.fn();
    const { unmount } = renderTable([task(1)], undefined, { canFork: false, onFork });
    const open = screen.getByRole("link", { name: "Open" });
    expect(open).toHaveAttribute("href", `/tasks/${task(1).id}`);
    expect(open).toHaveClass("bg-action-soft");
    expect(open.querySelector("button")).toBeNull();
    expect(screen.queryByRole("button", { name: "Inspect" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Fork/ })).toBeNull();
    unmount();
    renderTable([task(1)], undefined, { canFork: true, onFork });
    const fork = screen.getByRole("button", { name: "Fork acme/task-1" });
    expect(fork).toHaveClass("bg-action-soft");
    await userEvent.click(fork);
    expect(onFork).toHaveBeenCalledWith(expect.objectContaining({ id: task(1).id }));
  });

  describe("readiness", () => {
    it("adds nothing when the API reports none", () => {
      renderTable([task(1)], selectionOver(new Set()));
      expect(screen.queryByText(/not runnable/)).toBeNull();
      expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeEnabled();
    });

    it("adds nothing for a runnable task", () => {
      const ready: RunReadiness = { runnable: true, admission: "accepted", reason: null };
      renderTable([task(1, ready)], selectionOver(new Set()));
      expect(screen.queryByText(/not runnable/)).toBeNull();
      expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeEnabled();
    });

    it("shows the reason and disables the checkbox of a blocked task", () => {
      renderTable([task(1, BLOCKED), task(2)], selectionOver(new Set()));
      const blocked = screen.getByRole("checkbox", { name: "Select Task 1" });
      expect(blocked).toBeDisabled();
      expect(blocked).toHaveAttribute("title", BLOCKED.reason);
      expect(screen.getByText(`not runnable: ${BLOCKED.reason}`)).toBeVisible();
      expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeEnabled();
    });

    it("falls back to the admission name when the reason is missing", () => {
      renderTable([task(1, { ...BLOCKED, reason: null })], selectionOver(new Set()));
      expect(screen.getByText("not runnable: needs_trust")).toBeVisible();
    });

    it("lets an already selected blocked row be unticked", async () => {
      const onToggle = vi.fn();
      renderTable([task(1, BLOCKED)], selectionOver(new Set([task(1).id]), Infinity, onToggle));
      const box = screen.getByRole("checkbox", { name: "Select Task 1" });
      expect(box).toBeEnabled();
      await userEvent.click(box);
      expect(onToggle).toHaveBeenCalledWith(task(1).id);
    });
  });
});
