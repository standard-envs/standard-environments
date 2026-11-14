import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { PersonName } from "@/data/person-names-client";

import { OrgSlot, rawTitle, TaskLabel } from "./task-label";

const PEOPLE: ReadonlyMap<string, PersonName> = new Map([
  ["dev-contributor", { name: "Dev Contributor", role: "contributor" }],
  ["dev-admin", { name: null, role: "admin" }],
  ["spoofer", { name: "acme/evals", role: "contributor" }],
]);

/** Render one label and return its outer element, the one that carries the hover text and the copy rule. */
function label(org: string, people: ReadonlyMap<string, PersonName> | undefined = PEOPLE) {
  const { container } = render(<TaskLabel org={org} name="q3-ledger-reconcile-1-fork" people={people} />);
  return container.firstElementChild as HTMLElement;
}

/** Select everything in the label, copy, and return what the copy put on the clipboard (undefined if untouched). */
function copyAll(element: HTMLElement) {
  window.getSelection()?.selectAllChildren(element);
  const setData = vi.fn();
  const unprevented = fireEvent.copy(element, { clipboardData: { setData } });
  return { setData, unprevented };
}

describe("OrgSlot", () => {
  it("draws an account's org as its person, in the body font and not as an org slug", () => {
    render(<OrgSlot org="dev-contributor" people={PEOPLE} />);

    const person = screen.getByText("Dev Contributor");
    expect(person).toHaveClass("font-sans", "font-medium", "text-text");
    expect(person).not.toHaveClass("font-mono");
  });

  it("draws Unnamed, faint, for an account whose person saved no name", () => {
    render(<OrgSlot org="dev-admin" people={PEOPLE} />);

    expect(screen.getByText("Unnamed")).toHaveClass("font-sans", "text-faint");
  });

  it("writes an org that is no account, and every org until the names are known, as written", () => {
    const { container, rerender } = render(<OrgSlot org="acme" people={PEOPLE} />);
    expect(container.innerHTML).toBe("acme");

    rerender(<OrgSlot org="dev-contributor" people={undefined} />);
    expect(container.innerHTML).toBe("dev-contributor");
  });

  it("keeps the raw org for a name holding a slash, which could pass for an org/name", () => {
    const { container } = render(<OrgSlot org="spoofer" people={PEOPLE} />);

    expect(container.innerHTML).toBe("spoofer");
  });

  it.each([
    ["division slash", "acme∕evals"],
    ["fraction slash", "acme⁄evals"],
    ["fullwidth solidus", "acme／evals"],
    ["big solidus", "acme⧸evals"],
    ["box drawings diagonal", "acme╱evals"],
  ])("keeps the raw org for a name holding a lookalike slash (%s)", (_kind, name) => {
    const people = new Map([["spoofer", { name, role: "contributor" as const }]]);
    const { container } = render(<OrgSlot org="spoofer" people={people} />);

    expect(container.innerHTML).toBe("spoofer");
  });
});

describe("rawTitle", () => {
  it("gives the raw org/name for hover only when the org reads as a person", () => {
    expect(rawTitle("dev-contributor", "task-1", PEOPLE)).toBe("dev-contributor/task-1");
    expect(rawTitle("dev-admin", "task-1", PEOPLE)).toBe("dev-admin/task-1");
    expect(rawTitle("acme", "task-1", PEOPLE)).toBeUndefined();
    expect(rawTitle("dev-contributor", "task-1", undefined)).toBeUndefined();
  });

  it("gives none for a name holding a slash, since the raw org is what shows", () => {
    expect(rawTitle("spoofer", "task-1", PEOPLE)).toBeUndefined();
  });
});

describe("TaskLabel", () => {
  it("names the person for a personal org and keeps the raw org/name on hover", () => {
    const element = label("dev-contributor");

    expect(element).toHaveTextContent("Dev Contributor/q3-ledger-reconcile-1-fork");
    expect(element).not.toHaveTextContent("dev-contributor");
    expect(element).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
  });

  it("draws the person's name outside the org's mono style, so it cannot pass for an org slug", () => {
    label("dev-contributor");

    const person = screen.getByText("Dev Contributor");
    expect(person).not.toHaveClass("font-mono");
    expect(person).toHaveClass("font-sans");
  });

  it("shows the raw org for a name holding a slash, with no hover text to repeat it", () => {
    const element = label("spoofer");

    expect(element).toHaveTextContent("spoofer/q3-ledger-reconcile-1-fork");
    expect(element).not.toHaveTextContent("acme");
    expect(element).not.toHaveAttribute("title");
  });

  it("reads Unnamed for a personal org whose person saved no name", () => {
    expect(label("dev-admin")).toHaveTextContent("Unnamed/q3-ledger-reconcile-1-fork");
  });

  it("leaves an org that is no account as written, with no hover text to repeat it", () => {
    const element = label("acme");

    expect(element).toHaveTextContent("acme/q3-ledger-reconcile-1-fork");
    expect(element).not.toHaveAttribute("title");
  });

  it("puts the raw org/name on the clipboard when the whole label is copied", () => {
    const { setData, unprevented } = copyAll(label("dev-contributor"));

    expect(setData).toHaveBeenCalledWith("text/plain", "dev-contributor/q3-ledger-reconcile-1-fork");
    expect(unprevented).toBe(false);
  });

  it("treats a selection that adds a line break around the label as the whole label", () => {
    const element = label("dev-contributor");
    vi.spyOn(window, "getSelection").mockReturnValue({
      toString: () => "\nDev Contributor/q3-ledger-reconcile-1-fork\n",
    } as Selection);
    const setData = vi.fn();

    fireEvent.copy(element, { clipboardData: { setData } });

    expect(setData).toHaveBeenCalledWith("text/plain", "dev-contributor/q3-ledger-reconcile-1-fork");
    vi.restoreAllMocks();
  });

  it("leaves a partial selection alone", () => {
    const element = label("dev-contributor");
    window.getSelection()?.selectAllChildren(element.lastElementChild!);
    const setData = vi.fn();

    const unprevented = fireEvent.copy(element, { clipboardData: { setData } });

    expect(setData).not.toHaveBeenCalled();
    expect(unprevented).toBe(true);
  });

  it("leaves the copy of an org shown as written to the browser", () => {
    const { setData, unprevented } = copyAll(label("acme"));

    expect(setData).not.toHaveBeenCalled();
    expect(unprevented).toBe(true);
  });
});
