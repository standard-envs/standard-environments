import { act, cleanup, renderHook } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { useTypedComments } from "./plan-draft";

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.restoreAllMocks();
});

// Break: the browser's copy written from inside a state updater, which React may run again or drop.
it("writes a typed comment to the browser once for each thing typed", () => {
  const write = vi.spyOn(Storage.prototype, "setItem");
  const { result } = renderHook(() => useTypedComments("u1", "shop-web-1"), { wrapper: StrictMode });

  act(() => result.current.type("R1", "Why", ""));
  act(() => result.current.type("R1", "Why?", ""));

  expect(write.mock.calls.map(([, stored]) => JSON.parse(stored))).toEqual([
    { text: "Why", base: "" },
    { text: "Why?", base: "" },
  ]);
  expect(result.current.of("R1")).toEqual({ text: "Why?", base: "" });
});

// Break: two changes before the page draws again, the second built on the map as it was.
it("keeps both points typed before the page draws again", () => {
  const { result } = renderHook(() => useTypedComments("u1", "shop-web-1"));

  act(() => {
    result.current.type("R1", "First", "");
    result.current.type("R2", "Second", "");
  });

  expect(result.current.items).toEqual(["R1", "R2"]);
});
