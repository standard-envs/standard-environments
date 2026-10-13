"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";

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
  // A fork that succeeded is kept for its task, so retrying a failed draft open forks
  // no second copy, and a button reused for another task never opens the first copy.
  const copy = useRef<{ readonly taskId: string; readonly id: string } | null>(null);
  const [forked, setForked] = useState(false);
  const fork = useMutation({
    mutationFn: async () => {
      if (copy.current?.taskId !== taskId) {
        setForked(false);
        const { forks } = await forkTasks([taskId], { kind: "none" });
        const made = forks[0];
        if (!made) throw new Error("The fork returned no task");
        copy.current = { taskId, id: made.id };
        setForked(true);
      }
      return openTaskDraft(copy.current.id);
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
        onClick={() => void fork.mutateAsync().catch(() => undefined)}
      >
        {fork.isPending ? "Forking…" : "Fork to edit"}
      </Button>
      {fork.error ? (
        <span role="alert" className="text-xs text-err">
          {forked ? "Forked, but its draft did not open" : "Fork failed"}:{" "}
          {fork.error.message}
        </span>
      ) : null}
    </>
  );
}
