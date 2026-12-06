import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { ColumnPicker } from "./column-picker";

afterEach(cleanup);

const COLUMNS = [
  { id: "score", heading: "Mean score" },
  { id: "judge", heading: "Judge" },
] as const;

/** The checklist stays closed until the Columns button opens it, and ticks what is shown. */
it("opens a checklist that ticks every column not hidden", async () => {
  const user = userEvent.setup();
  render(<ColumnPicker columns={COLUMNS} hidden={["judge"]} onToggle={vi.fn()} />);
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Columns (1 hidden)" }));
  expect(screen.getByRole("checkbox", { name: "Mean score" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Judge" })).not.toBeChecked();
});

/** A stored id that no column carries any more is not counted as hidden. */
it("counts only the hidden columns that exist", () => {
  render(<ColumnPicker columns={COLUMNS} hidden={["removed-column"]} onToggle={vi.fn()} />);
  expect(screen.getByRole("button", { name: "Columns" })).toBeInTheDocument();
});

/** A tick reports the column it names, once, and nothing else changes. */
it("reports the column a viewer ticks", async () => {
  const user = userEvent.setup();
  const onToggle = vi.fn();
  render(<ColumnPicker columns={COLUMNS} hidden={[]} onToggle={onToggle} />);
  await user.click(screen.getByRole("button", { name: "Columns" }));
  await user.click(screen.getByRole("checkbox", { name: "Judge" }));
  expect(onToggle).toHaveBeenCalledExactlyOnceWith("judge");
});

/** Escape and a click outside both close the checklist. */
it("closes on Escape and on a click outside", async () => {
  const user = userEvent.setup();
  render(<><ColumnPicker columns={COLUMNS} hidden={[]} onToggle={vi.fn()} /><p>elsewhere</p></>);
  await user.click(screen.getByRole("button", { name: "Columns" }));
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Columns" }));
  await user.click(screen.getByText("elsewhere"));
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
});
