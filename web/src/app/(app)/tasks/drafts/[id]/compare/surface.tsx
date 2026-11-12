"use client";

import { useRouter } from "next/navigation";

import { HarborChecks } from "@/components/harbor-checks";
import { useForkComparison } from "@/data/hooks";
import { forkComparisonLayout } from "@/data/layouts";
import { useIdentity } from "@/lib/identity";
import { ModuleHost } from "@/modules/host";

export function ForkComparisonSurface({ draftId }: { draftId: string }) {
  const router = useRouter();
  const { identity, capabilities } = useIdentity();
  const comparison = useForkComparison(draftId, identity.userId);

  if (comparison.error) {
    return (
      <p role="alert" className="p-4 font-mono text-xs text-err">
        Comparison unavailable: {comparison.error.message}
      </p>
    );
  }
  if (comparison.isLoading) {
    return <p className="p-4 font-mono text-xs text-faint">loading comparison…</p>;
  }

  const revisionId = comparison.resources.forkComparison?.gateRun.revisionId;
  return (
    <div className="flex h-full min-h-0 flex-col">
      {revisionId ? (
        <div className="flex items-center gap-2 border-b border-border px-4 py-2">
          <span className="text-[12px] text-muted">The fork&apos;s current revision</span>
          <HarborChecks
            devUserId={identity.userId}
            subject={{ kind: "draft", id: draftId, revisionId }}
            canWrite={capabilities.canWrite}
          />
        </div>
      ) : null}
      <ModuleHost
        layout={forkComparisonLayout}
        slot="main"
        resources={comparison.resources}
        actions={{
          ...comparison.actions,
          "ui.openDraft": (id) => router.push(`/tasks/drafts/${id}`),
        }}
        capabilities={capabilities}
        className="min-h-0 flex-1"
      />
    </div>
  );
}
