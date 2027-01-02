import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { FileTree } from "./file-tree";
import type { ManifestEntry } from "@/data/dataset-client";

const DIGEST = `sha256:${"c".repeat(64)}`;

const ENTRIES: readonly ManifestEntry[] = [
  {
    path: "tests/run.py",
    directory: false,
    sizeBytes: 2048,
    digest: DIGEST,
    mode: "0755",
  },
  { path: "tests", directory: true, sizeBytes: null, digest: null, mode: null },
  {
    path: "task.toml",
    directory: false,
    sizeBytes: 512,
    digest: DIGEST,
    mode: "0644",
  },
];

describe("FileTree", () => {
  it("retains the header rule and omits compact body rules", () => {
    const { rerender } = render(<FileTree entries={ENTRIES} compact />);

    const [header, ...entries] = screen.getAllByRole("row");
    expect(header).toHaveClass("border-b", "border-border-soft");
    expect(within(header).getByRole("columnheader", { name: "Size" })).toHaveClass("text-right");
    expect(within(header).getByRole("columnheader", { name: "File" })).not.toHaveClass("text-right");
    for (const entry of entries) {
      expect(entry).toHaveClass("hover:bg-elev");
      expect(entry).not.toHaveClass("border-b");
    }

    rerender(<FileTree entries={ENTRIES} />);
    for (const entry of screen.getAllByRole("row").slice(1)) {
      expect(entry).toHaveClass("border-b", "border-border-soft");
    }
  });

  it("insets root paths and adds one indentation step for nested files", () => {
    const { rerender } = render(
      <FileTree entries={ENTRIES} onSelectFile={vi.fn()} selectedPath="tests/run.py" compact revealSelected />,
    );

    expect(screen.getByTitle("task.toml")).toHaveStyle({ "padding-left": "4px" });
    expect(screen.getByTitle("tests")).toHaveStyle({ "padding-left": "4px" });
    const selected = screen.getByTitle("tests/run.py");
    expect(selected).toHaveStyle({ "padding-left": "18px" });
    expect(selected).toHaveClass("bg-accent-dim", "text-accent");

    rerender(<FileTree entries={ENTRIES} />);
    expect(screen.getByTitle("task.toml")).toHaveStyle({ "padding-left": "4px" });
    expect(screen.getByTitle("tests/run.py")).toHaveStyle({ "padding-left": "18px" });
  });

  it("starts collapsed and expands a directory on click", async () => {
    const user = userEvent.setup();
    render(<FileTree entries={ENTRIES} />);

    const collapsed = screen
      .getAllByRole("row")
      .slice(1)
      .map((row) => within(row).getAllByRole("cell")[0]?.textContent);
    // Collapsed by default: nested run.py is hidden until tests/ opens.
    expect(collapsed).toEqual(["·task.toml", "▸tests/"]);

    await user.click(screen.getByRole("button", { name: /tests\// }));
    const expanded = screen
      .getAllByRole("row")
      .slice(1)
      .map((row) => within(row).getAllByRole("cell")[0]?.textContent);
    expect(expanded).toEqual(["·task.toml", "▾tests/", "·run.py"]);
    // The full path stays reachable, so a nested basename is never ambiguous.
    expect(screen.getByTitle("tests/run.py")).toBeInTheDocument();
  });

  it("offers a directory itself only to a caller that takes one", async () => {
    const pick = vi.fn();
    const { rerender } = render(<FileTree entries={ENTRIES} />);
    expect(screen.queryByRole("button", { name: "Use folder tests" })).toBeNull();
    rerender(<FileTree entries={ENTRIES} onSelectDirectory={pick} />);
    await userEvent.setup().click(screen.getByRole("button", { name: "Use folder tests" }));
    expect(pick.mock.calls).toEqual([["tests"]]);
    expect(screen.queryByTitle("tests/run.py")).toBeNull();
  });

  it("selects a file while directories retain their expand behavior", async () => {
    const user = userEvent.setup();
    const onSelectFile = vi.fn();
    const { rerender } = render(
      <FileTree entries={ENTRIES} onSelectFile={onSelectFile} compact />,
    );

    await user.click(screen.getByRole("button", { name: /task\.toml/ }));
    expect(onSelectFile).toHaveBeenCalledWith(ENTRIES[2]);

    rerender(
      <FileTree
        entries={ENTRIES}
        onSelectFile={onSelectFile}
        selectedPath="task.toml"
        compact
      />,
    );
    expect(screen.getByRole("button", { name: /task\.toml/ })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });

  it("summarises directory-only picker entries without file count or zero bytes", () => {
    const pick = vi.fn();
    const { rerender } = render(
      <FileTree
        entries={[{ path: "plugins", directory: true, sizeBytes: null, digest: null, mode: null }]}
        onSelectDirectory={pick}
        compact
      />,
    );
    expect(screen.getByRole("columnheader", { name: "Folder" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Action" })).toHaveClass("text-right");
    expect(screen.getByText("1 directory")).toBeInTheDocument();
    expect(screen.queryByText(/0 files/)).toBeNull();
    expect(screen.queryByText(/0 B/)).toBeNull();

    rerender(
      <FileTree
        entries={[
          { path: "evals", directory: true, sizeBytes: null, digest: null, mode: null },
          { path: "plugins", directory: true, sizeBytes: null, digest: null, mode: null },
        ]}
        onSelectDirectory={pick}
        compact
      />,
    );
    expect(screen.getByText("2 directories")).toBeInTheDocument();
  });

  it("summarises the tree from the manifest alone", () => {
    render(<FileTree entries={ENTRIES} />);

    expect(
      screen.getByText("2 files · 1 directories · 2.5 KB"),
    ).toBeInTheDocument();
  });

  it("renders mode and a truncated digest, with the full digest available", async () => {
    const user = userEvent.setup();
    render(<FileTree entries={ENTRIES} />);
    await user.click(screen.getByRole("button", { name: /tests\// }));

    expect(screen.getByText("0755")).toBeInTheDocument();
    expect(screen.getAllByTitle(DIGEST)).toHaveLength(2);
    expect(screen.getAllByText("sha256:cccccc…")).toHaveLength(2);
  });

  it("draws a directory's missing size and digest as absent, never as zero", () => {
    render(
      <FileTree
        entries={[
          { path: "tests", directory: true, sizeBytes: null, digest: null, mode: null },
        ]}
      />,
    );

    const cells = within(screen.getAllByRole("row")[1]!).getAllByRole("cell");
    expect(cells.slice(1).map((cell) => cell.textContent)).toEqual(["—", "—", "—"]);
  });

  it("keeps compact rows at least 28px tall with non-wrapping tabular sizes", () => {
    const { rerender } = render(<FileTree entries={ENTRIES} onSelectFile={vi.fn()} selectedPath="task.toml" compact />);
    expect(screen.getByRole("button", { name: /task\.toml/ })).toHaveClass("min-h-7", "min-w-0");
    expect(screen.getByRole("button", { name: /tests\// })).toHaveClass("min-h-7", "min-w-0");
    const sizeCell = screen.getByText("512 B").closest("td");
    expect(sizeCell).toHaveClass("whitespace-nowrap", "tabular-nums");

    rerender(<FileTree entries={ENTRIES} compact />);
    expect(screen.getByTitle("task.toml")).toHaveClass("min-h-7", "min-w-0");
  });

  it("says so when the manifest is empty rather than rendering a bare table", () => {
    render(<FileTree entries={[]} />);

    expect(
      screen.getByText("The manifest describes no entries."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});
