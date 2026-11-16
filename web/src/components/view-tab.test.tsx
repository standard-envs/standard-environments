import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ViewTab } from "./view-tab";

vi.mock("next/navigation", () => ({
  usePathname: () => window.location.pathname,
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

afterEach(() => { cleanup(); window.history.replaceState(null, "", "/"); });

/** The Runs tab of a private benchmark open on Tasks with the docs dock open. */
function renderRuns(onSelect = vi.fn()) {
  window.history.replaceState(null, "", "/benchmarks/custom/b1?docs=benchmarks&docsBlock=");
  render(<ViewTab view="runs" selected={false} onSelect={onSelect} docsFollowTarget="runs">Runs</ViewTab>);
  return { tab: screen.getByRole("tab", { name: "Runs" }), onSelect };
}

it("is a link to its view, so the browser can open it in a new tab", () => {
  const { tab } = renderRuns();
  expect(tab.tagName).toBe("A");
  expect(tab).toHaveAttribute("href", "/benchmarks/custom/b1?docs=benchmarks&docsBlock=&view=runs");
  expect(tab).toHaveAttribute("aria-selected", "false");
  expect(tab).toHaveAttribute("data-docs-follow-target", "runs");
});

it("names its view for the docs reader, so a reveal can find the tab that shows a section", /** The tab carries its view in data-docs-view. */ () => {
  const { tab } = renderRuns();
  expect(tab).toHaveAttribute("data-docs-view", "runs");
});

it("switches in place on a plain click", () => {
  const { tab, onSelect } = renderRuns();
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
  fireEvent(tab, event);
  expect(onSelect).toHaveBeenCalledWith("runs");
  expect(event.defaultPrevented).toBe(true);
});

it.each([
  ["Cmd", { metaKey: true }],
  ["Ctrl", { ctrlKey: true }],
  ["Shift", { shiftKey: true }],
  ["middle", { button: 1 }],
])("leaves a %s click to the browser", (_name, init) => {
  const { tab, onSelect } = renderRuns();
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init });
  fireEvent(tab, event);
  expect(onSelect).not.toHaveBeenCalled();
  expect(event.defaultPrevented).toBe(false);
});

// Review finding (2026-11-11): a link ignores Space, which selected the tab while it was a button.
it("selects on Space, as a tab button did", () => {
  const { tab, onSelect } = renderRuns();
  const event = new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
  fireEvent(tab, event);
  expect(onSelect).toHaveBeenCalledWith("runs");
  expect(event.defaultPrevented).toBe(true);
});
