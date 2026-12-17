import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { TrialRunAnalyze } from "@/app/(app)/trials/[id]/trial-review";
import * as identityStore from "@/lib/identity-store";
import { fetchJob } from "@/data/client";

const association = vi.hoisted(() => ({ readableJobId: "job" as string | null }));
vi.mock("@/data/client", async (original) => ({ ...await original<typeof import("@/data/client")>(), fetchJob: vi.fn() }));
vi.mock("@/data/hooks", async (original) => ({ ...await original<typeof import("@/data/hooks")>(), useTrialAssociation: () => ({ data: { jobId: "job", readableJobId: association.readableJobId } }) }));
vi.mock("@/components/analyze-control", () => ({ AnalyzeControl: ({ launchable }: { launchable: boolean }) => <><a href="/report">View analysis</a>{launchable ? <button>Launch analysis</button> : null}</> }));
afterEach(() => { association.readableJobId = "job"; cleanup(); vi.clearAllMocks(); });

it.each([
  ["contributor", "dev-contributor", true],
  ["contributor", "someone-else", false],
  ["contributor", undefined, false],
  ["admin", "someone-else", true],
] as const)("keeps reports and gates trial job launch for %s / %s", async (role, submittedBy, allowed) => {
  identityStore.setIdentity(identityStore.PRESETS[role]);
  vi.mocked(fetchJob).mockResolvedValue({ id: "job", submittedBy, submittedAt: "2026-10-16T00:00:00Z", kind: "harbor_run", status: "succeeded", environment: "docker", cancelRequestedAt: null, estimatedUsd: null, trialIds: [], liveTrialIds: [] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><TrialRunAnalyze trialId="trial" devUserId={identityStore.PRESETS[role].userId} /></QueryClientProvider>);
  expect(await screen.findByRole("link", { name: "View analysis" })).toBeInTheDocument();
  expect(Boolean(screen.queryByRole("button", { name: "Launch analysis" }))).toBe(allowed);
});

it("skips fetchJob and hides controls when readableJobId is null", async () => {
  association.readableJobId = null;
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><TrialRunAnalyze trialId="trial" devUserId={identityStore.PRESETS.contributor.userId} /></QueryClientProvider>);
  await Promise.resolve();
  expect(fetchJob).not.toHaveBeenCalled();
  expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Launch analysis" })).toBeNull();
});
