import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FourRowScroll, heightWithDetailRows } from "./four-row-scroll";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

/** A row counts every row after it up to the next leader, and no row of the next group. */
it("adds the detail rows under a leader row up to the next leader", () => {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: Number(this.dataset.height) } as DOMRect;
  });
  render(<table><tbody>
    <tr data-lead data-height="10" /><tr data-height="20" /><tr data-height="30" /><tr data-lead data-height="40" />
  </tbody></table>);
  const [first, second] = Array.from(document.querySelectorAll<HTMLElement>("tr[data-lead]"));
  expect(heightWithDetailRows(first, "data-lead")).toBe(60);
  expect(heightWithDetailRows(second, "data-lead")).toBe(40);
});

/** The viewport follows measured rows rather than a screen-height approximation. */
it("fits the header and four rows while retaining later rows for scrolling", () => {
  const observe = vi.fn();
  const disconnect = vi.fn();
  let remeasure: ResizeObserverCallback;
  let rowHeight = 60;
  vi.stubGlobal("ResizeObserver", class {
    /** Retain the observer callback so the test can simulate a layout change. */
    constructor(callback: ResizeObserverCallback) { remeasure = callback; }
    observe = observe;
    disconnect = disconnect;
  });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: this.tagName === "THEAD" ? 30 : rowHeight } as DOMRect;
  });
  const { unmount } = render(<FourRowScroll label="History"><table><thead><tr><th>Round</th></tr></thead>
    <tbody>{Array.from({ length: 8 }, (_, index) => <tr key={index}><td>{index + 1}</td></tr>)}</tbody>
  </table></FourRowScroll>);
  expect(screen.getByRole("region", { name: "History" })).toHaveStyle({ maxHeight: "270px" });
  expect(screen.getAllByRole("row")).toHaveLength(9);
  expect(observe).toHaveBeenCalledWith(screen.getByRole("region", { name: "History" }));
  rowHeight = 80;
  act(() => remeasure([], {} as ResizeObserver));
  expect(screen.getByRole("region", { name: "History" })).toHaveStyle({ maxHeight: "350px" });
  unmount();
  expect(disconnect).toHaveBeenCalledOnce();
});

/** Wrapped summaries resize the viewport while their expanded details stay below the cap. */
it("measures selected summaries when list rows include expandable details", () => {
  const observe = vi.fn();
  let remeasure: ResizeObserverCallback;
  let summaryHeights = [30, 40, 50, 60, 70];
  vi.stubGlobal("ResizeObserver", class {
    /** Retain the observer callback so the test can simulate responsive wrapping. */
    constructor(callback: ResizeObserverCallback) { remeasure = callback; }
    observe = observe;
    disconnect = vi.fn();
  });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const index = Number(this.getAttribute("data-summary"));
    return { height: Number.isNaN(index) ? 0 : summaryHeights[index] } as DOMRect;
  });
  /** Include each wrapped summary and the list's one-unit gap in the viewport height. */
  const rowHeight = (row: HTMLElement, index: number) => {
    const gap = index > 0 ? Number.parseFloat(getComputedStyle(row.parentElement!).rowGap) || 0 : 0;
    return row.querySelector<HTMLElement>("[data-summary]")!.getBoundingClientRect().height + gap;
  };
  /** Keep a detail block in the first row to ensure it is excluded from measurement. */
  const rows = () => <ul style={{ rowGap: "4px" }}>{summaryHeights.map((_, index) => (
    <li data-run-row key={index}>
      <button data-summary={index}>Run {index + 1}</button>
      {index === 0 ? <div>Expanded files with a long trace path</div> : null}
    </li>
  ))}</ul>;
  const { rerender } = render(
    <FourRowScroll label="Recent runs" rowSelector="li[data-run-row]" rowHeight={rowHeight}>{rows()}</FourRowScroll>,
  );
  const viewport = screen.getByRole("region", { name: "Recent runs" });
  expect(viewport).toHaveStyle({ maxHeight: "192px" });
  expect(observe).toHaveBeenCalledWith(viewport.querySelector("ul"));

  summaryHeights = [30, 80, 50, 60, 70];
  act(() => remeasure([], {} as ResizeObserver));
  expect(viewport).toHaveStyle({ maxHeight: "232px" });

  rerender(<FourRowScroll label="Recent runs" rowSelector="li[data-run-row]" rowHeight={rowHeight}>{rows()}</FourRowScroll>);
  expect(viewport).toHaveStyle({ maxHeight: "232px" });
});

/** A selected list's own row gap counts between rows, so the fourth row is never clipped. */
it("adds the list's row gap between selected rows by default", () => {
  vi.stubGlobal("ResizeObserver", class {
    /** Layout never changes in this test. */
    observe = vi.fn();
    disconnect = vi.fn();
  });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: this.tagName === "LI" ? 40 : 0 } as DOMRect;
  });
  render(<FourRowScroll label="Jobs" rowSelector="li[data-row]"><ul style={{ rowGap: "6px" }}>
    {Array.from({ length: 6 }, (_, index) => <li data-row key={index}>job {index + 1}</li>)}
  </ul></FourRowScroll>);
  expect(screen.getByRole("region", { name: "Jobs" })).toHaveStyle({ maxHeight: "178px" });
});

/** A visible caption scrolls inside the viewport too, so it counts above the header. */
it("counts a table's caption with its header so the fourth row is not clipped", () => {
  vi.stubGlobal("ResizeObserver", class {
    /** Layout never changes in this test. */
    observe = vi.fn();
    disconnect = vi.fn();
  });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: { CAPTION: 20, THEAD: 30 }[this.tagName] ?? 60 } as DOMRect;
  });
  render(<FourRowScroll label="Grades"><table><caption>Task grades by round</caption>
    <thead><tr><th>Task</th></tr></thead>
    <tbody>{Array.from({ length: 6 }, (_, index) => <tr key={index}><td>{index + 1}</td></tr>)}</tbody>
  </table></FourRowScroll>);
  expect(screen.getByRole("region", { name: "Grades" })).toHaveStyle({ maxHeight: "290px" });
});

/** A list that wants more context than four rows names its own row count. */
it("fits the header and the given number of rows", () => {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: this.tagName === "THEAD" ? 30 : 60 } as DOMRect;
  });
  render(<FourRowScroll label="Files" rows={6}><table><thead><tr><th>Path</th></tr></thead>
    <tbody>{Array.from({ length: 8 }, (_, index) => <tr key={index}><td>{index + 1}</td></tr>)}</tbody>
  </table></FourRowScroll>);
  expect(screen.getByRole("region", { name: "Files" })).toHaveStyle({ maxHeight: "390px" });
});

/** A multi-column card grid groups cards sharing a visual row by coordinates and keeps its padding. */
it("measures four visual rows in a multi-column grid with container padding", () => {
  vi.stubGlobal("ResizeObserver", class {
    /** Layout never changes in this test. */
    observe = vi.fn();
    disconnect = vi.fn();
  });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const raw = this.getAttribute("data-card-index");
    if (raw === null) return { height: 0, top: 0, left: 0 } as DOMRect;
    const index = Number(raw);
    const row = Math.floor(index / 3);
    const col = index % 3;
    return { height: 44, top: 12 + row * 52, left: 12 + col * 200 } as DOMRect;
  });
  const { rerender } = render(
    <FourRowScroll label="Draft cards" rowSelector="li[data-card-index]" grid>
      <ul style={{ rowGap: "8px", paddingTop: "12px", paddingBottom: "12px" }}>
        {Array.from({ length: 16 }, (_, index) => (
          <li data-card-index={index} key={index}>draft {index + 1}</li>
        ))}
      </ul>
    </FourRowScroll>,
  );
  // 12 paddingTop + 4 * 44 rows + 3 * 8 gaps = 212 (omits paddingBottom while overflowing so row 5 does not peek).
  expect(screen.getByRole("region", { name: "Draft cards" })).toHaveStyle({ maxHeight: "212px" });

  rerender(
    <FourRowScroll label="Draft cards" rowSelector="li[data-card-index]" grid>
      <ul style={{ rowGap: "8px", paddingTop: "12px", paddingBottom: "12px" }}>
        {Array.from({ length: 6 }, (_, index) => (
          <li data-card-index={index} key={index}>draft {index + 1}</li>
        ))}
      </ul>
    </FourRowScroll>,
  );
  // 2 visual rows <= 4 keeps paddingBottom too: 12 + 2 * 44 + 8 + 12 = 120.
  expect(screen.getByRole("region", { name: "Draft cards" })).toHaveStyle({ maxHeight: "120px" });
});
