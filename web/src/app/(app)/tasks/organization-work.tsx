"use client";

import { useState } from "react";

import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import { FourRowScroll } from "@/components/four-row-scroll";
import { PersonName } from "@/components/person-name";
import {
  capabilityColumn,
  domainColumn,
  TaskRowActions,
  TaskSetTable,
  updatedColumn,
} from "@/components/task-set-table";
import type { Identity } from "@/contracts";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import { useOrganizationBenchmarks } from "@/data/custom-benchmarks-hooks";
import type { CorpusTask } from "@/data/dataset-client";
import { useOrganizationTasks } from "@/data/hooks";
import { useBillingOrganizations } from "@/data/organizations-hooks";
import { usePersonNames } from "@/data/person-names-hooks";

/** Resolve the caller's shared organization id, if any, without triggering work queries outside one. */
export function useSharedOrganization(identity: Identity): {
  readonly sharedId: string | undefined;
  readonly isError: boolean;
  readonly refetch: () => void;
} {
  const mine = useBillingOrganizations(identity.userId, identity.email);
  const sharedId = mine.data?.organizations.find(
    /** Match an organization people are invited to. */ (each) => each.kind === "shared",
  )?.organizationId;
  return {
    sharedId,
    isError: !mine.data && mine.isError,
    refetch: /** Retry reading the caller's organizations. */ () => {
      void mine.refetch();
    },
  };
}

/** Alert shown when an organization work query fails, with a button to retry it. */
export function OrganizationReadFailure({ retry }: { retry: () => void }) {
  return (
    <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
      Could not load your organization&apos;s work.{" "}
      <button type="button" className="underline" onClick={retry}>
        Retry
      </button>
    </p>
  );
}

/** Render teammates' private organization benchmarks inside one card section. */
export function OrganizationBenchmarksCard({ benchmarks }: { benchmarks: readonly CustomBenchmark[] }) {
  return (
    <section aria-label="My organization" className="surface-card mb-4 overflow-hidden">
      <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">My organization</span>
        <span className="font-mono text-[10.5px] text-faint">{benchmarks.length}</span>
      </div>
      <CustomBenchmarkCards benchmarks={benchmarks} />
    </section>
  );
}

/** Teammates' private benchmarks in the caller's shared organization; reads nothing outside one. */
export function OrganizationBenchmarks({ identity }: { identity: Identity }) {
  const org = useSharedOrganization(identity);
  if (org.isError) return <OrganizationReadFailure retry={org.refetch} />;
  // Keyed, so nothing read in one organization stays on screen in the next.
  return org.sharedId ? (
    <TeammateBenchmarks key={org.sharedId} userId={identity.userId} organizationId={org.sharedId} />
  ) : null;
}

/** Read and render teammates' private benchmarks for one shared organization. */
function TeammateBenchmarks({ userId, organizationId }: { userId: string; organizationId: string }) {
  const benchmarks = useOrganizationBenchmarks(userId, organizationId);
  return (
    <>
      {benchmarks.isError ? (
        <OrganizationReadFailure retry={/** Retry reading organization benchmarks. */ () => void benchmarks.refetch()} />
      ) : null}
      {benchmarks.data?.length ? <OrganizationBenchmarksCard benchmarks={benchmarks.data} /> : null}
    </>
  );
}

/** Teammates' private tasks in the caller's shared organization; reads nothing outside one. */
export function OrganizationTasks({ identity }: { identity: Identity }) {
  const org = useSharedOrganization(identity);
  if (org.isError) return <OrganizationReadFailure retry={org.refetch} />;
  // Keyed, so nothing read in one organization stays on screen in the next.
  return org.sharedId ? (
    <TeammateTasks key={org.sharedId} userId={identity.userId} organizationId={org.sharedId} />
  ) : null;
}

/** Read and render teammates' private tasks for one shared organization with paging. */
function TeammateTasks({ userId, organizationId }: { userId: string; organizationId: string }) {
  const [offset, setOffset] = useState(0);
  const tasks = useOrganizationTasks(userId, organizationId, offset, 50);
  const page = tasks.data;
  const people = usePersonNames(
    (page?.items ?? []).flatMap(/** Its maker and its org. */ (task) => [
      task.org,
      ...(task.contributorId ? [task.contributorId] : []),
    ]),
  );
  // A later page that empties steps back, since the paging goes with it.
  if (page && page.items.length === 0 && page.offset > 0 && offset === page.offset) {
    setOffset(Math.max(0, page.offset - page.limit));
  }
  return (
    <>
      {tasks.isError ? (
        <OrganizationReadFailure retry={/** Retry reading organization tasks. */ () => void tasks.refetch()} />
      ) : null}
      {page && page.total > 0 ? (
        <section aria-label="My organization" className="surface-card mb-4 overflow-hidden">
          <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <span className="section-label">My organization</span>
            <span className="font-mono text-[10.5px] text-faint">{page.total}</span>
          </div>
          <FourRowScroll key={page.offset} label="Tasks made in my organization">
            <TaskSetTable
              rows={page.items.map(/** Wrap each task row for the shared table. */ (task) => ({ task }))}
              columns={[
                domainColumn(),
                capabilityColumn(),
                updatedColumn(),
                {
                  heading: "Author",
                  cell: ({ task }: { task: CorpusTask }) => (
                    <PersonName
                      person={task.contributorId ? people.data?.get(task.contributorId) : undefined}
                      settled={people.isSuccess && task.contributorId !== undefined}
                    />
                  ),
                },
              ]}
              actions={({ task }) => <TaskRowActions task={task} canFork={false} onFork={() => undefined} />}
              ariaLabel="Organization tasks"
              scrollContained
              people={people.data}
            />
          </FourRowScroll>
          {page.total > page.items.length ? (
            <nav
              aria-label="Organization task pages"
              className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
            >
              <button
                type="button"
                className="button-secondary"
                disabled={page.offset === 0}
                onClick={/** Go to the previous page of organization tasks. */ () => setOffset(Math.max(0, page.offset - page.limit))}
              >
                Previous tasks
              </button>
              <button
                type="button"
                className="button-secondary"
                disabled={page.offset + page.items.length >= page.total}
                onClick={/** Go to the next page of organization tasks. */ () => setOffset(page.offset + page.limit)}
              >
                Next tasks
              </button>
            </nav>
          ) : null}
        </section>
      ) : null}
    </>
  );
}
