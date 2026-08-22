"use client";

import { useRouter } from "next/navigation";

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

  return (
    <ModuleHost
      layout={forkComparisonLayout}
      slot="main"
      resources={comparison.resources}
      actions={{
        ...comparison.actions,
        "ui.openDraft": (id) => router.push(`/tasks/drafts/${id}`),
      }}
      capabilities={capabilities}
      className="h-full"
    />
  );
}
