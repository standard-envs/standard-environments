"use client";

import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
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
import type { CorpusTask, CorpusTaskPage } from "@/data/dataset-client";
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

/** Render teammates' private organization tasks at full pane height with paging. */
export function OrganizationTasksCard({
  page,
  onOffsetChange,
}: {
  page: CorpusTaskPage;
  onOffsetChange: (offset: number) => void;
}) {
  const people = usePersonNames(
    page.items.flatMap(/** Its maker and its org. */ (task) => [
      task.org,
      ...(task.contributorId ? [task.contributorId] : []),
    ]),
  );
  return (
    <section aria-label="My organization" className="surface-card mb-4 overflow-hidden">
      <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">My organization</span>
        <span className="font-mono text-[10.5px] text-faint">{page.total}</span>
      </div>
      <div
        key={page.offset}
        role="region"
        aria-label="Tasks made in my organization"
        tabIndex={0}
        className="max-h-[calc(100dvh-16rem)] overflow-auto"
      >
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
      </div>
      {page.total > page.items.length ? (
        <nav
          aria-label="Organization task pages"
          className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
        >
          <button
            type="button"
            className="button-secondary"
            disabled={page.offset === 0}
            onClick={/** Go to the previous page of organization tasks. */ () =>
              onOffsetChange(Math.max(0, page.offset - page.limit))
            }
          >
            Previous tasks
          </button>
          <button
            type="button"
            className="button-secondary"
            disabled={page.offset + page.items.length >= page.total}
            onClick={/** Go to the next page of organization tasks. */ () =>
              onOffsetChange(page.offset + page.limit)
            }
          >
            Next tasks
          </button>
        </nav>
      ) : null}
    </section>
  );
}
