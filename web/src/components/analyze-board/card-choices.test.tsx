import { fireEvent, render, screen } from "@testing-library/react";
import { useLayoutEffect, useMemo } from "react";
import { describe, expect, it } from "vitest";
import { CardChoices, ChoiceCard, HeldChoices, taskNames, useCardChoice, useCardInput, useHeldBoard } from "./card-choices";
import { buildModel } from "./board-model";
import { ToolTable } from "./board-tables";
import type { View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

/** What one commit showed: the board and names drawn, the view, and the search. */
type Commit = [on: string, view: string, search: string];

/** A card's Table toggle, kept through `useCardChoice`, and its search over `names`, held through `useCardInput`; each commit is noted in `commits`. */
function Controls({ on, names, commits }: { on: string; names: readonly string[]; commits?: Commit[] }) {
  const [view, setView] = useCardChoice<"chart" | "table">("view", "chart");
  // A new Set each time the page draws new names, as each document gives one.
  const named = useMemo(() => new Set(names), [names]);
  const [query, setQuery] = useCardInput("", named);
  useLayoutEffect(() => { commits?.push([on, view, query]); });
  return <>
    <button type="button" aria-pressed={view === "table"} onClick={() => setView(view === "table" ? "chart" : "table")}>Table</button>
    <input aria-label="Search" value={query} onChange={(e) => setQuery(e.target.value)} />
  </>;
}

/** A board that draws its one card only while a board is named, not refused, and `drawn`. */
function Board({ board, refused, drawn, card, names, commits }: { board: string | null; refused: boolean; drawn: boolean; card: string; names: readonly string[]; commits?: Commit[] }) {
  const place = useHeldBoard(board, refused);
  return drawn && board && !refused ? <HeldChoices place={place}><ChoiceCard id={card}><Controls on={`${board} ${names.join(",")}`} names={names} commits={commits} /></ChoiceCard></HeldChoices> : null;
}

const NAMES = ["a", "b"];

/** The page: its scope, its refusal, whether its board is mounted at all, and the names the card's search can match. */
function Page({ scope = "viewer-a", refused = false, mounted = true, board = "board-1" as string | null, boardRefused = false, drawn = true, card = "by-task",
  names = NAMES as readonly string[], commits = undefined as Commit[] | undefined }) {
  return <CardChoices scope={scope} refused={refused}>{mounted ? <Board board={board} refused={boardRefused} drawn={drawn} card={card} names={names} commits={commits} /> : null}</CardChoices>;
}

/** A tool or MCP server row as the writer stores it. */
const row = (config: string, kind: "tool" | "server", name: string, per = 1) => ({ config, kind, name, calls: per * 10, trials: 5, traced: 10, per_trial: per });

/** Tools called's view of the stored fixture with the tool rows `rows` makes from its two configurations, and its first task renamed `task` when given. */
function toolsView(rows: (a: string, b: string) => ReturnType<typeof row>[], task?: string) {
  const base = stored as unknown as Board, [a, b] = buildModel(base).order;
  const tasks = task ? base.tasks.map((t, i) => (i ? t : { ...t, name: task })) : base.tasks;
  const m = buildModel({ ...base, tasks, tool_names: rows(a, b) } as Board);
  return { m, lineup: m.order, T: {} as View["T"], tau: "0.5", colorOf: () => "#3fa7d6" } as View;
}

/** The fixture's tools: two tools and one MCP server. */
const TOOLS = (a: string, b: string) => [row(a, "tool", "exec_command", 1.3), row(b, "tool", "read_file", 4), row(a, "server", "enterprise_matter", 0.3)];
/** Tools called's views by what changed in the stored rows; each is built once, as a document is. */
const TOOL_VIEWS = {
  base: toolsView(TOOLS),
  reversed: toolsView((a, b) => [...TOOLS(a, b)].reverse()),
  serverCopied: toolsView((a, b) => [...TOOLS(a, b), row(b, "server", "enterprise_matter", 2)]),
  valueOnly: toolsView((a, b) => TOOLS(a, b).map((r) => ({ ...r, calls: r.calls + 7 }))),
  taskRenamed: toolsView(TOOLS, "renamed-task977"),
  serverRenamed: toolsView((a, b) => [...TOOLS(a, b).slice(0, 2), row(a, "server", "other_matter", 0.3)]),
  toolRenamed: toolsView((a, b) => [row(a, "tool", "exec_shell", 1.3), ...TOOLS(a, b).slice(1)]),
  serverAsTool: toolsView((a, b) => [...TOOLS(a, b).slice(0, 2), row(a, "tool", "enterprise_matter", 0.3), row(b, "server", "other_matter", 0.5)]),
};

/** A page whose board draws only Tools called over the view named `view`, mounted or not. */
function ToolsPage({ scope = "viewer-a", mounted = true, view = "base" as keyof typeof TOOL_VIEWS }) {
  return <CardChoices scope={scope} refused={false}>{mounted ? <ToolsBoard view={view} /> : null}</CardChoices>;
}

/** The board around Tools called's table. */
function ToolsBoard({ view }: { view: keyof typeof TOOL_VIEWS }) {
  const place = useHeldBoard("board-1", false), v = TOOL_VIEWS[view];
  return <HeldChoices place={place}><ChoiceCard id="b-tools"><ToolTable v={v} ids={v.m.order} /></ChoiceCard></HeldChoices>;
}

/** The text box named `name` as drawn now. */
const box = (name: string) => (screen.getByRole("textbox", { name }) as HTMLInputElement).value;

/** Whether the button named `name` is pressed now. */
const pressed = (name = "Table") => screen.getByRole("button", { name }).getAttribute("aria-pressed") === "true";

/** Type `text` in the text box named `name`. */
const type = (name: string, text: string) => fireEvent.change(screen.getByRole("textbox", { name }), { target: { value: text } });

/** Mount the page noting commits in `commits`, press Table and type in the search, and return the render to step through. */
function chosen(commits?: Commit[]) {
  const view = render(<Page commits={commits} />);
  fireEvent.click(screen.getByRole("button", { name: "Table" }));
  type("Search", "af76ff");
  expect([pressed(), box("Search")]).toEqual([true, "af76ff"]);
  return view;
}

describe("card choices", () => {
  it("reopens a card's display choice, never its search, when the same board remounts under the same scope", () => {
    const { rerender } = chosen();
    rerender(<Page mounted={false} />);
    expect(screen.queryByRole("textbox")).toBeNull();
    rerender(<Page board={null} />);
    rerender(<Page />);
    expect([pressed(), box("Search")]).toEqual([true, ""]);
  });

  it("keeps nothing for a scope that changed while the board was away, even when it changes back", () => {
    const { rerender } = chosen();
    rerender(<Page mounted={false} />);
    rerender(<Page mounted={false} scope="viewer-b" />);
    rerender(<Page mounted={false} />);
    rerender(<Page />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
  });

  it("opens a mounted card on its defaults in the first commit under another scope, and keeps nothing when the scope comes back", () => {
    const commits: Commit[] = [];
    const { rerender } = chosen(commits);
    commits.length = 0;
    rerender(<Page scope="viewer-b" commits={commits} />);
    expect(commits[0]).toEqual(["board-1 a,b", "chart", ""]);
    rerender(<Page commits={commits} />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
  });

  it("keeps nothing past a page refusal, so a later answer opens on the defaults", () => {
    const { rerender } = chosen();
    rerender(<Page mounted={false} />);
    rerender(<Page mounted={false} refused />);
    rerender(<Page />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
  });

  it("opens a mounted card on its defaults in the first commit drawing another board, and keeps nothing when the first comes back", () => {
    const commits: Commit[] = [];
    const { rerender } = chosen(commits);
    commits.length = 0;
    rerender(<Page board="board-2" commits={commits} />);
    expect(commits[0]).toEqual(["board-2 a,b", "chart", ""]);
    rerender(<Page commits={commits} />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
    rerender(<Page drawn={false} />);
    rerender(<Page />);
    expect(pressed()).toBe(false);
  });

  it("keeps nothing past the board's own refusal", () => {
    const { rerender } = chosen();
    rerender(<Page boardRefused />);
    rerender(<Page />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
  });

  it("keeps the search through reordered and added names, and clears only it in the first commit where a name it could match is gone", () => {
    const commits: Commit[] = [];
    const { rerender } = chosen(commits);
    /** Draw `names` and return the first commit it made. */
    const draw = (names: string[]) => { commits.length = 0; rerender(<Page names={names} commits={commits} />); return commits[0]; };
    expect(draw(["b", "a"])).toEqual(["board-1 b,a", "table", "af76ff"]);
    expect(draw(["b", "a", "c"])).toEqual(["board-1 b,a,c", "table", "af76ff"]);
    // The name just added goes again: an addition then a removal still clears.
    expect(draw(["b", "a"])).toEqual(["board-1 b,a", "table", ""]);
    type("Search", "fresh");
    expect(draw(["a", "c"])).toEqual(["board-1 a,c", "table", ""]);
    type("Search", "fresh");
    expect(draw(["a", "c", "a"])).toEqual(["board-1 a,c,a", "table", "fresh"]);
  });

  it("names each task by its key, full and short name together, so no split of those fields reads as another task's", () => {
    const base = stored as unknown as Board, [first, ...rest] = base.tasks;
    /** The task names of the fixture with its first task keyed `task` and named `name`. */
    const names = (task: string, name: string) => taskNames(buildModel({ ...base, tasks: [{ ...first, task, name }, ...rest],
      cells: base.cells.map((c) => (c.task === first.task ? { ...c, task } : c)) } as Board));
    // Joined with newlines, both would read "k\nc\nc\nc\nc".
    expect(names("k", "c\nc")).not.toEqual(names("k\nc\nc", "c"));
    expect(names("k", "c\nc")).toEqual(names("k", "c\nc"));
  });

  it("keeps a card's display choice only for that card", () => {
    const { rerender } = chosen();
    rerender(<Page drawn={false} />);
    rerender(<Page card="by-configuration" />);
    expect(pressed()).toBe(false);
    rerender(<Page drawn={false} />);
    rerender(<Page />);
    expect(pressed()).toBe(true);
  });

  it("keeps Tools called's kind, never its searches, and clears a search only when a name of its own kind is gone", () => {
    const { rerender } = render(<ToolsPage />);
    type("Search tools", "exec");
    for (const view of ["reversed", "serverCopied", "valueOnly", "taskRenamed", "serverRenamed"] as const) {
      rerender(<ToolsPage view={view} />);
      expect([view, box("Search tools")]).toEqual([view, "exec"]);
    }
    rerender(<ToolsPage view="toolRenamed" />);
    expect(box("Search tools")).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "MCP servers" }));
    type("Search servers", "enter");
    for (const view of ["base", "reversed", "serverCopied", "taskRenamed"] as const) {
      rerender(<ToolsPage view={view} />);
      expect([view, box("Search servers")]).toEqual([view, "enter"]);
    }
    rerender(<ToolsPage view="serverAsTool" />);
    expect(box("Search servers")).toBe("");
    type("Search servers", "enter");
    rerender(<ToolsPage mounted={false} view="serverAsTool" />);
    rerender(<ToolsPage view="serverAsTool" />);
    expect([pressed("MCP servers"), box("Search servers")]).toEqual([true, ""]);
    fireEvent.click(screen.getByRole("button", { name: "Tools" }));
    expect(box("Search tools")).toBe("");
    rerender(<ToolsPage mounted={false} />);
    rerender(<ToolsPage scope="viewer-b" />);
    expect(pressed("Tools")).toBe(true);
  });

  it("acts as plain state outside a page that keeps choices", () => {
    const { unmount } = render(<Controls on="none" names={NAMES} />);
    fireEvent.click(screen.getByRole("button", { name: "Table" }));
    type("Search", "af76ff");
    expect([pressed(), box("Search")]).toEqual([true, "af76ff"]);
    unmount();
    render(<Controls on="none" names={NAMES} />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
  });
});
