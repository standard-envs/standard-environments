import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { DocsDock } from "./docs-dock";

vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search), usePathname: /** Return the mocked pathname. */ () => "/benchmarks", useRouter: /** Return the mocked router. */ () => ({ push: vi.fn() }) }));
vi.mock("next/dynamic", /** Replace the lazy reader with a test fixture. */ () => ({ default: /** Supply the mocked reader component. */ () => /** Render the reader fixture. */ function Reader() { return <p>Guide content</p>; } }));

/** Keep an uncontrolled app form mounted while manipulating its documentation. */
function Workspace() {
  const docs = useDocs();
  return <><button data-docs-trigger onClick={/** Toggle documentation visibility. */ () => docs.setOpen(!docs.open)}>Docs</button><DocsDock><label>Task filter<input defaultValue="original" /></label></DocsDock></>;
}

beforeEach(/** Reset dock fixtures before each test. */ () => { localStorage.clear(); window.history.replaceState(null, "", "/benchmarks"); });

it("keeps the app visible beside the reader through repeated open and close clicks", /** Keeps the app visible beside the reader through repeated open and close clicks. */ () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  const input = screen.getByRole("textbox", { name: "Task filter" });
  fireEvent.change(input, { target: { value: "unsaved selection" } });
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByText("Guide content")).toBeVisible();
  expect(screen.getByRole("separator", { name: "Resize documentation and app" })).toBeVisible();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("button", { name: "Expand" })).toBeNull();
  expect(input.closest("[data-docs-workspace]")).not.toHaveAttribute("inert");
  fireEvent.click(screen.getByRole("button", { name: "Close documentation" }));
  expect(screen.getByRole("textbox", { name: "Task filter" })).toBe(input);
  expect(input).toHaveValue("unsaved selection");
  expect(screen.getByText("Docs")).toHaveFocus();
  for (let click = 0; click < 8; click += 1) fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByRole("textbox", { name: "Task filter" })).toBe(input);
  expect(input).toHaveValue("unsaved selection");
});

it("traps keyboard focus and restores the trigger after Escape on narrow screens", /** Exercise the modal's keyboard dismissal and focus boundary. */ () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Provide the narrow-screen breakpoint. */ () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  render(<DocsProvider><Workspace /></DocsProvider>);
  const trigger = screen.getByText("Docs");
  fireEvent.click(trigger);
  const dialog = screen.getByRole("dialog", { name: "Documentation" });
  const close = screen.getByRole("button", { name: "Close documentation" });
  const follow = screen.getByRole("checkbox", { name: "Scroll to selection" });
  follow.focus();
  fireEvent.keyDown(follow, { key: "Tab", shiftKey: true });
  expect(close).toHaveFocus();
  fireEvent.keyDown(close, { key: "Tab" });
  expect(follow).toHaveFocus();
  fireEvent.keyDown(dialog, { key: "Escape" });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
  vi.unstubAllGlobals();
});


it("keeps pending reveal guidance visible after widening a closed dock", /** Keep the next step visible across viewport changes. */ () => {
  let narrow = true;
  const listeners = new Set<() => void>();
  vi.stubGlobal("matchMedia", vi.fn(/** Model a changing modal breakpoint. */ () => ({ get matches() { return narrow; }, addEventListener: /** Register breakpoint changes. */ (_: string, listener: () => void) => listeners.add(listener), removeEventListener: /** Remove breakpoint changes. */ (_: string, listener: () => void) => listeners.delete(listener) })));
  /** Trigger an unavailable contextual target. */
  function NoticeWorkspace() {
    const docs = useDocs();
    return <><button onClick={/** Open the reader. */ () => docs.setOpen(true)}>Open</button><button onClick={/** Reveal run setup. */ () => docs.showInApp("run-agent")}>Show setup</button><DocsDock><p>Workspace</p></DocsDock></>;
  }
  render(<DocsProvider><NoticeWorkspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Open")); fireEvent.click(screen.getByText("Show setup"));
  expect(screen.getByText(/Choose a task and open its run setup/)).toBeVisible();
  act(/** Notify subscribers that the viewport widened. */ () => { narrow = false; listeners.forEach(/** Invoke each breakpoint listener. */ (listener) => listener()); });
  expect(screen.getByText(/Choose a task and open its run setup/)).toBeVisible();
  vi.unstubAllGlobals();
});
