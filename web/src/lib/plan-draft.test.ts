import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { type TypedComments, useTypedComments } from "./plan-draft";

/** One tab's page of the same person's round. */
function tab() {
  return renderHook(() => useTypedComments("user-1", "round-1")).result;
}

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

// Break: a tab that lets go of its own copy takes the words another tab has kept since.
it.each<[string, (typed: TypedComments) => void]>([
  ["its save is acknowledged", (typed) => typed.saved("R1", "mine")],
  ["it drops its copy", (typed) => typed.drop("R1")],
  ["it learns the round is closed", (typed) => typed.forget("R1")],
])("keeps another tab's newer words when %s", (_when, letGo) => {
  const first = tab();
  const second = tab();
  act(() => first.current.type("R1", "mine", ""));
  act(() => second.current.type("R1", "mine and more", ""));

  act(() => letGo(first.current));

  expect(tab().current.of("R1")?.text).toBe("mine and more");
});
