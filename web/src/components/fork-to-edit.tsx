"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button } from "@/components/ui/button";
import { openTaskDraft } from "@/data/authoring-client";
import { forkTasks } from "@/data/custom-benchmarks-client";
import { queryKeys } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { useMountedRef } from "@/lib/use-mounted";

/** Forks a task the caller cannot save (shared, collaborative or someone else's)
 *  into their own private copy, opens a draft on it and goes there (#908). */
export function ForkToEditButton({ taskId }: { taskId: string }) {
  const { identity, capabilities } = useIdentity();
  const queryClient = useQueryClient();
  const router = useRouter();
  const mounted = useMountedRef();
  // Each task's successful fork is kept, so retrying a failed draft open forks no
  // second copy, even after the button was reused for another task and back.
  const copies = useRef(new Map<string, string>());
  const [forkedFor, setForkedFor] = useState<string | null>(null);
  const fork = useMutation({
    /** Forks `forTask` unless a copy is kept for it, then opens a draft on the copy. */
    mutationFn: async (forTask: string) => {
      let copyId = copies.current.get(forTask);
      if (copyId === undefined) {
        const { forks } = await forkTasks([forTask], { kind: "none" });
        const made = forks[0];
        if (!made) throw new Error("The fork returned no task");
        copyId = made.id;
        copies.current.set(forTask, copyId);
      }
      setForkedFor(forTask);
      return openTaskDraft(copyId);
    },
    onSuccess: (draftId) => {
      void queryClient.invalidateQueries({ queryKey: ["tasks", identity.userId] });
      void queryClient.invalidateQueries({ queryKey: queryKeys.draftList(identity.userId) });
      if (mounted.current) router.push(`/tasks/drafts/${draftId}`);
    },
  });
  return (
    <>
      <Button
        variant="primary"
        disabled={!capabilities.canWrite || fork.isPending}
        title={
          capabilities.canWrite
            ? "Fork this task into your own private copy and edit that; edits not yet saved here stay behind"
            : "Read-only identity"
        }
        onClick={() => void fork.mutateAsync(taskId).catch(() => undefined)}
      >
        {fork.isPending ? "Forking…" : "Fork to edit"}
      </Button>
      {fork.error && fork.variables === taskId ? (
        <span role="alert" className="text-xs text-err">
          {forkedFor === taskId ? "Forked, but its draft did not open" : "Fork failed"}:{" "}
          <CreditRefusalText text={fork.error.message} />
        </span>
      ) : null}
    </>
  );
}
