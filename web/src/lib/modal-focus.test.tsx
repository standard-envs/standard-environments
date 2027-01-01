import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { restoreVisibleFocus, trapTab } from "./modal-focus";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** Model a modal with a hidden final control. */
function FocusFixture() {
  const container = useRef<HTMLDivElement>(null);
  return <div ref={container} onKeyDown={/** Trap keyboard focus inside the fixture. */ (event) => trapTab(event, container.current)}>
    <button>First</button><button>Last visible</button><div hidden><button>Hidden</button></div>
  </div>;
}

it("wraps backward focus to the last visible control", /** Check hidden descendants are excluded from modal focus wrapping. */ () => {
  render(<FocusFixture />);
  screen.getByRole("button", { name: "First" }).focus();
  fireEvent.keyDown(screen.getByRole("button", { name: "First" }), { key: "Tab", shiftKey: true });
  expect(screen.getByRole("button", { name: "Last visible" })).toHaveFocus();
});

it("includes visible native disclosure summaries in focus wrapping", /** Keep diagram and heading disclosures reachable in a modal. */ () => {
  /** Model a modal whose last control is a native disclosure. */
  function DisclosureFixture() {
    const container = useRef<HTMLDivElement>(null);
    return <div ref={container} onKeyDown={/** Trap keyboard focus inside the fixture. */ (event) => trapTab(event, container.current)}><button>First</button><details><summary>Diagram source</summary><button>Hidden action</button></details></div>;
  }
  render(<DisclosureFixture />);
  screen.getByRole("button", { name: "First" }).focus();
  fireEvent.keyDown(screen.getByRole("button", { name: "First" }), { key: "Tab", shiftKey: true });
  expect(screen.getByText("Diagram source")).toHaveFocus();
});

it("falls back to a visible shell trigger when the saved opener is detached", () => {
  const { rerender } = render(
    <div>
      <button key="opener" type="button">Opener</button>
      <button key="menu" type="button" data-mobile-nav-trigger>Menu</button>
    </div>,
  );
  const opener = screen.getByRole("button", { name: "Opener" });
  rerender(
    <div>
      <button key="menu" type="button" data-mobile-nav-trigger>Menu</button>
    </div>,
  );
  expect(opener.isConnected).toBe(false);
  restoreVisibleFocus(opener);
  expect(screen.getByRole("button", { name: "Menu" })).toHaveFocus();
});

it("skips a connected opener hidden by an ancestor display:none or hidden attribute", () => {
  render(
    <div>
      <aside style={{ display: "none" }}>
        <button type="button" style={{ display: "flex" }}>Desktop trigger</button>
      </aside>
      <div hidden>
        <button type="button" data-user-menu-trigger>Hidden menu</button>
      </div>
      <button type="button" data-mobile-nav-trigger>Mobile menu</button>
    </div>,
  );
  restoreVisibleFocus(screen.getByRole("button", { name: "Desktop trigger", hidden: true }));
  expect(screen.getByRole("button", { name: "Mobile menu" })).toHaveFocus();
});

it("prefers a visible fallback with rendered client rects when the saved opener has none", () => {
  render(
    <div>
      <button type="button">Zero-rect opener</button>
      <button type="button" data-user-menu-trigger>Zero-rect user menu</button>
      <button type="button" data-mobile-nav-trigger>Rendered mobile menu</button>
    </div>,
  );
  const opener = screen.getByRole("button", { name: "Zero-rect opener" });
  const userMenu = screen.getByRole("button", { name: "Zero-rect user menu" });
  const mobileMenu = screen.getByRole("button", { name: "Rendered mobile menu" });
  vi.spyOn(opener, "getClientRects").mockReturnValue([] as unknown as DOMRectList);
  vi.spyOn(userMenu, "getClientRects").mockReturnValue([] as unknown as DOMRectList);
  vi.spyOn(mobileMenu, "getClientRects").mockReturnValue([{ width: 32, height: 32 }] as unknown as DOMRectList);
  restoreVisibleFocus(opener);
  expect(mobileMenu).toHaveFocus();
});

it("falls back to a visible enabled trigger when the saved opener becomes disabled", () => {
  render(
    <div>
      <button type="button" disabled>Disabled opener</button>
      <button type="button" data-user-menu-trigger>Enabled menu</button>
    </div>,
  );
  restoreVisibleFocus(screen.getByRole("button", { name: "Disabled opener" }));
  expect(screen.getByRole("button", { name: "Enabled menu" })).toHaveFocus();
});
