import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY, customBenchmark } from "@/data/custom-benchmarks.test-support";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import type { BenchmarkSource } from "@/data/run-groups-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as identityStore from "@/lib/identity-store";

const synced = vi.hoisted(() => ({ zero: undefined as unknown }));
vi.mock("@/lib/zero-reads", /** Stub Zero hooks so publish tests exercise REST reads cleanly. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  /** Disable replicated benchmark row in publish suite. */
  useZeroCustomBenchmark: () => undefined,
  /** Disable replicated run group list in publish suite. */
  useZeroRunGroupList: () => undefined,
  /** Disable replicated repo sources in publish suite. */
  useZeroRepoSources: () => undefined,
  /** Disable replicated repo imports in publish suite. */
  useZeroRepoImports: () => undefined,
  /** Disable replicated person names so REST answers. */
  useZeroPersonNames: () => ({ rows: undefined, held: false }),
  /** Stub Zero client invalidation handle. */
  useInvalidateZeroReadClient: () => /** No-op client invalidation callback. */ () => undefined,
  /** Return mock Zero client instance. */
  useZeroReadClient: () => synced.zero,
  zeroReadQueries: { leaderboards: { /** Return stub leaderboard page query key. */ page: (args: unknown) => args } },
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }), useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => window.location.pathname }));
vi.mock("../../../runs/benchmark-run-launcher", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../runs/benchmark-run-launcher")>()),
  /** The launcher, reduced to a landmark. */
  BenchmarkRunLauncher: () => <section aria-label="Launch benchmark" />,
}));
vi.mock("../../../runs/benchmark-runs", () => ({
  /** The runs view, reduced to the source it was handed. */
  BenchmarkRuns: (props: { source: BenchmarkSource }) => <p>runs for {props.source.id}</p>,
}));

import { BENCHMARK_ID, member, renderDetail, serve } from "./custom-benchmark-detail.test-support";

beforeEach(() => {
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
});

afterEach(() => {
  vi.restoreAllMocks();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

/** Serves one runnable member and this benchmark read. */
function serveBenchmark(overrides: Partial<CustomBenchmark>) {
  serve([{ ...member(1), canRun: true }]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({ taskCount: 1, ...overrides }),
  );
}

const PUBLISHED = {
  visibility: "public",
  ownerName: "Dev Contributor",
  publishedAt: "2026-11-05T12:00:00Z",
  locked: true,
  canLaunch: true,
} as const;

it("lets an admin publish a private benchmark to Community", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ canEdit: true, canShare: true, canLaunch: true, canPublish: true });
  const publish = vi.spyOn(customBenchmarksApi, "setBenchmarkPublished")
    .mockResolvedValue(customBenchmark({ ...PUBLISHED, locked: false }));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Publish to Community" }));

  await waitFor(() => expect(publish).toHaveBeenCalledWith(BENCHMARK_ID, true));
});

it("lets an admin list a published benchmark on the public site", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ ...PUBLISHED, locked: false, canEdit: true, canShare: true, canPublish: true });
  const list = vi.spyOn(customBenchmarksApi, "setBenchmarkListed")
    .mockResolvedValue(customBenchmark({ ...PUBLISHED, locked: false, listedAt: "2026-11-06T12:00:00Z" }));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: "List on public site" }));

  await waitFor(() => expect(list).toHaveBeenCalledWith(BENCHMARK_ID, true));
});

it("offers no public listing on a private benchmark", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ canEdit: true, canShare: true, canLaunch: true, canPublish: true });
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));

  expect(screen.getByRole("menuitem", { name: "Publish to Community" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "List on public site" })).toBeNull();
});

it("shows a listed benchmark's last refresh, so a stuck one is visible", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ ...PUBLISHED, locked: false, canEdit: true, canShare: true, canPublish: true,
    listedAt: "2026-11-06T12:00:00Z", listingRefreshedAt: "2026-11-06T12:05:00Z" });
  const list = vi.spyOn(customBenchmarksApi, "setBenchmarkListed")
    .mockResolvedValue(customBenchmark({ ...PUBLISHED, locked: false }));
  const user = userEvent.setup();

  renderDetail();
  expect(await screen.findByText(/On the public site · refreshed 2026-11-06/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Remove from public site" }));

  await waitFor(() => expect(list).toHaveBeenCalledWith(BENCHMARK_ID, false));
});

it("lets an admin ask a listed benchmark's page for another refresh", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ ...PUBLISHED, locked: false, canEdit: true, canShare: true, canPublish: true,
    listedAt: "2026-11-06T12:00:00Z", listingRefreshedAt: null });
  const list = vi.spyOn(customBenchmarksApi, "setBenchmarkListed")
    .mockResolvedValue(customBenchmark({ ...PUBLISHED, locked: false, listedAt: "2026-11-06T12:00:00Z" }));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Refresh public page" }));

  await waitFor(() => expect(list).toHaveBeenCalledWith(BENCHMARK_ID, true));
});

it("says a new listing's first refresh is still to come", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ ...PUBLISHED, locked: false, canEdit: true, canShare: true, canPublish: true,
    listedAt: "2026-11-06T12:00:00Z", listingRefreshedAt: null });

  renderDetail();
  expect(await screen.findByText("On the public site · first refresh pending")).toBeInTheDocument();
});

it("freezes a published benchmark's fields and members for its owner", async () => {
  serveBenchmark({ ...PUBLISHED, canEdit: true, canShare: true });

  renderDetail();
  expect(await screen.findByText("Only an admin changes its fields or tasks now.")).toBeInTheDocument();
  // Share was this owner's last action, so the menu goes with it.
  expect(screen.queryByRole("button", { name: "Benchmark actions" })).toBeNull();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeInTheDocument();
});

it("offers an admin no Share on a published benchmark", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serveBenchmark({ ...PUBLISHED, locked: false, canEdit: true, canShare: true, canPublish: true });
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  const items = screen.getAllByRole("menuitem").map((item) => item.textContent);
  expect(items).toContain("Unpublish from Community");
  expect(items).not.toContain("Share…");
});

it("lets a signed-in reader run a Community benchmark without editing it", async () => {
  identityStore.setIdentity(identityStore.PRESETS.lab);
  serveBenchmark({ ...PUBLISHED, canEdit: false, canShare: false });

  renderDetail();
  const back = await screen.findByRole("link", { name: "community benchmark / detail" });
  expect(back).toHaveAttribute("href", "/benchmarks/custom");
  expect(back).toHaveClass("border", "bg-elev");
  expect(screen.getByText("community")).toBeInTheDocument();
  expect(screen.getByText("by Dev Contributor")).toBeInTheDocument();
  expect(screen.queryByText(/anyone signed in/)).toBeNull();
  expect(await screen.findByRole("checkbox", { name: "Select every task" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Benchmark actions" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Actions for task-1-fork" })).toBeNull();
});
