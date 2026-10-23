import { fireEvent, render, screen } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { PaneResizer, usePaneShare } from "./pane-resizer";

const KEY = "ge.test-pane";

/** Two panes in a 1000px-wide row starting at x=100, split by the resizer. */
function Row() {
  const row = useRef<HTMLDivElement>(null);
  const { share, setShare, style } = usePaneShare(KEY);
  return (
    <div ref={row} data-testid="row" style={style}>
      <div>left</div>
      <PaneResizer rowRef={row} share={share} onShare={setShare} label="Resize panes" />
      <div>right</div>
    </div>
  );
}

/** Gives every element the same 1000px-wide box at x=100, left pane 450px. */
function stubBoxes() {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const width = this.textContent === "left" ? 450 : 1000;
    return { left: 100, width, top: 0, height: 600, right: 100 + width, bottom: 600, x: 100, y: 0, toJSON: () => ({}) } as DOMRect;
  });
  HTMLElement.prototype.setPointerCapture = vi.fn();
  HTMLElement.prototype.releasePointerCapture = vi.fn();
  HTMLElement.prototype.hasPointerCapture = vi.fn(() => true);
}

beforeEach(() => {
  localStorage.clear();
  stubBoxes();
});

afterEach(() => {
  vi.restoreAllMocks();
});

it("drags the split to where the pointer is and saves it", () => {
  render(<Row />);
  const separator = screen.getByRole("separator", { name: "Resize panes" });

  fireEvent.pointerDown(separator, { button: 0, pointerId: 1, clientX: 550 });
  fireEvent.pointerMove(separator, { pointerId: 1, clientX: 700 });
  fireEvent.pointerUp(separator, { pointerId: 1, clientX: 700 });

  expect(screen.getByTestId("row").style.getPropertyValue("--pane-left")).toBe("min(60%, calc(100% - 401px))");
  expect(localStorage.getItem(KEY)).toBe("60");
  expect(separator).toHaveAttribute("aria-valuenow", "60");
});

it("keeps each pane at or above its column floor", () => {
  render(<Row />);
  const separator = screen.getByRole("separator", { name: "Resize panes" });

  fireEvent.pointerDown(separator, { button: 0, pointerId: 1 });
  fireEvent.pointerMove(separator, { pointerId: 1, clientX: 1090 });
  expect(localStorage.getItem(KEY)).toBe("60");
  fireEvent.pointerMove(separator, { pointerId: 1, clientX: 120 });
  expect(localStorage.getItem(KEY)).toBe("36");
});

it("moves by arrow keys from the laid-out split, and resets on Enter and double-click", () => {
  render(<Row />);
  const separator = screen.getByRole("separator", { name: "Resize panes" });

  fireEvent.keyDown(separator, { key: "ArrowRight" });
  expect(localStorage.getItem(KEY)).toBe("47");
  fireEvent.keyDown(separator, { key: "Enter" });
  expect(localStorage.getItem(KEY)).toBeNull();
  expect(screen.getByTestId("row").style.getPropertyValue("--pane-left")).toBe("");

  fireEvent.keyDown(separator, { key: "ArrowLeft" });
  expect(localStorage.getItem(KEY)).toBe("43");
  fireEvent.doubleClick(separator);
  expect(localStorage.getItem(KEY)).toBeNull();
});

it("opens at the saved split", () => {
  localStorage.setItem(KEY, "55");
  render(<Row />);
  expect(screen.getByTestId("row").style.getPropertyValue("--pane-left")).toBe("min(55%, calc(100% - 401px))");
});

it("caps a saved share so the right pane keeps its floor however narrow the row gets", () => {
  localStorage.setItem(KEY, "65");
  render(<Row />);

  // 65% of an 800px row would leave the right pane under its 400px floor; the cap holds it at the floor.
  expect(screen.getByTestId("row").style.getPropertyValue("--pane-left")).toBe("min(65%, calc(100% - 401px))");
});

it("publishes the column floors for the grid to read, saved share or not", () => {
  render(<Row />);

  const row = screen.getByTestId("row");
  expect(row.style.getPropertyValue("--pane-floor-left")).toBe("360px");
  expect(row.style.getPropertyValue("--pane-floor-right")).toBe("400px");
});

it("tells assistive technology the split is the default before any is saved", () => {
  render(<Row />);

  expect(screen.getByRole("separator", { name: "Resize panes" })).toHaveAttribute("aria-valuetext", "default split");
});

it("announces the range the pane floors allow, not 0 to 100", () => {
  render(<Row />);

  const separator = screen.getByRole("separator", { name: "Resize panes" });
  expect(separator).toHaveAttribute("aria-valuemin", "36");
  expect(separator).toHaveAttribute("aria-valuemax", "60");
});
