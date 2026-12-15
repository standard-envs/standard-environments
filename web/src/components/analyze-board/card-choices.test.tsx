import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CardChoices, ChoiceCard, HeldChoices, useCardChoice, useHeldBoard } from "./card-choices";
import { buildModel } from "./board-model";
import { ToolTable } from "./board-tables";
import type { View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

/** A card's search box, kept through `useCardChoice`. */
function Search() {
  const [query, setQuery] = useCardChoice("query", "");
  return <input aria-label="Search" value={query} onChange={(e) => setQuery(e.target.value)} />;
}

/** A board that draws its one card only while a board is named, not refused, and `drawn`. */
function Board({ board, refused, drawn, card }: { board: string | null; refused: boolean; drawn: boolean; card: string }) {
  const place = useHeldBoard(board, refused);
  return drawn && board && !refused ? <HeldChoices place={place}><ChoiceCard id={card}><Search /></ChoiceCard></HeldChoices> : null;
}

/** The page: its scope, its refusal, and whether its board is mounted at all. */
function Page({ scope = "viewer-a", refused = false, mounted = true, board = "board-1" as string | null, boardRefused = false, drawn = true, card = "by-task" }) {
  return <CardChoices scope={scope} refused={refused}>{mounted ? <Board board={board} refused={boardRefused} drawn={drawn} card={card} /> : null}</CardChoices>;
}

/** The stored fixture with two run groups' tool calls and one MCP server, as Tools called draws it. */
const tools = (() => {
  const m0 = buildModel(stored as unknown as Board), [a, b] = m0.order;
  const row = (config: string, kind: "tool" | "server", name: string, per: number) => ({ config, kind, name, calls: per * 10, trials: 5, traced: 10, per_trial: per });
  const m = buildModel({ ...(stored as unknown as Board), tool_names: [row(a, "tool", "exec_command", 1.3), row(b, "tool", "read_file", 4), row(a, "server", "enterprise_matter", 0.3)] } as Board);
  return { v: { m, lineup: m.order, T: {} as View["T"], tau: "0.5", colorOf: () => "#3fa7d6" } as View, ids: [a, b] };
})();

/** A page whose board draws only Tools called, mounted or not. */
function ToolsPage({ scope = "viewer-a", mounted = true }) {
  return <CardChoices scope={scope} refused={false}>{mounted ? <ToolsBoard /> : null}</CardChoices>;
}

/** The board around Tools called's table. */
function ToolsBoard() {
  const place = useHeldBoard("board-1", false);
  return <HeldChoices place={place}><ChoiceCard id="b-tools"><ToolTable v={tools.v} ids={tools.ids} /></ChoiceCard></HeldChoices>;
}

/** The text box named `name` as drawn now. */
const box = (name: string) => (screen.getByRole("textbox", { name }) as HTMLInputElement).value;

/** The search box's value as drawn now. */
const shown = () => (screen.getByRole("textbox", { name: "Search" }) as HTMLInputElement).value;

/** Mount the page, type `text` in the card's search, and return the render to step through. */
function typed(text = "af76ff") {
  const view = render(<Page />);
  fireEvent.change(screen.getByRole("textbox", { name: "Search" }), { target: { value: text } });
  expect(shown()).toBe(text);
  return view;
}

describe("card choices", () => {
  it("reopens a card's control when the same board remounts under the same scope", () => {
    const { rerender } = typed();
    rerender(<Page mounted={false} />);
    expect(screen.queryByRole("textbox")).toBeNull();
    rerender(<Page board={null} />);
    rerender(<Page />);
    expect(shown()).toBe("af76ff");
  });

  it("keeps nothing for a scope that changed while the board was away, even when it changes back", () => {
    const { rerender } = typed();
    rerender(<Page mounted={false} />);
    rerender(<Page mounted={false} scope="viewer-b" />);
    rerender(<Page mounted={false} />);
    rerender(<Page />);
    expect(shown()).toBe("");
  });

  it("keeps nothing past a page refusal, so a later answer opens on the defaults", () => {
    const { rerender } = typed();
    rerender(<Page mounted={false} />);
    rerender(<Page mounted={false} refused />);
    rerender(<Page />);
    expect(shown()).toBe("");
  });

  it("keeps nothing past another board drawn in between", () => {
    const { rerender } = typed();
    rerender(<Page board="board-2" />);
    rerender(<Page drawn={false} />);
    rerender(<Page />);
    expect(shown()).toBe("");
  });

  it("keeps nothing past the board's own refusal", () => {
    const { rerender } = typed();
    rerender(<Page boardRefused />);
    rerender(<Page />);
    expect(shown()).toBe("");
  });

  it("keeps a card's control only for that card", () => {
    const { rerender } = typed();
    rerender(<Page drawn={false} />);
    rerender(<Page card="by-configuration" />);
    expect(shown()).toBe("");
    rerender(<Page drawn={false} />);
    rerender(<Page />);
    expect(shown()).toBe("af76ff");
  });

  it("keeps Tools called's kind and each kind's own search apart, and drops them with the scope", () => {
    const { rerender } = render(<ToolsPage />);
    fireEvent.change(screen.getByRole("textbox", { name: "Search tools" }), { target: { value: "exec" } });
    fireEvent.click(screen.getByRole("button", { name: "MCP servers" }));
    expect(box("Search servers")).toBe("");
    fireEvent.change(screen.getByRole("textbox", { name: "Search servers" }), { target: { value: "enter" } });
    rerender(<ToolsPage mounted={false} />);
    rerender(<ToolsPage />);
    expect(screen.getByRole("button", { name: "MCP servers" }).getAttribute("aria-pressed")).toBe("true");
    expect(box("Search servers")).toBe("enter");
    fireEvent.click(screen.getByRole("button", { name: "Tools" }));
    expect(box("Search tools")).toBe("exec");
    rerender(<ToolsPage mounted={false} />);
    rerender(<ToolsPage scope="viewer-b" />);
    expect(screen.getByRole("button", { name: "Tools" }).getAttribute("aria-pressed")).toBe("true");
    expect(box("Search tools")).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "MCP servers" }));
    expect(box("Search servers")).toBe("");
  });

  it("acts as plain state outside a page that keeps choices", () => {
    const { unmount } = render(<Search />);
    fireEvent.change(screen.getByRole("textbox", { name: "Search" }), { target: { value: "af76ff" } });
    expect(shown()).toBe("af76ff");
    unmount();
    render(<Search />);
    expect(shown()).toBe("");
  });
});
