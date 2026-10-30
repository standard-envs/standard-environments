import { createRef } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BenchmarkDetails } from "./benchmark-details";

beforeEach(() => localStorage.clear());
afterEach(() => vi.restoreAllMocks());

it("hides details, restores them and forgets the saved height with Reset", async () => {
  const user = userEvent.setup();
  const view = render(<BenchmarkDetails storageKey="layout"><button>Import newest commit</button></BenchmarkDetails>);
  await user.click(screen.getByRole("button", { name: "Expand workspace" }));
  expect(screen.queryByRole("button", { name: "Import newest commit" })).not.toBeInTheDocument();
  expect(localStorage.getItem("layout")).toBe("0");
  view.unmount();
  render(<BenchmarkDetails storageKey="layout"><button>Import newest commit</button></BenchmarkDetails>);
  expect(screen.getByRole("separator")).toHaveAttribute("aria-valuetext", "Details hidden");
  await user.click(screen.getByRole("button", { name: "Reset layout" }));
  expect(screen.getByRole("button", { name: "Import newest commit" })).toBeInTheDocument();
  expect(localStorage.getItem("layout")).toBeNull();
});

it("opens content that needs the reader without changing the saved height", () => {
  localStorage.setItem("layout", "0");
  const view = render(<BenchmarkDetails storageKey="layout" holdOpen><button>Save</button></BenchmarkDetails>);
  expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  view.rerender(<BenchmarkDetails storageKey="layout"><button>Save</button></BenchmarkDetails>);
  expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  expect(localStorage.getItem("layout")).toBe("0");
});

it("supports bounded keyboard resizing and storage failures", () => {
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
  render(<BenchmarkDetails storageKey="layout"><p>Repository settings</p></BenchmarkDetails>);
  const separator = screen.getByRole("separator", { name: "Benchmark details height" });
  fireEvent.keyDown(separator, { key: "Home" });
  expect(screen.getByRole("button", { name: "Show details" })).toBeInTheDocument();
  fireEvent.keyDown(separator, { key: "End" });
  expect(screen.getByRole("button", { name: "Expand workspace" })).toBeInTheDocument();
  const panel = document.getElementById(separator.getAttribute("aria-controls")!);
  expect(panel).toHaveStyle({ height: `${separator.getAttribute("aria-valuemax")}px` });
});

it("drags details upward without moving unrelated scroll areas", () => {
  /** Match the pointer identity browsers attach to captured drag events. */
  class TestPointerEvent extends MouseEvent {
    pointerId: number;
    /** Retain mouse coordinates and a stable pointer ID. */
    constructor(type: string, init: PointerEventInit = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 1;
    }
  }
  vi.stubGlobal("PointerEvent", TestPointerEvent);
  render(<BenchmarkDetails storageKey="layout"><p>Repository settings</p></BenchmarkDetails>);
  const separator = screen.getByRole("separator");
  const panel = document.getElementById(separator.getAttribute("aria-controls")!)!;
  vi.spyOn(panel, "getBoundingClientRect").mockReturnValue({ height: 200 } as DOMRect);
  separator.setPointerCapture = vi.fn();
  separator.releasePointerCapture = vi.fn();
  fireEvent.pointerDown(separator, { button: 0, clientY: 300 });
  fireEvent.pointerMove(separator, { clientY: 180 });
  expect(panel).toHaveStyle({ height: "80px" });
  expect(localStorage.getItem("layout")).toBe("80");
  fireEvent.pointerUp(separator);
  fireEvent.pointerMove(separator, { clientY: 100 });
  expect(panel).toHaveStyle({ height: "80px" });
  vi.unstubAllGlobals();
});


it("reserves room for the conversation when benchmark details would fill the window", () => {
  const workspace = createRef<HTMLDivElement>();
  workspace.current = document.createElement("div");
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ height: 200 } as DOMRect);
  workspace.current.getBoundingClientRect = vi.fn(() => ({ height: 300 } as DOMRect));
  render(<BenchmarkDetails storageKey="layout" workspaceRef={workspace}><p>Repository settings</p></BenchmarkDetails>);
  const separator = screen.getByRole("separator");
  expect(separator).toHaveAttribute("aria-valuemax", "100");
  expect(document.getElementById(separator.getAttribute("aria-controls")!)).toHaveStyle({ maxHeight: "100px" });
});

it("starts a default-collapsed view collapsed, opens it to natural height and resets to collapsed", async () => {
  const user = userEvent.setup();
  render(<BenchmarkDetails storageKey="layout:qa" defaultCollapsed><button>Import newest commit</button></BenchmarkDetails>);
  expect(screen.getByRole("separator")).toHaveAttribute("aria-valuetext", "Details hidden");
  expect(screen.getByRole("button", { name: "Reset layout" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Show details" }));
  expect(screen.getByRole("button", { name: "Import newest commit" })).toBeInTheDocument();
  const panel = document.getElementById(screen.getByRole("separator").getAttribute("aria-controls")!)!;
  expect(panel.style.height).toBe("");
  expect(localStorage.getItem("layout:qa")).toBe("auto");
  await user.click(screen.getByRole("button", { name: "Reset layout" }));
  expect(screen.getByRole("separator")).toHaveAttribute("aria-valuetext", "Details hidden");
  expect(localStorage.getItem("layout:qa")).toBeNull();
});

it("keeps each view's preference when the storage key changes", () => {
  localStorage.setItem("layout", "120");
  const view = render(<BenchmarkDetails storageKey="layout"><p>Repository settings</p></BenchmarkDetails>);
  /** The band element the separator controls. */
  const panel = () => document.getElementById(screen.getByRole("separator").getAttribute("aria-controls")!)!;
  expect(panel()).toHaveStyle({ height: "120px" });
  view.rerender(<BenchmarkDetails storageKey="layout:qa" defaultCollapsed><p>Repository settings</p></BenchmarkDetails>);
  expect(screen.getByRole("separator")).toHaveAttribute("aria-valuetext", "Details hidden");
  view.rerender(<BenchmarkDetails storageKey="layout"><p>Repository settings</p></BenchmarkDetails>);
  expect(panel()).toHaveStyle({ height: "120px" });
});
