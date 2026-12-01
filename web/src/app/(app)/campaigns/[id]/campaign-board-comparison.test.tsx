// Install the replica mock before importing the board.
import { campaign, deferred, finished, ID, renderBoard, run, tileAt, zero } from "./campaign-board.test-support";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import type { Campaign } from "@/data/campaigns-client";
import { ApiRequestError } from "@/data/client";

import { CampaignBoard } from "./campaign-board";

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
  /** A new replica row cannot let an old REST result authorize the suspended board. */
  it("keeps old viewer fields and standings hidden when the revocation marker clears", async () => {
    const { rerender, client } = renderBoard(campaign({ viewerCanEnd: true }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByRole("button", { name: "End campaign" })).toBeInTheDocument();
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValue({
      rows: [run("fresh", 1, 0.7)], outsideTrials: 0,
    });
    /** Rerender the board on the same query client. */
    function updateReplica() {
      rerender(
        <QueryClientProvider client={client}>
          <CampaignBoard campaignId={ID} duplicateOf={null} />
        </QueryClientProvider>,
      );
    }
    zero.campaign = { zeroReadRevokedAt: Date.now() };
    updateReplica();
    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2));

    zero.campaign = { status: "open" };
    updateReplica();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2);
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);

    authorization.resolve(campaign({ viewerCanEnd: false }));
    expect(await screen.findByText("openai/fresh")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
  });

  /** A comparison-only revocation hides the old rankings until both fresh REST reads finish. */
  it("reauthorizes and reloads standings when only the comparison is revoked", async () => {
    zero.campaign = campaign();
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)], [run("old model", 1, 0.5)]);
    expect(await screen.findByText("openai/old model")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    const latest = deferred<campaignsApi.CampaignComparison>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockReturnValueOnce(latest.promise);
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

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
  async function revokeBoard(nextRead: () => Promise<Campaign>, comparisonOnly = false) {
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)]);
    await screen.findByRole("region", { name: "Task grid" });
    vi.mocked(campaignsApi.fetchCampaign).mockImplementation(nextRead);
    const revoked = { zeroReadRevokedAt: Date.now() };
    if (comparisonOnly) zero.comparison = revoked;
    else {
      zero.campaign = revoked;
      zero.tiles = revoked;
    }
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
  }

  /** Either a revoked board read or a revoked comparison requires fresh authority. */
  it.each([
    { read: "campaign and tiles", comparisonOnly: false },
    { read: "comparison", comparisonOnly: true },
  ])("shows the refusal when the $read is revoked and REST denies access", async ({ comparisonOnly }) => {
    await revokeBoard(() => Promise.reject(new Error("gone")), comparisonOnly);

    expect(await screen.findByRole("alert")).toHaveTextContent("gone");
    expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);
  });

  it("hides the cached board until the reread lands", async () => {
    await revokeBoard(() => new Promise(() => undefined));

    await waitFor(() => expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument());
  });

  it("keeps the board when the reread still allows it", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 1)]);
    await revokeBoard(() => Promise.resolve(campaign()));

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("region", { name: "Task grid" })).toBeInTheDocument();
    expect(tileAt(0)).toHaveAttribute("title", expect.stringContaining("finished"));
  });
});
