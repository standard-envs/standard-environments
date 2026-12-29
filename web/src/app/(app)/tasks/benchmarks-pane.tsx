"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type KeyboardEvent, type MouseEvent, type ReactNode, useState } from "react";

import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import type { Identity } from "@/contracts";
import {
  useCustomBenchmarks,
  useOrganizationBenchmarks,
  useSharedBenchmarks,
} from "@/data/custom-benchmarks-hooks";
import { queryView, useMarkContent } from "@/lib/page-reads";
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
  actions,
  creationForm,
}: {
  identity: Identity;
  benchmarks: BenchmarksQuery;
  initialTab: BenchmarksTab;
  actions: ReactNode;
  creationForm: ReactNode;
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
  const orgBenchmarks = useOrganizationBenchmarks(identity.userId, sharedOrg.sharedId);
  const sharedList = sharedBenchmarks.data ?? [];
  const orgList = sharedOrg.sharedId ? (orgBenchmarks.data ?? []) : [];
  let orgErrorRetry: (() => void) | undefined;
  if (sharedOrg.isError) orgErrorRetry = sharedOrg.refetch;
  else if (sharedOrg.sharedId && orgBenchmarks.isError) {
    orgErrorRetry = /** Retry reading organization benchmarks. */ () => void orgBenchmarks.refetch();
  }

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
  const isMine = selectedTab === "mine";
  const owned = isMine ? benchmarks.data : undefined;
  // The other two tabs show only once their rows are read.
  useMarkContent(!isMine || queryView(benchmarks, { keepsData: true }) === "content");

  /** Switch in place on unmodified primary clicks while letting modified or middle clicks open the link. */
  function handleTabClick(event: MouseEvent<HTMLAnchorElement>, tabId: BenchmarksTab) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    selectTab(tabId);
  }

  /** Allow Space to select a link-rendered tab, matching ViewTab keyboard behavior. */
  function handleTabKeyDown(event: KeyboardEvent<HTMLAnchorElement>, tabId: BenchmarksTab) {
    if (event.key !== " ") return;
    event.preventDefault();
    selectTab(tabId);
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

      {isMine || creationForm ? (
        <section
          data-docs-target={isMine ? "tasks-custom-benchmarks" : undefined}
          tabIndex={isMine ? -1 : undefined}
          aria-label={isMine ? "My benchmarks" : undefined}
          className="surface-card mb-4 overflow-hidden"
        >
          {isMine ? (
            <header className="flex flex-wrap items-center justify-end gap-2 border-b border-border-soft bg-elev/65 px-4 py-2">
              <div className="mr-auto flex items-center gap-2">
                <h2 className="section-label">My benchmarks</h2>
                {owned ? (
                  <span className="font-mono text-[10.5px] text-faint">{owned.length}</span>
                ) : null}
              </div>
              {actions}
            </header>
          ) : null}
          {/* Keep progress and the recovery link visible while switching benchmark tabs. */}
          {creationForm}
          {/* Keep the cards mounted after the last deletion to show its partial-delete notice. */}
          {owned ? <CustomBenchmarkCards benchmarks={owned} /> : null}
          {owned?.length === 0 ? (
            <p className="px-4 py-3 font-mono text-[11px] text-faint">
              No custom benchmarks yet. Fork tasks from a{" "}
              <Link href="/benchmarks" className="underline">
                benchmark
              </Link>{" "}
              into a new one, or create one here.
            </p>
          ) : null}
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
        <OrganizationBenchmarksCard key={sharedOrg.sharedId} benchmarks={orgList} />
      ) : null}
    </>
  );
}
