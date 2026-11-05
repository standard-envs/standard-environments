import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { DocsDock } from "./docs-dock";

vi.mock("next/navigation", () => ({ usePathname: () => "/benchmarks", useRouter: () => ({ push: vi.fn() }) }));
vi.mock("next/dynamic", () => ({ default: () => function Reader() { return <p>Guide content</p>; } }));

/** Keep an uncontrolled app form mounted while manipulating its documentation. */
function Workspace() {
  const docs = useDocs();
  return <><button data-docs-trigger onClick={() => docs.setOpen(!docs.open)}>Docs</button><DocsDock><label>Task filter<input defaultValue="original" /></label></DocsDock></>;
}

beforeEach(() => { localStorage.clear(); window.history.replaceState(null, "", "/benchmarks"); });

it("opens, expands and closes the reader without remounting the active app form", () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  const input = screen.getByRole("textbox", { name: "Task filter" });
  fireEvent.change(input, { target: { value: "unsaved selection" } });
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByText("Guide content")).toBeVisible();
  fireEvent.click(screen.getByText("Expand"));
  expect(screen.getByRole("dialog", { name: "Documentation" })).toHaveAttribute("aria-modal", "true");
  fireEvent.click(screen.getByRole("button", { name: "Close documentation" }));
  expect(screen.getByRole("textbox", { name: "Task filter" })).toBe(input);
  expect(input).toHaveValue("unsaved selection");
  expect(screen.getByText("Docs")).toHaveFocus();
});
