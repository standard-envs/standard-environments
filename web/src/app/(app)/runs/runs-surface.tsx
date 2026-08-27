"use client";

import { Chip } from "@/components/ui/chip";
import { useIdentity } from "@/lib/identity";

import { RunsActivity } from "./runs-activity";
import { RunsTable } from "./runs-table";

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
export function RunsSurface() {
  const { identity } = useIdentity();

  return (
    <div className="h-full overflow-y-auto">
      <header className="sticky top-0 z-10 flex h-[37px] items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="section-label">runs</span>
        <Chip>SPEC §8.4d</Chip>
        <div className="flex-1" />
      </header>

      <p className="max-w-2xl px-3.5 pt-3 text-[13px] leading-relaxed text-muted">
        Every run you can see. Your own runs are always here, including the
        ones that errored. Everyone&apos;s runs are here for public tasks —
        benchmark and published ones — at any status; runs on private and
        unpublished tasks stay with the person testing them. Click a run to
        re-enter it: a live run of your own reopens in its workbench, a
        finished one opens its trial.
      </p>

      <RunsActivity devUserId={identity.userId} />
      <RunsTable devUserId={identity.userId} title="all runs" />
    </div>
  );
}
