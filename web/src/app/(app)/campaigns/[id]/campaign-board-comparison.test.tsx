// Install the replica mock before importing the board.
import { campaign, deferred, finished, ID, renderBoard, run, tileAt, zero } from "./campaign-board.test-support";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { PropsWithChildren } from "react";
import { describe, expect, it, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import type { Campaign } from "@/data/campaigns-client";
import { useCampaignComparison } from "@/data/campaigns-hooks";
import { ApiRequestError } from "@/data/client";

import { CampaignBoard } from "./campaign-board";

/** A ready comparison as the replica delivers it. */
function replicaStandings(model: string) {
  return [{ payload: {
    outside_trials: 0,
    rows: [{ config_digest: model, harness: "codex", harness_version: "1",
      model_provider: "openai", model_name: model, reasoning_effort: "high", task_means: { 0: 0.7 } }],
  } }];
}

describe("refreshing the comparison", () => {
  /** Refresh remains available while a completed campaign awaits a saved comparison. */
  it("refreshes a finished REST comparison that is still building", async () => {
    zero.client = {};
    zero.tiles = [finished(0, 1)];
    vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(campaign({ status: "complete", publishedAt: 5 }));
    const comparison = vi.spyOn(campaignsApi, "fetchCampaignComparison")
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({ rows: [run("other", 1, 0.5)], outsideTrials: 0 });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Building")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText("1st of 2 on these 1 tasks")).toBeInTheDocument();
    expect(comparison).toHaveBeenCalledTimes(2);
  });

  /** A completed campaign can pick up newly scored peers through its REST fallback. */
  it("refreshes saved standings on a completed campaign while Zero is unavailable", async () => {
    zero.client = undefined;
    zero.connected = false;
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), [finished(0, 1)], [run("old model", 1, 0.5)]);
    expect(await screen.findByText("openai/old model")).toBeInTheDocument();

    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("new model", 1, 0.7)], outsideTrials: 0,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }, { timeout: 300 }));

    expect(await screen.findByText("openai/new model")).toBeInTheDocument();
    expect(screen.queryByText("openai/old model")).toBeNull();
  });

  /** A failed standings read after reauthorization can be retried from the board. */
  it("retries failed standings recovery on a completed campaign", async () => {
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), [finished(0, 1)], [], {
      comparisonError: new Error("comparison unavailable"),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");

    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("recovered", 1, 0.7)], outsideTrials: 0,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }, { timeout: 300 }));

    expect(await screen.findByText("openai/recovered")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  /** An error after Building keeps the button and drops the finished board's pause notice. */
  it("shows only Refresh after a completed comparison's Building read fails", async () => {
    zero.tiles = [finished(0, 1)];
    vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(campaign({ status: "complete", publishedAt: 5 }));
    vi.spyOn(campaignsApi, "fetchCampaignComparison")
      .mockResolvedValueOnce(null)
      .mockRejectedValueOnce(new Error("comparison unavailable"));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Building")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");
    expect(screen.queryByText(/Live updates are paused/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });

  /** A refusal hides prior standings even if Zero never reported a revocation. */
  it.each([
    { status: 403, revoked: true },
    { status: 401, revoked: false },
    { status: 403, revoked: false },
    { status: 404, revoked: false },
  ])("drops old standings on HTTP $status (revoked: $revoked)", async ({ status, revoked }) => {
    if (revoked) zero.comparison = { zeroReadRevokedAt: Date.now() };
    else zero.client = undefined;
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();
    vi.mocked(campaignsApi.fetchCampaignComparison).mockRejectedValueOnce(
      new ApiRequestError("Comparison refused", status),
    );

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Comparison refused");
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });

  /** A late REST refusal hides a replica answer until a fresh comparison authorizes it. */
  it("hides standings when REST refuses a pending read after Zero returns", async () => {
    const { redraw } = renderBoard(campaign(), [finished(0, 1)]);
    const refusal = deferred();
    const fresh = deferred<campaignsApi.CampaignComparison>();
    const read = vi.mocked(campaignsApi.fetchCampaignComparison)
      .mockImplementationOnce(/** Hold the refusal until Zero supplies a visible row. */ async () => {
        await refusal.promise;
        throw new ApiRequestError("Comparison refused", 403);
      })
      .mockReturnValueOnce(fresh.promise);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));

    zero.comparison = replicaStandings("replica");
    redraw();
    expect(screen.getByText("openai/replica")).toBeInTheDocument();

    refusal.resolve();
    await waitFor(() => expect(screen.queryByText("openai/replica")).toBeNull(), { timeout: 250 });
    expect(screen.getByRole("alert")).toHaveTextContent("Comparison refused");
    expect(read).toHaveBeenCalledTimes(1);

    zero.campaign = { status: "complete" };
    redraw();
    expect(screen.queryByText("openai/replica")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("openai/replica")).toBeNull();

    fresh.resolve({ rows: [run("authorized", 1, 0.7)], outsideTrials: 0 });
    expect(await screen.findByText("openai/replica")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  /** The tab keeps the refusal when the board's ordinary query entries expire. */
  it("keeps replica standings hidden after reopening with expired queries", async () => {
    const { client, unmount } = renderBoard(campaign(), [finished(0, 1)], [], {
      comparisonError: new ApiRequestError("Comparison refused", 403),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Comparison refused");

    vi.useFakeTimers();
    try {
      unmount();
      await vi.runOnlyPendingTimersAsync();
    } finally {
      vi.useRealTimers();
    }

    zero.comparison = replicaStandings("replica");
    render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
    await screen.findByRole("region", { name: "Task grid" });
    expect(screen.queryByText("openai/replica")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent("Comparison refused");
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2);
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);
  });

  /** Authorizing one campaign leaves another campaign's outstanding refusal in place. */
  it("clears only the refusal for the campaign that was authorized", async () => {
    const secondId = "88888888-8888-4888-8888-888888888888";
    const authorized = new Set<string>();
    vi.spyOn(campaignsApi, "fetchCampaign").mockImplementation(async (campaignId) => campaign({ campaignId }));
    vi.spyOn(campaignsApi, "fetchCampaignComparison").mockImplementation(
      /** Each campaign can regain access independently. */ async (campaignId) => {
        if (!authorized.has(campaignId)) throw new ApiRequestError("Comparison refused", 403);
        return { rows: [run("authorized", 1, 0.7)], outsideTrials: 0 };
      },
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
    /** Open each campaign for the same viewer over the same query cache. */
    function open(campaignId: string) {
      zero.tiles = [finished(0, 1, { campaignId })];
      return render(
        <QueryClientProvider client={client}>
          <CampaignBoard campaignId={campaignId} duplicateOf={null} />
        </QueryClientProvider>,
      );
    }
    const first = open(ID);
    expect(await screen.findByRole("alert")).toHaveTextContent("Comparison refused");
    first.unmount();

    const second = open(secondId);
    expect(await screen.findByRole("alert")).toHaveTextContent("Comparison refused");
    authorized.add(secondId);
    const secondRefresh = screen.getByRole("button", { name: "Refresh" });
    await waitFor(() => expect(secondRefresh).toBeEnabled());
    fireEvent.click(secondRefresh);
    expect(await screen.findByText("openai/authorized")).toBeInTheDocument();
    second.unmount();

    zero.comparison = replicaStandings("first replica");
    open(ID);
    expect(await screen.findByRole("alert")).toHaveTextContent("Comparison refused");
    expect(screen.queryByText("openai/first replica")).toBeNull();

    authorized.add(ID);
    const refresh = screen.getByRole("button", { name: "Refresh" });
    await waitFor(() => expect(refresh).toBeEnabled());
    fireEvent.click(refresh);
    expect(await screen.findByText("openai/first replica")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  /** A success can clear only the refusal that was current when its request started. */
  it("keeps a newer refusal when an older comparison read succeeds", async () => {
    const olderResult = deferred<campaignsApi.CampaignComparison>();
    const rows = { rows: [run("authorized", 1, 0.7)], outsideTrials: 0 };
    const read = vi.spyOn(campaignsApi, "fetchCampaignComparison")
      .mockRejectedValueOnce(new ApiRequestError("First refusal", 403))
      .mockReturnValueOnce(olderResult.promise)
      .mockRejectedValueOnce(new ApiRequestError("Newer refusal", 403))
      .mockResolvedValueOnce(rows);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    /** Observe both status keys for the same viewer and campaign. */
    function Cache({ children }: PropsWithChildren) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    const earlier = renderHook((fallbackNeeded: boolean) => useCampaignComparison("viewer", ID, "open", {
      canRead: true, fallbackNeeded,
    }), { wrapper: Cache, initialProps: true });
    await waitFor(() => expect(earlier.result.current.refusal?.message).toBe("First refusal"));
    earlier.rerender(false);

    const olderRead = earlier.result.current.comparison.refetch();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    const later = renderHook(() => useCampaignComparison("viewer", ID, "complete", {
      canRead: true, fallbackNeeded: false,
    }), { wrapper: Cache });
    await act(async () => { await later.result.current.comparison.refetch(); });
    await waitFor(() => expect(later.result.current.refusal?.message).toBe("Newer refusal"));

    await act(async () => {
      olderResult.resolve(rows);
      await olderRead;
    });
    await waitFor(() => expect(earlier.result.current.comparison.isSuccess).toBe(true));
    expect(earlier.result.current.refusal?.message).toBe("Newer refusal");
    expect(earlier.result.current.usesRest).toBe(true);

    await act(async () => { await later.result.current.comparison.refetch(); });
    await waitFor(() => expect(earlier.result.current.refusal).toBeUndefined());
    expect(earlier.result.current.usesRest).toBe(false);
  });

  it.each(["filling", "open"] as const)("retries a failed comparison while %s with live tiles", async (status) => {
    zero.campaign = { status };
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    renderBoard(campaign({ status }), [finished(0, 1)], [], {
      comparisonError: new Error("comparison unavailable"),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");
    expect(screen.queryByText(/Live updates are paused/)).not.toBeInTheDocument();

    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("recovered", 1, 0.7)], outsideTrials: 0,
    });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText("openai/recovered")).toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("losing access", () => {
  /** Reopening requires fresh authorization with and without a continuing Zero marker. */
  it.each([
    { marker: "cleared", remains: false },
    { marker: "present", remains: true },
  ])("hides prior authorization on reopen with the marker $marker", async ({ remains }) => {
    zero.tiles = [finished(0, 1)];
    const read = vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(campaign({ viewerCanEnd: true }));
    const comparison = vi.spyOn(campaignsApi, "fetchCampaignComparison").mockResolvedValueOnce({
      rows: [run("previous", 1, 0.5)], outsideTrials: 0,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
    /** Open either board instance over the same retained queries. */
    const board = (open: boolean) => (
      <QueryClientProvider client={client}>
        {open ? <CampaignBoard campaignId={ID} duplicateOf={null} /> : null}
      </QueryClientProvider>
    );
    const { rerender } = render(board(true));
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "End campaign" })).toBeInTheDocument();

    zero.campaign = { zeroReadRevokedAt: 100 };
    comparison.mockResolvedValueOnce({ rows: [run("previous scope", 1, 0.65)], outsideTrials: 0 });
    rerender(board(true));
    expect(await screen.findByText("openai/previous scope")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "End campaign" })).toBeInTheDocument();
    rerender(board(false));

    if (!remains) zero.campaign = undefined;
    const freshCampaign = deferred<Campaign>();
    const freshStandings = deferred<campaignsApi.CampaignComparison>();
    read.mockReturnValueOnce(freshCampaign.promise);
    comparison.mockReturnValueOnce(freshStandings.promise);
    rerender(board(true));
    await waitFor(() => expect(read).toHaveBeenCalledTimes(3));
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(screen.queryByText("openai/previous scope")).toBeNull();

    freshCampaign.resolve(campaign());
    await waitFor(() => expect(comparison).toHaveBeenCalledTimes(3));
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(screen.queryByText("openai/previous scope")).toBeNull();
    freshStandings.resolve({ rows: [run("fresh", 1, 0.6)], outsideTrials: 0 });
    expect(await screen.findByText("openai/fresh")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
  });

  /** Equal timestamps can mark separate withdrawals on one read or on different reads. */
  it.each([
    { read: "campaign", returnCampaign: true },
    { read: "comparison", returnCampaign: false },
  ] as const)("reauthorizes a second $read withdrawal carrying the same timestamp", async ({ read, returnCampaign }) => {
    const { redraw } = renderBoard(campaign({ viewerCanEnd: true }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();

    const marker = 100;
    zero.campaign = { zeroReadRevokedAt: marker };
    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("first authorization", 1, 0.7)], outsideTrials: 0,
    });
    redraw();
    expect(await screen.findByText("openai/first authorization")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "End campaign" })).toBeInTheDocument();

    if (returnCampaign) {
      zero.campaign = { status: "open" };
      redraw();
    }
    const fresh = deferred<Campaign>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(fresh.promise);
    zero[read] = { zeroReadRevokedAt: marker };
    redraw();

    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
    expect(screen.queryByText("openai/first authorization")).toBeNull();
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(3);
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2);

    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("second authorization", 1, 0.8)], outsideTrials: 0,
    });
    fresh.resolve(campaign());
    expect(await screen.findByText("openai/second authorization")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
  });

  /** A new replica row cannot let an old REST result authorize the suspended board. */
  it("keeps old viewer fields and standings hidden when the revocation marker clears", async () => {
    const { redraw } = renderBoard(campaign({ viewerCanEnd: true }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByRole("button", { name: "End campaign" })).toBeInTheDocument();
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValue({
      rows: [run("fresh", 1, 0.7)], outsideTrials: 0,
    });
    zero.campaign = { zeroReadRevokedAt: Date.now() };
    redraw();
    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2));

    zero.campaign = { status: "open" };
    redraw();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2);
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);

    authorization.resolve(campaign({ viewerCanEnd: false }));
    expect(await screen.findByText("openai/fresh")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
  });

  /** Access can return after the first post-revocation REST read was refused. */
  it("reauthorizes again when a replica row returns after REST denied the campaign", async () => {
    const { redraw } = renderBoard(campaign({ viewerCanEnd: true }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByRole("button", { name: "End campaign" })).toBeInTheDocument();
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    vi.mocked(campaignsApi.fetchCampaign)
      .mockRejectedValueOnce(new ApiRequestError("Campaign unavailable", 404))
      .mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValue({
      rows: [run("fresh", 1, 0.7)], outsideTrials: 0,
    });
    zero.campaign = { zeroReadRevokedAt: Date.now() };
    redraw();
    expect(await screen.findByRole("alert")).toHaveTextContent("Campaign unavailable");

    zero.campaign = { status: "open" };
    redraw();
    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(3), { timeout: 250 });
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);

    authorization.resolve(campaign({ viewerCanEnd: false }));
    expect(await screen.findByText("openai/fresh")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  /** A returned replica comparison waits for the scoped REST comparison to authorize it. */
  it("waits for a fresh standings read when the replica comparison comes back first", async () => {
    const { redraw } = renderBoard(campaign(), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();

    const comparison = deferred<campaignsApi.CampaignComparison>();
    vi.mocked(campaignsApi.fetchCampaignComparison).mockReturnValueOnce(comparison.promise);
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    redraw();
    await waitFor(() => expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2));

    zero.comparison = replicaStandings("replica");
    redraw();
    expect(screen.queryByText("openai/replica")).toBeNull();
    expect(screen.queryByText("openai/previous")).toBeNull();

    comparison.resolve({ rows: [run("confirmed", 1, 0.7)], outsideTrials: 0 });
    expect(await screen.findByText("openai/replica")).toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2);

    zero.campaign = { status: "complete" };
    redraw();
    expect(screen.getByText("openai/replica")).toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2);
  });

  /** A comparison-only revocation hides the old rankings until both fresh REST reads finish. */
  it("reauthorizes and reloads standings when only the comparison is revoked", async () => {
    zero.campaign = campaign();
    const { redraw } = renderBoard(campaign(), [finished(0, 1)], [run("old model", 1, 0.5)]);
    expect(await screen.findByText("openai/old model")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    const latest = deferred<campaignsApi.CampaignComparison>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockReturnValueOnce(latest.promise);
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    redraw();

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2), { timeout: 300 });
    expect(screen.queryByText("openai/old model")).toBeNull();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);

    authorization.resolve(campaign());
    await waitFor(() => expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("openai/old model")).toBeNull();

    latest.resolve({ rows: [run("new model", 1, 0.7)], outsideTrials: 0 });
    expect(await screen.findByText("openai/new model")).toBeInTheDocument();
  });

  /** Show the board, then take its replica reads away while it stays open. */
  async function revokeBoard(
    nextRead: () => Promise<Campaign>, reads: readonly ("campaign" | "tiles" | "comparison")[] = ["campaign", "tiles"],
  ) {
    const { redraw } = renderBoard(campaign(), [finished(0, 1)]);
    await screen.findByRole("region", { name: "Task grid" });
    vi.mocked(campaignsApi.fetchCampaign).mockImplementation(nextRead);
    const revoked = { zeroReadRevokedAt: Date.now() };
    for (const read of reads) zero[read] = revoked;
    redraw();
  }

  /** Each replica read can independently revoke the board. */
  it.each(["campaign", "tiles", "comparison"] as const)("shows the refusal when the %s read is revoked and REST denies access", async (read) => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 1)]);
    await revokeBoard(() => Promise.reject(new ApiRequestError("gone", 404)), [read]);

    expect(await screen.findByRole("alert")).toHaveTextContent("gone");
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);
  });

  it("waits for fresh authorization when only tiles are revoked and REST has tiles", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 1)]);
    const authorization = deferred<Campaign>();
    await revokeBoard(() => authorization.promise, ["tiles"]);

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2), { timeout: 250 });
    expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument();

    authorization.resolve(campaign());
    expect(await screen.findByRole("region", { name: "Task grid" })).toBeInTheDocument();
  });

  it("keeps the board when the reread still allows it", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 1)]);
    await revokeBoard(() => Promise.resolve(campaign()));

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("region", { name: "Task grid" })).toBeInTheDocument();
    expect(tileAt(0)).toHaveAttribute("title", expect.stringContaining("finished"));
  });
});
