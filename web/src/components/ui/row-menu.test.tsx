import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import { RowMenu } from "./row-menu";

/** A menu with one plain action and one disabled danger action. */
function renderMenu() {
  const archive = vi.fn();
  const remove = vi.fn();
  render(
    <>
      <RowMenu
        label="Actions for ge-d02"
        items={[
          { label: "Archive", onSelect: archive },
          { label: "Delete task…", onSelect: remove, tone: "danger" },
        ]}
      />
      <p>Elsewhere</p>
    </>,
  );
  return { archive, remove };
}

it("opens on the button, runs the chosen action and closes", async () => {
  const { remove } = renderMenu();
  const user = userEvent.setup();

  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Actions for ge-d02" }));
  expect(screen.getByRole("button", { name: "Actions for ge-d02" })).toHaveAttribute(
    "aria-expanded",
    "true",
  );
  await user.click(screen.getByRole("menuitem", { name: "Delete task…" }));

  expect(remove).toHaveBeenCalledOnce();
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
});

it("moves focus with the arrows and closes on Escape, back on the button", async () => {
  renderMenu();
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });

  await user.click(trigger);
  expect(screen.getByRole("menuitem", { name: "Archive" })).toHaveFocus();
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("menuitem", { name: "Delete task…" })).toHaveFocus();
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("menuitem", { name: "Archive" })).toHaveFocus();
  await user.keyboard("{Escape}");

  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
});

it("closes on a press outside it without running anything", async () => {
  const { archive, remove } = renderMenu();
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "Actions for ge-d02" }));
  await user.click(screen.getByText("Elsewhere"));

  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  expect(archive).not.toHaveBeenCalled();
  expect(remove).not.toHaveBeenCalled();
});
