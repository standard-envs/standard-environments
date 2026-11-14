import { fireEvent, render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { PersonName } from "@/data/person-names-client";

import { orgLabel, rawTitle, TaskLabel } from "./task-label";

const PEOPLE: ReadonlyMap<string, PersonName> = new Map([
  ["dev-contributor", { name: "Dev Contributor", role: "contributor" }],
  ["dev-admin", { name: null, role: "admin" }],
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

describe("orgLabel", () => {
  it("reads an account's org as its saved name, or Unnamed", () => {
    expect(orgLabel("dev-contributor", PEOPLE)).toBe("Dev Contributor");
    expect(orgLabel("dev-admin", PEOPLE)).toBe("Unnamed");
  });

  it("keeps an org that is no account, and every org until the names are known", () => {
    expect(orgLabel("acme", PEOPLE)).toBe("acme");
    expect(orgLabel("dev-contributor", undefined)).toBe("dev-contributor");
  });
});

describe("rawTitle", () => {
  it("gives the raw org/name for hover only when the org reads as a person", () => {
    expect(rawTitle("dev-contributor", "task-1", PEOPLE)).toBe("dev-contributor/task-1");
    expect(rawTitle("dev-admin", "task-1", PEOPLE)).toBe("dev-admin/task-1");
    expect(rawTitle("acme", "task-1", PEOPLE)).toBeUndefined();
    expect(rawTitle("dev-contributor", "task-1", undefined)).toBeUndefined();
  });
});

describe("TaskLabel", () => {
  it("names the person for a personal org and keeps the raw org/name on hover", () => {
    const element = label("dev-contributor");

    expect(element).toHaveTextContent("Dev Contributor/q3-ledger-reconcile-1-fork");
    expect(element).not.toHaveTextContent("dev-contributor");
    expect(element).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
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
