"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";

import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useIdentity } from "@/lib/identity";
import { mayOpenRuns } from "@/lib/nav";

import { RunsLists } from "./runs-lists";

/**
 * Runs — every run this identity can see, and the way back into any of them.
 *
 * This is round 2's core (ticket 139): "I currently cant see my runs when i
 * exit this screen they should show up in the users runs and as well the
 * tasks." A run used to exist only inside the workbench that launched it, so
 * leaving the page lost it and an errored one vanished entirely. Here every
 * run is a row — errored ones included, which is the point of item 1 — and
 * the row is the way back.
 *
 * What "can see" means is the server's `job_visible_to` predicate, not this
 * page's: own runs always, at any status, errored included; plus runs on
 * PUBLIC tasks — benchmark and published — at any status. There is no
 * public-on-success rule for a private or unpublished task, and no global
 * activity row for one either: "anything private by nature shouldn't be
 * included, including a user's unpublished tasks he or she is testing"
 * (principal, 2026-08-27). The client widens nothing and claims nothing the
 * predicate does not already say.
 *
 * Two stacked surfaces, deliberately not one sortable list:
 *
 *   1. **In progress**, aggregated benchmark → task → runs. In-flight runs
 *      are a different question ("what is happening right now, and can I get
 *      back into it") from the archive, and a sort key that a reader can
 *      change would sink them.
 *   2. **The table**, searchable/filterable/sortable on the server's own
 *      parameters.
 *
 * Both read the platform jobs API live. Nothing here reads the bundled trial
 * snapshot: a snapshot cannot contain a run that started a minute ago, which
 * is exactly the run this page exists to show.
 */
export function RunsSurface({ initialSearch = "" }: { initialSearch?: string }) {
  const { identity, capabilities } = useIdentity();
  const router = useRouter();
  const mayOpen = mayOpenRuns(identity, capabilities);
  // The all-runs list is for admins (STA-450); anyone else is sent to the benchmarks and reads no run.
  useEffect(() => {
    if (!mayOpen) router.replace("/benchmarks");
  }, [mayOpen, router]);
  if (!mayOpen) return null;

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Run activity"
        description="Track live execution, recover errored work, and re-enter completed trials without losing context."
        actions={<Chip tone="accent">live index</Chip>}
      />

      <div className="mx-auto max-w-[1440px]">
        {/* A retry or replacement link changes only `q` and Next keeps this page mounted,
            so React remounts the lists on the new key, taking the search and clearing Only mine. */}
        <RunsLists
          key={initialSearch}
          devUserId={identity.userId}
          title="all runs"
          initialSearch={initialSearch}
        />
      </div>
    </div>
  );
}
