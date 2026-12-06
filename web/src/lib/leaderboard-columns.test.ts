import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { parseHiddenColumns, toggleColumn, useHiddenColumns } from "./leaderboard-columns";

afterEach(() => localStorage.clear());

describe("leaderboard column choice", () => {
  it("shows every column again when browser storage is cleared in another tab", () => {
    localStorage.setItem("ge.leaderboard-columns:u1", '["judge"]');
    const { result } = renderHook(() => useHiddenColumns("u1"));
    expect(result.current.hidden).toEqual(["judge"]);
    localStorage.clear();
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: null }));
    });
    expect(result.current.hidden).toEqual([]);
  });

  it("shows every column until the viewer hides one", () => {
    expect(parseHiddenColumns(null)).toEqual([]);
    expect(parseHiddenColumns(undefined)).toEqual([]);
  });

  it("reads the hidden columns a stored list names", () => {
    expect(parseHiddenColumns('["judge","options"]')).toEqual(["judge", "options"]);
  });

  it("hides nothing for a stored value it cannot read, and drops entries that are not names", () => {
    expect(parseHiddenColumns("not json")).toEqual([]);
    expect(parseHiddenColumns('{"judge":true}')).toEqual([]);
    expect(parseHiddenColumns('[1,"judge",null]')).toEqual(["judge"]);
  });

  it("adds a column to the hidden list, or takes it off when it is already there", () => {
    expect(toggleColumn(["judge"], "options")).toEqual(["judge", "options"]);
    expect(toggleColumn(["judge", "options"], "judge")).toEqual(["options"]);
  });
});
