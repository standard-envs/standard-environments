"use client";

import { useState } from "react";

import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import { FourRowScroll } from "@/components/four-row-scroll";
import { PersonName } from "@/components/person-name";
import { capabilityColumn, domainColumn, TaskRowActions, TaskSetTable, updatedColumn } from "@/components/task-set-table";
import type { Identity } from "@/contracts";
import { useOrganizationBenchmarks } from "@/data/custom-benchmarks-hooks";
import type { CorpusTask } from "@/data/dataset-client";
import { useOrganizationTasks } from "@/data/hooks";
import { useBillingOrganizations } from "@/data/organizations-hooks";
import { usePersonNames } from "@/data/person-names-hooks";

/** The private benchmarks and tasks others made in the caller's shared organization; nobody else reads or sees them. */
export function OrganizationWork({ identity }: { identity: Identity }) {
  const mine = useBillingOrganizations(identity.userId, identity.email);
  if (!mine.data) return mine.isError ? <ReadFailure retry={() => void mine.refetch()} /> : null;
  const shared = mine.data.organizations.find(/** One people are invited to. */ (each) => each.kind === "shared")?.organizationId;
  // Keyed, so nothing read in one organization stays on screen in the next.
  return shared ? <TeammatesWork key={shared} userId={identity.userId} organizationId={shared} /> : null;
}

/** Says the section could not be read, with a way to read it again. */
function ReadFailure({ retry }: { retry: () => void }) {
  return (
    <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
      Could not load your organization&apos;s work.{" "}
      <button type="button" className="underline" onClick={retry}>
        Retry
      </button>
    </p>
  );
}

/** The section itself, once a teammate has made something. */
function TeammatesWork({ userId, organizationId }: { userId: string; organizationId: string }) {
  const [offset, setOffset] = useState(0);
  const benchmarks = useOrganizationBenchmarks(userId, organizationId);
  const tasks = useOrganizationTasks(userId, organizationId, offset, 50);
  const page = tasks.data;
  const people = usePersonNames(
    (page?.items ?? []).flatMap(/** Its maker and its org. */ (task) => [task.org, ...(task.contributorId ? [task.contributorId] : [])]),
  );
  // A later page that empties steps back, since the paging goes with it.
  if (page && page.items.length === 0 && page.offset > 0 && offset === page.offset) {
    setOffset(Math.max(0, page.offset - page.limit));
  }
  const failed = [benchmarks, tasks].filter(/** A read to try again. */ (read) => read.isError);
  return (
    <>
      {failed.length > 0 ? <ReadFailure retry={() => failed.forEach((read) => void read.refetch())} /> : null}
      {benchmarks.data?.length || page?.total ? (
        <section aria-label="My organization" className="surface-card mb-4 overflow-hidden">
          <h2 className="section-label border-b border-border-soft bg-elev/65 px-4 py-2.5">My organization</h2>
          <CustomBenchmarkCards benchmarks={benchmarks.data ?? []} />
          {page && page.total > 0 ? (
            <FourRowScroll key={page.offset} label="Tasks made in my organization">
              <TaskSetTable
                rows={page.items.map((task) => ({ task }))}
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
          ) : null}
          {page && page.total > page.items.length ? (
            <nav
              aria-label="Organization task pages"
              className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
            >
              <button
                type="button"
                className="button-secondary"
                disabled={page.offset === 0}
                onClick={() => setOffset(Math.max(0, page.offset - page.limit))}
              >
                Previous tasks
              </button>
              <button
                type="button"
                className="button-secondary"
                disabled={page.offset + page.items.length >= page.total}
                onClick={() => setOffset(page.offset + page.limit)}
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
