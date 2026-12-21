"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type KeyboardEvent, type MouseEvent, useState } from "react";

import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import type { Identity } from "@/contracts";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import {
  useCustomBenchmarks,
  useOrganizationBenchmarks,
  useSharedBenchmarks,
} from "@/data/custom-benchmarks-hooks";
import { replaceUrl } from "@/lib/url-view";
import { cn } from "@/lib/utils";

import {
  OrganizationBenchmarksCard,
  OrganizationReadFailure,
  useSharedOrganization,
} from "./organization-work";
import {
  BENCHMARK_SUBTABS,
  benchmarksTabFrom,
  type BenchmarksTab,
  DEFAULT_BENCHMARKS_TAB,
  tasksSectionHref,
  tasksTabHref,
} from "./tasks-sections";

type BenchmarksQuery = ReturnType<typeof useCustomBenchmarks>;

/** My benchmarks category view, with Shared with me and My organization benchmarks as sub-items when present. */
export function BenchmarksPane({
  identity,
  benchmarks,
  initialTab,
}: {
  identity: Identity;
  benchmarks: BenchmarksQuery;
  initialTab: BenchmarksTab;
}) {
  const fromUrl = benchmarksTabFrom(useSearchParams().get("tab") ?? undefined);
  const [activeTab, setActiveTab] = useState<BenchmarksTab>(fromUrl);
  const [seen, setSeen] = useState({ initialTab, fromUrl });
  if (seen.initialTab !== initialTab || seen.fromUrl !== fromUrl) {
    setSeen({ initialTab, fromUrl });
    setActiveTab(seen.initialTab !== initialTab ? initialTab : fromUrl);
  }

  /** Switch sub-tabs in place and mirror the choice in the URL without dropping unrelated query params. */
  function selectTab(nextTab: BenchmarksTab) {
    if (typeof window !== "undefined") {
      replaceUrl(tasksTabHref(window.location.pathname, window.location.search, "benchmarks", nextTab));
    }
    setActiveTab(nextTab);
  }

  const sharedBenchmarks = useSharedBenchmarks(identity.userId);
  const sharedOrg = useSharedOrganization(identity);
  if (sharedOrg.sharedId) {
    return (
      <SharedOrgBenchmarksPane
        key={sharedOrg.sharedId}
        identity={identity}
        organizationId={sharedOrg.sharedId}
        benchmarks={benchmarks}
        sharedBenchmarks={sharedBenchmarks}
        activeTab={activeTab}
        onSelectTab={selectTab}
      />
    );
  }
  return (
    <BenchmarksPaneBody
      benchmarks={benchmarks}
      sharedBenchmarks={sharedBenchmarks}
      orgBenchmarks={undefined}
      orgErrorRetry={sharedOrg.isError ? sharedOrg.refetch : undefined}
      activeTab={activeTab}
      onSelectTab={selectTab}
    />
  );
}

/** Keyed by shared organization id so benchmarks from one organization never bleed into another. */
function SharedOrgBenchmarksPane({
  identity,
  organizationId,
  benchmarks,
  sharedBenchmarks,
  activeTab,
  onSelectTab,
}: {
  identity: Identity;
  organizationId: string;
  benchmarks: BenchmarksQuery;
  sharedBenchmarks: ReturnType<typeof useSharedBenchmarks>;
  activeTab: BenchmarksTab;
  onSelectTab: (nextTab: BenchmarksTab) => void;
}) {
  const orgBenchmarks = useOrganizationBenchmarks(identity.userId, organizationId);
  return (
    <BenchmarksPaneBody
      benchmarks={benchmarks}
      sharedBenchmarks={sharedBenchmarks}
      orgBenchmarks={orgBenchmarks.data}
      orgErrorRetry={orgBenchmarks.isError ? () => void orgBenchmarks.refetch() : undefined}
      activeTab={activeTab}
      onSelectTab={onSelectTab}
    />
  );
}

/** Render the My benchmarks category body and conditional sub-tab bar for Shared with me and My organization. */
function BenchmarksPaneBody({
  benchmarks,
  sharedBenchmarks,
  orgBenchmarks,
  orgErrorRetry,
  activeTab,
  onSelectTab,
}: {
  benchmarks: BenchmarksQuery;
  sharedBenchmarks: ReturnType<typeof useSharedBenchmarks>;
  orgBenchmarks: readonly CustomBenchmark[] | undefined;
  orgErrorRetry: (() => void) | undefined;
  activeTab: BenchmarksTab;
  onSelectTab: (nextTab: BenchmarksTab) => void;
}) {
  const sharedList = sharedBenchmarks.data ?? [];
  const orgList = orgBenchmarks ?? [];
  const tabCounts: Record<BenchmarksTab, number | undefined> = {
    mine: benchmarks.data?.length,
    shared: sharedList.length,
    organization: orgList.length,
  };
  const availableTabs = BENCHMARK_SUBTABS.filter(/** Show Shared and Organization tabs only when they hold items. */ (tab) => {
    if (tab.id === "mine") return true;
    if (tab.id === "shared") return sharedList.length > 0;
    return orgList.length > 0;
  });
  const selectedTab: BenchmarksTab = availableTabs.some(
    /** Keep the active tab only while its category is available. */ (tab) => tab.id === activeTab,
  )
    ? activeTab
    : DEFAULT_BENCHMARKS_TAB;

  /** Switch in place on unmodified primary clicks while letting modified or middle clicks open the link. */
  function handleTabClick(event: MouseEvent<HTMLAnchorElement>, tabId: BenchmarksTab) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    onSelectTab(tabId);
  }

  /** Allow Space to select a link-rendered tab, matching ViewTab keyboard behavior. */
  function handleTabKeyDown(event: KeyboardEvent<HTMLAnchorElement>, tabId: BenchmarksTab) {
    if (event.key !== " ") return;
    event.preventDefault();
    onSelectTab(tabId);
  }

  return (
    <>
      {benchmarks.isError ? (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your benchmarks.{" "}
          <button type="button" className="underline" onClick={/** Retry loading owned benchmarks. */ () => void benchmarks.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {sharedBenchmarks.isError ? (
        <p role="alert" className="mb-4 text-err">
          Could not load shared benchmarks.{" "}
          <button type="button" className="underline" onClick={/** Retry loading shared benchmarks. */ () => void sharedBenchmarks.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {orgErrorRetry ? <OrganizationReadFailure retry={orgErrorRetry} /> : null}

      {availableTabs.length > 1 ? (
        <div
          role="tablist"
          aria-label="Benchmark views"
          className="mb-4 flex flex-wrap items-center gap-1 border-b border-border-soft pb-2"
        >
          {availableTabs.map((tab) => {
            const selected = selectedTab === tab.id;
            const count = tabCounts[tab.id];
            return (
              <a
                key={tab.id}
                role="tab"
                aria-selected={selected}
                href={tasksSectionHref("benchmarks", tab.id)}
                onClick={/** Switch benchmark sub-tab in place. */ (event) => handleTabClick(event, tab.id)}
                onKeyDown={/** Select benchmark sub-tab on Space. */ (event) => handleTabKeyDown(event, tab.id)}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-[12px] font-medium transition-colors",
                  selected
                    ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_22%,transparent)]"
                    : "text-muted hover:bg-elev hover:text-text",
                )}
              >
                <span>{tab.label}</span>
                {count !== undefined ? (
                  <>
                    {" "}
                    <span className="font-mono text-[10.5px] tabular-nums text-faint">{count}</span>
                  </>
                ) : null}
              </a>
            );
          })}
        </div>
      ) : null}

      {selectedTab === "mine" && benchmarks.data ? (
        <section
          data-docs-target="tasks-custom-benchmarks"
          tabIndex={-1}
          aria-label="My benchmarks"
          className="surface-card mb-4 overflow-hidden"
        >
          <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <span className="section-label">My benchmarks</span>
            <span className="font-mono text-[10.5px] text-faint">{benchmarks.data.length}</span>
          </div>
          {/* Mounted even when empty: it keeps a partial delete's note after the last card goes. */}
          <CustomBenchmarkCards benchmarks={benchmarks.data} />
          {benchmarks.data.length > 0 ? null : (
            <p className="px-4 py-3 font-mono text-[11px] text-faint">
              No custom benchmarks yet. Fork tasks from a{" "}
              <Link href="/benchmarks" className="underline">
                benchmark
              </Link>{" "}
              into a new one, or create one here.
            </p>
          )}
        </section>
      ) : null}

      {selectedTab === "shared" && sharedList.length > 0 ? (
        <section aria-label="Shared with me" className="surface-card mb-4 overflow-hidden">
          <h2 className="section-label border-b border-border-soft bg-elev/65 px-4 py-2.5">
            Shared with me
          </h2>
          <CustomBenchmarkCards benchmarks={sharedList} />
        </section>
      ) : null}

      {selectedTab === "organization" && orgList.length > 0 ? (
        <OrganizationBenchmarksCard benchmarks={orgList} />
      ) : null}
    </>
  );
}
