import { fireEvent, render, screen } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { describe, expect, it } from "vitest";
import { CardChoices, ChoiceCard, HeldChoices, useCardChoice, useCardInput, useHeldBoard } from "./card-choices";
import { buildModel } from "./board-model";
import { ToolTable } from "./board-tables";
import type { View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

/** What one commit showed: the board and names drawn, the view, and the search. */
type Commit = [on: string, view: string, search: string];

/** A card's Table toggle, kept through `useCardChoice`, and its search box, held through `useCardInput`; each commit is noted in `commits`. */
function Controls({ on, commits }: { on: string; commits?: Commit[] }) {
  const [view, setView] = useCardChoice<"chart" | "table">("view", "chart");
  const [query, setQuery] = useCardInput("");
  useLayoutEffect(() => { commits?.push([on, view, query]); });
  return <>
    <button type="button" aria-pressed={view === "table"} onClick={() => setView(view === "table" ? "chart" : "table")}>Table</button>
    <input aria-label="Search" value={query} onChange={(e) => setQuery(e.target.value)} />
  </>;
}

/** A board that draws its one card only while a board is named, not refused, and `drawn`. */
function Board({ board, refused, drawn, card, names, commits }: { board: string | null; refused: boolean; drawn: boolean; card: string; names: string | null; commits?: Commit[] }) {
  const place = useHeldBoard(board, refused, names);
  return drawn && board && !refused ? <HeldChoices place={place}><ChoiceCard id={card}><Controls on={`${board} ${names}`} commits={commits} /></ChoiceCard></HeldChoices> : null;
}

/** The page: its scope, its refusal, whether its board is mounted at all, and the names its document gives tasks and tools. */
function Page({ scope = "viewer-a", refused = false, mounted = true, board = "board-1" as string | null, boardRefused = false, drawn = true, card = "by-task",
  names = "names-1" as string | null, commits = undefined as Commit[] | undefined }) {
  return <CardChoices scope={scope} refused={refused}>{mounted ? <Board board={board} refused={boardRefused} drawn={drawn} card={card} names={names} commits={commits} /> : null}</CardChoices>;
}

/** The stored fixture with two run groups' tool calls and one MCP server, as Tools called draws it. */
const tools = (() => {
  const m0 = buildModel(stored as unknown as Board), [a, b] = m0.order;
  const row = (config: string, kind: "tool" | "server", name: string, per: number) => ({ config, kind, name, calls: per * 10, trials: 5, traced: 10, per_trial: per });
  const m = buildModel({ ...(stored as unknown as Board), tool_names: [row(a, "tool", "exec_command", 1.3), row(b, "tool", "read_file", 4), row(a, "server", "enterprise_matter", 0.3)] } as Board);
  return { v: { m, lineup: m.order, T: {} as View["T"], tau: "0.5", colorOf: () => "#3fa7d6" } as View, ids: [a, b] };
})();

/** A page whose board draws only Tools called, mounted or not, under the document names `names`. */
function ToolsPage({ scope = "viewer-a", mounted = true, names = "names-1" }) {
  return <CardChoices scope={scope} refused={false}>{mounted ? <ToolsBoard names={names} /> : null}</CardChoices>;
}

/** The board around Tools called's table. */
function ToolsBoard({ names }: { names: string }) {
  const place = useHeldBoard("board-1", false, names);
  return <HeldChoices place={place}><ChoiceCard id="b-tools"><ToolTable v={tools.v} ids={tools.ids} /></ChoiceCard></HeldChoices>;
}

/** The text box named `name` as drawn now. */
const box = (name: string) => (screen.getByRole("textbox", { name }) as HTMLInputElement).value;

/** Whether the button named `name` is pressed now. */
const pressed = (name = "Table") => screen.getByRole("button", { name }).getAttribute("aria-pressed") === "true";

/** Mount the page noting commits in `commits`, press Table and type in the search, and return the render to step through. */
function chosen(commits?: Commit[]) {
  const view = render(<Page commits={commits} />);
  fireEvent.click(screen.getByRole("button", { name: "Table" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Search" }), { target: { value: "af76ff" } });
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
    expect(commits[0]).toEqual(["board-1 names-1", "chart", ""]);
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
    expect(commits[0]).toEqual(["board-2 names-1", "chart", ""]);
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

  it("clears the search, not the display choice, in the first commit whose document names tasks or tools anew", () => {
    const commits: Commit[] = [];
    const { rerender } = chosen(commits);
    commits.length = 0;
    rerender(<Page names="names-2" commits={commits} />);
    expect(commits[0]).toEqual(["board-1 names-2", "table", ""]);
    fireEvent.change(screen.getByRole("textbox", { name: "Search" }), { target: { value: "fresh" } });
    // A read still pending names nothing new, and the same names drawn again change nothing.
    rerender(<Page names={null} />);
    rerender(<Page names="names-2" />);
    expect([pressed(), box("Search")]).toEqual([true, "fresh"]);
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

  it("keeps Tools called's kind, never its searches, and clears a search in place when the tool names change", () => {
    const { rerender } = render(<ToolsPage />);
    fireEvent.change(screen.getByRole("textbox", { name: "Search tools" }), { target: { value: "exec" } });
    fireEvent.click(screen.getByRole("button", { name: "MCP servers" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Search servers" }), { target: { value: "enter" } });
    rerender(<ToolsPage names="names-2" />);
    expect([pressed("MCP servers"), box("Search servers")]).toEqual([true, ""]);
    fireEvent.change(screen.getByRole("textbox", { name: "Search servers" }), { target: { value: "enter" } });
    rerender(<ToolsPage mounted={false} names="names-2" />);
    rerender(<ToolsPage names="names-2" />);
    expect([pressed("MCP servers"), box("Search servers")]).toEqual([true, ""]);
    fireEvent.click(screen.getByRole("button", { name: "Tools" }));
    expect(box("Search tools")).toBe("");
    rerender(<ToolsPage mounted={false} />);
    rerender(<ToolsPage scope="viewer-b" />);
    expect(pressed("Tools")).toBe(true);
  });

  it("acts as plain state outside a page that keeps choices", () => {
    const { unmount } = render(<Controls on="none" />);
    fireEvent.click(screen.getByRole("button", { name: "Table" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Search" }), { target: { value: "af76ff" } });
    expect([pressed(), box("Search")]).toEqual([true, "af76ff"]);
    unmount();
    render(<Controls on="none" />);
    expect([pressed(), box("Search")]).toEqual([false, ""]);
  });
});
