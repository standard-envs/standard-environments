import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FourRowScroll } from "./four-row-scroll";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

/** The viewport follows measured rows rather than a screen-height approximation. */
it("fits the header and four rows while retaining later rows for scrolling", () => {
  const observe = vi.fn();
  vi.stubGlobal("ResizeObserver", class { observe = observe; disconnect = vi.fn(); });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: this.tagName === "THEAD" ? 30 : 60 } as DOMRect;
  });
  render(<FourRowScroll label="History"><table><thead><tr><th>Round</th></tr></thead>
    <tbody>{Array.from({ length: 8 }, (_, index) => <tr key={index}><td>{index + 1}</td></tr>)}</tbody>
  </table></FourRowScroll>);
  expect(screen.getByRole("region", { name: "History" })).toHaveStyle({ maxHeight: "270px" });
  expect(screen.getAllByRole("row")).toHaveLength(9);
  expect(observe).toHaveBeenCalledWith(screen.getByRole("region", { name: "History" }));
});
