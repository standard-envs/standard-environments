import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { Tile, TileGrid } from "./tile-grid";

it("preserves list semantics, spacing and a capped track for a lone item", () => {
  render(
    <TileGrid as="ul" aria-label="Drafts" className="p-3">
      <Tile as="li" className="relative max-w-none">Draft</Tile>
    </TileGrid>,
  );
  expect(screen.getByRole("list", { name: "Drafts" })).toHaveClass(
    "grid", "grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))]", "p-3",
  );
  const item = screen.getByRole("listitem");
  expect(item).toHaveClass("relative", "max-w-[28rem]");
  expect(item).not.toHaveClass("max-w-none");
});

it("expands and restores a tile without losing the value typed into its editor", () => {
  /** Toggle the editor on a named article. */
  const editor = (expanded: boolean) => (
    <TileGrid>
      <Tile aria-label="Setup" expanded={expanded}><input aria-label="Name" /></Tile>
    </TileGrid>
  );
  const { rerender } = render(editor(false));
  const tile = screen.getByRole("article", { name: "Setup" });
  const input = screen.getByRole("textbox");
  input.focus();
  (input as HTMLInputElement).value = "Trial";
  rerender(editor(true));
  expect(tile).toHaveClass("col-span-full", "max-w-none");
  expect(tile).not.toHaveClass("max-w-[28rem]");
  rerender(editor(false));
  expect(tile).toHaveClass("max-w-[28rem]");
  expect(tile).not.toHaveClass("col-span-full");
  expect(screen.getByRole("textbox")).toHaveValue("Trial");
  expect(input).toHaveFocus();
});
