import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import { AgentSelector } from "./agent-selector";
import { openRouterAgent, selectorRoster } from "./agent-selector.test-support";

const version = "9.9.9";
const target = { harness: "codex", providerModelId: "vendor/paid", harnessVersion: version };
const row = {
  ...openRouterAgent("codex"),
  harnessVersions: { versions: ["1.0.0"], newestVersion: "1.0.0", syncedAt: null },
};

/** Exercise the card against an active versioned query and its unversioned display row. */
function Card({ read, locked = false }: { read: () => Promise<typeof row>; locked?: boolean }) {
  const query = useQuery({ queryKey: ["agents", "viewer", "models", "codex", version], queryFn: read, retry: false });
  const key = `codex@${version}`;
  return <AgentSelector {...selectorRoster([row])} devUserId="viewer" targets={[target]} onTargetsChange={vi.fn()}
    rows={new Map(query.data ? [[key, query.data]] : [])}
    rowErrors={new Map(query.error ? [[key, query.error]] : [])}
    versionFallbackRows={new Map(query.error ? [[key, row]] : [])}
    pickHarnessVersions targetLocked={locked} />;
}

/** Mount an isolated query cache for each card. */
function mount(read: () => Promise<typeof row>, locked = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><Card read={read} locked={locked} /></QueryClientProvider>);
}

describe("version read recovery", () => {
  it("retries the same version after a 503 for a non-admin", async () => {
    const read = vi.fn().mockRejectedValueOnce(new ApiRequestError("feed down", 503)).mockResolvedValue({ ...row, listedVersion: version });
    mount(read);
    expect(await screen.findByText("feed down")).toBeVisible();
    expect(screen.getByRole("combobox", { name: "codex version" })).toHaveValue(version);
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByText("feed down")).toBeNull());
    expect(read).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("combobox", { name: "codex version" })).toHaveValue(version);
  });

  it.each([[422, false], [503, true]])("offers no retry for status %s when locked is %s", async (status, locked) => {
    mount(vi.fn().mockRejectedValue(new ApiRequestError("version unavailable", status)), locked);
    expect(await screen.findByText("version unavailable")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});
