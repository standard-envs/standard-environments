import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import { useRestoreFocus } from "@/lib/modal-focus";

import { RowMenu } from "./row-menu";

// jsdom lays nothing out, so the viewport is as wide as the window unless a test says not.
beforeEach(() => {
  vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(window.innerWidth);
});

/** A menu with one plain and one danger action, then a control after it, as a row has. */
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
      <button type="button">Next row</button>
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

it("closes when focus leaves it", async () => {
  // Review (row menu): a keyboard user who Tabbed out left it open and Escape-less.
  renderMenu();
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "Actions for ge-d02" }));
  // Review (PR 850): one Tab leaves a menu; its items are reached by the arrows only.
  await user.tab();

  expect(screen.getByRole("button", { name: "Next row" })).toHaveFocus();
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
});

it("closes when it becomes disabled, so a lock reaches an open menu", async () => {
  // Review (row menu): a menu opened before a save kept Delete reachable while saving.
  const items = [{ label: "Delete task…", onSelect: vi.fn(), tone: "danger" as const }];
  const { rerender } = render(<RowMenu label="Actions for ge-d02" items={items} />);
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "Actions for ge-d02" }));
  rerender(<RowMenu label="Actions for ge-d02" items={items} disabled />);

  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
});

it("leaves the arrow keys alone while the menu is closed", async () => {
  // Review (row menu): arrows on the closed trigger were swallowed, so the page never scrolled.
  renderMenu();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });
  trigger.focus();

  const event = new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true, cancelable: true });
  trigger.dispatchEvent(event);

  expect(event.defaultPrevented).toBe(false);
});

it("closes when Shift+Tab takes focus back to its button", async () => {
  // Review (PR 850): focus on the trigger counted as inside, so the menu stayed open.
  renderMenu();
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });

  await user.click(trigger);
  await user.tab({ shift: true });

  expect(trigger).toHaveFocus();
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
});

it("closes on a second press of its button", async () => {
  renderMenu();
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });

  await user.click(trigger);
  await user.click(trigger);

  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  // Review (PR 850): the focused item went with the menu, leaving focus on the page.
  expect(trigger).toHaveFocus();
});

it("opens outside any container that clips its overflow", async () => {
  // Browser check, delete menus: a header, card or table with overflow hidden cut it off.
  render(
    <div style={{ overflow: "hidden" }} data-testid="clip">
      <RowMenu label="Actions for ge-d02" items={[{ label: "Delete…", onSelect: vi.fn() }]} />
    </div>,
  );
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "Actions for ge-d02" }));

  const menu = screen.getByRole("menu");
  expect(screen.getByTestId("clip")).not.toContainElement(menu);
  expect(menu.parentElement).toBe(document.body);
});

it("stays open and follows its button through a scroll or resize", async () => {
  // Browser check, delete menus: a viewport resize closed a menu the reader had just opened.
  renderMenu();
  const user = userEvent.setup();

  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });
  /** Places the button on screen with its bottom and right edges at these offsets. */
  const at = (bottom: number, right: number) =>
    vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue({ bottom, right } as DOMRect);
  at(100, window.innerWidth - 20);
  await user.click(trigger);
  expect(screen.getByRole("menu")).toHaveStyle({ top: "104px", right: "20px" });

  // Review (PR 890): the menu is measured again, so it moves with its button.
  at(300, window.innerWidth - 50);
  fireEvent.scroll(window);
  expect(screen.getByRole("menu")).toHaveStyle({ top: "304px", right: "50px" });
  at(40, window.innerWidth - 10);
  fireEvent(window, new Event("resize"));
  expect(screen.getByRole("menu")).toHaveStyle({ top: "44px", right: "10px" });
});

it("shows no button when the row has no action", () => {
  // Review (PR 890): an archived public benchmark left a non-admin an empty menu.
  render(<RowMenu label="Actions for ge-d02" items={[]} />);

  expect(screen.queryByRole("button", { name: "Actions for ge-d02" })).toBeNull();
});

it("lets Tab leave a menu that is the last control on the page", async () => {
  // Review (PR 890): with nothing after the button, Tab kept landing on the button.
  render(<RowMenu label="Actions for ge-d02" items={[{ label: "Delete…", onSelect: vi.fn() }]} />);
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });

  await user.click(trigger);
  // Unprevented, so the browser moves focus on; jsdom has nowhere else to put it.
  const browserMoves = fireEvent.keyDown(screen.getByRole("menuitem"), { key: "Tab" });

  expect(browserMoves).toBe(true);
  expect(screen.queryByRole("menu")).toBeNull();
});

it("opens above its button when the space below is too short", async () => {
  // Review (PR 890): the last visible row's menu fell off the bottom of the screen.
  render(<RowMenu label="Actions for ge-d02" items={[{ label: "Delete…", onSelect: vi.fn() }]} />);
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });
  vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue({
    top: window.innerHeight - 30,
    bottom: window.innerHeight - 6,
    right: window.innerWidth - 20,
  } as DOMRect);

  await user.click(trigger);

  // One item assumed at 28px plus 8px of padding: 36px tall, 4px above the button.
  expect(screen.getByRole("menu")).toHaveStyle({ top: `${window.innerHeight - 30 - 4 - 36}px` });
});

it("lines up with its button beside a classic scrollbar", async () => {
  // Review (Graphite, PR 890): innerWidth counts a 15px scrollbar that a fixed `right` does not.
  vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(window.innerWidth - 15);
  render(<RowMenu label="Actions for ge-d02" items={[{ label: "Delete…", onSelect: vi.fn() }]} />);
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });
  vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue({
    bottom: 100,
    right: window.innerWidth - 15 - 20,
  } as DOMRect);

  await user.click(trigger);

  expect(screen.getByRole("menu")).toHaveStyle({ right: "20px" });
});

/** A dialog that, like the app's modals, returns focus to its opener when it closes. */
function Dialog({ onClose }: { onClose: () => void }) {
  useRestoreFocus();
  return <button type="button" onClick={onClose}>Close dialog</button>;
}

/** A row menu whose action opens that dialog. */
function MenuOpeningDialog() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <RowMenu label="Actions for ge-d02" items={[{ label: "Share…", onSelect: () => setOpen(true) }]} />
      {open ? <Dialog onClose={() => setOpen(false)} /> : null}
    </>
  );
}

it("returns focus to its button when a dialog an item opened closes", async () => {
  render(<MenuOpeningDialog />);
  const user = userEvent.setup();
  const trigger = screen.getByRole("button", { name: "Actions for ge-d02" });

  trigger.focus();
  await user.keyboard("{Enter}");
  await user.keyboard("{Enter}");
  await user.click(screen.getByRole("button", { name: "Close dialog" }));

  expect(trigger).toHaveFocus();
});
