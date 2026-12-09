import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { liveWrapper } from "@/lib/live-events.test-support";
import * as api from "./runs-client";
import { listed, page, readPreference, replica, settle, stored, VIEWER, wirePreference } from "./tests/runs-hooks.test-support";
import { useRuns } from "./runs-hooks";

describe("viewer preferences in run hooks", () => {
  /** A viewer's preference follows replica updates without another REST request. */
  it("shows a viewer's keyed preference and follows its next vote without a REST read", async () => {
    const read = vi.spyOn(api, "fetchRuns");
    /** A stored run whose authorized part carries the viewer's vote count. */
    const row = (votes: number) => ({ ...stored(1), preferenceParts: [{ preference: { human_preference: wirePreference(votes) } }] });
    replica.list = [row(2)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, {}), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data!.items[0]!.humanPreference).toEqual(readPreference(2));
    replica.list = [row(3)];
    view.rerender();
    expect(view.result.current.data!.items[0]!.humanPreference).toEqual(readPreference(3));
    expect(read).not.toHaveBeenCalled();
  });

  /** A decision can reach REST's live read before the stored replica catches up. */
  it("keeps the live REST preference while the search replica has the old vote", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ ...listed[0], humanPreference: readPreference(2) }]));
    replica.connected = true;
    replica.byIds = [{ ...stored(1, "running"), preferenceParts: [{ preference: { human_preference: wirePreference(1) } }] }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data!.items[0]!.humanPreference).toEqual(readPreference(2));
  });
});
