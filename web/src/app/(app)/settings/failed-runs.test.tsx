import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import { FailedRuns } from "./failed-runs";

const JOB_A = "4f9d918b-f8bc-41ec-b068-0d0924275d5a";
const JOB_B = "1e546eaf-c919-4533-af30-66fb6a02eab8";
const PURGE_ID = "3610d952-ff91-4008-8d96-d6517423aee7";

function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

/** `RunPurgePreviewRead` as `routers/run_purge.py` returns it. */
function previewWire(overrides: Record<string, unknown> = {}) {
  return {
    preview_token: "token-1",
    total: 3,
    counts: [
      { lane: "docker", status: "failed", count: 1 },
      { lane: "gcpbatch", status: "cancelled", count: 2 },
    ],
    job_ids: [JOB_A, JOB_B],
    job_ids_truncated: true,
    local_bytes_estimate: 5 * 1024 * 1024,
    expires_at: "2026-09-21T12:10:00Z",
    ...overrides,
  };
}

/** `RunPurgeRead`: one job purged, one stopped at the bucket step. */
function purgeWire() {
  return {
    purge_id: PURGE_ID,
    requested_by: "dev-admin",
    statuses: ["cancelled", "failed"],
    lanes: null,
    older_than_days: 0,
    outcomes: [
      {
        job_id: JOB_A,
        lane: "docker",
        purged: true,
        bucket_objects_deleted: 0,
        local_bytes_freed: 2048,
        failed_step: null,
        reason: null,
      },
      {
        job_id: JOB_B,
        lane: "gcpbatch",
        purged: false,
        bucket_objects_deleted: 4,
        local_bytes_freed: 0,
        failed_step: "bucket",
        reason: "grader bucket unreachable",
      },
    ],
    bucket_objects_deleted: 4,
    local_bytes_freed: 2048,
    created_at: "2026-09-21T12:00:00Z",
  };
}

function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  render(
    <QueryClientProvider client={queryClient}>
      <FailedRuns />
    </QueryClientProvider>,
  );
  return { invalidate };
}

function bodyOf(call: unknown[]): unknown {
  return JSON.parse((call[1] as RequestInit).body as string);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("FailedRuns", () => {
  it("previews first, names the number of runs, and purges only on a second confirm", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(previewWire()))
      .mockResolvedValueOnce(response(purgeWire()));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    const { invalidate } = mount();

    expect(screen.queryByRole("button", { name: /purge/i })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Preview" }));

    expect(await screen.findByText(/3 runs eligible/)).toBeInTheDocument();
    expect(screen.getByText(/One purge acts on 2/)).toBeInTheDocument();
    expect(screen.getByText(/5\.0 MB of local files/)).toBeInTheDocument();
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((row) => within(row).getAllByRole("cell").map((c) => c.textContent))).toEqual([
      ["docker", "failed", "1"],
      ["gcpbatch", "cancelled", "2"],
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/admin/runs/purge/preview"));
    expect(bodyOf(fetchMock.mock.calls[0])).toEqual({
      statuses: ["failed", "cancelled"],
      older_than_days: 0,
    });

    await user.click(screen.getByRole("button", { name: "Purge 2 runs…" }));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/Remove the files of 2 runs\?/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Yes, purge 2 runs" }));

    expect(await screen.findByText(/Purged 1 run ·/)).toBeInTheDocument();
    expect(fetchMock.mock.calls[1][0]).toBe(apiUrl("/admin/runs/purge"));
    expect(bodyOf(fetchMock.mock.calls[1])).toEqual({ preview_token: "token-1" });
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("1 run not purged");
    expect(alert).toHaveTextContent("1e546eaf · bucket step · grader bucket unreachable");
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["runs"] });
    // The token is spent: the next purge needs a new preview.
    expect(screen.queryByRole("button", { name: /purge/i })).toBeNull();
  });

  it("drops the preview when the filter changes, so a purge matches what is on screen", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(previewWire())));
    const user = userEvent.setup();
    mount();

    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("button", { name: "Purge 2 runs…" });
    await user.click(screen.getByRole("checkbox", { name: "cancelled" }));

    expect(screen.queryByRole("button", { name: /purge/i })).toBeNull();
    expect(screen.queryByText(/eligible/)).toBeNull();
  });

  it("offers the lanes an all-lanes preview reported, and sends the one picked", async () => {
    const fetchMock = vi.fn().mockResolvedValue(response(previewWire()));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    const lane = screen.getByRole("combobox", { name: "Lane" });
    expect(within(lane).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "All lanes",
    ]);
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByText(/3 runs eligible/);
    expect(within(lane).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "All lanes",
      "docker",
      "gcpbatch",
    ]);

    await user.selectOptions(lane, "gcpbatch");
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByText(/3 runs eligible/);

    expect(bodyOf(fetchMock.mock.calls[1])).toEqual({
      statuses: ["failed", "cancelled"],
      older_than_days: 0,
      lanes: ["gcpbatch"],
    });
  });

  it("says nothing matches and offers no purge for an empty preview", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(
          previewWire({ total: 0, counts: [], job_ids: [], job_ids_truncated: false }),
        ),
      ),
    );
    const user = userEvent.setup();
    mount();

    await user.click(screen.getByRole("button", { name: "Preview" }));

    expect(await screen.findByText(/No run matches/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /purge/i })).toBeNull();
  });

  it("asks for a new preview when the API answers 409 purge_preview_expired", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(response(previewWire()))
        .mockResolvedValueOnce(
          response({ detail: { code: "purge_preview_expired" } }, 409),
        ),
    );
    const user = userEvent.setup();
    mount();

    await user.click(screen.getByRole("button", { name: "Preview" }));
    await user.click(await screen.findByRole("button", { name: "Purge 2 runs…" }));
    await user.click(screen.getByRole("button", { name: "Yes, purge 2 runs" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "That preview is no longer valid. Preview again, then confirm.",
    );
    // A refused purge spends the token too: nothing is left to confirm.
    expect(screen.queryByRole("button", { name: /purge/i })).toBeNull();
    expect(screen.queryByText(/eligible/)).toBeNull();
  });

  it("locks the filter while a purge is running, so its progress stays on screen", async () => {
    let finish: (value: Response) => void = () => undefined;
    const running = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(response(previewWire())).mockReturnValueOnce(running),
    );
    const user = userEvent.setup();
    mount();

    await user.click(screen.getByRole("button", { name: "Preview" }));
    await user.click(await screen.findByRole("button", { name: "Purge 2 runs…" }));
    await user.click(screen.getByRole("button", { name: "Yes, purge 2 runs" }));

    expect(await screen.findByRole("button", { name: "Purging…" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "failed" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "cancelled" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Lane" })).toBeDisabled();
    expect(screen.getByRole("spinbutton")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled();

    finish(response(purgeWire()));
    expect(await screen.findByText(/Purged 1 run ·/)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "failed" })).toBeEnabled();
  });

  it("will not preview with the age box cleared, which would read as 0 days", async () => {
    const user = userEvent.setup();
    mount();

    await user.clear(screen.getByRole("spinbutton"));
    expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled();

    await user.type(screen.getByRole("spinbutton"), "7");
    expect(screen.getByRole("button", { name: "Preview" })).toBeEnabled();
  });

  it("will not preview with no status ticked", async () => {
    const user = userEvent.setup();
    mount();

    await user.click(screen.getByRole("checkbox", { name: "failed" }));
    await user.click(screen.getByRole("checkbox", { name: "cancelled" }));

    expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled();
  });
});

/** How each row of the shared mark table puts the purge form in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "form shown, no read made": async () => {
    mount();
    await screen.findByRole("button", { name: "Preview" });
  },
};

it("has an arrangement for every settings-failed-runs row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-failed-runs").map((row) => row.state).sort());
});

it.each(markCases("settings-failed-runs"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=failed-runs");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
