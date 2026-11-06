import { fireEvent, render, screen } from "@testing-library/react";
import { useRef } from "react";
import { expect, it } from "vitest";
import { trapTab } from "./modal-focus";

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
