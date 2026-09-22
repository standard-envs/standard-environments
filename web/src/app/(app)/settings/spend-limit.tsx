"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { useSpendLimit, useWriteSpendLimit } from "@/data/spend-limit-hooks";
import { useIdentity } from "@/lib/identity";

/** 461: the user's own cap on one run's gateway spend. Blank is no cap. */
export function SpendLimit() {
  const { identity } = useIdentity();
  const limit = useSpendLimit(identity.userId);
  const write = useWriteSpendLimit(identity.userId);
  // Null until the user types; the box then shows the saved number.
  const [edited, setEdited] = useState<string | null>(null);

  const current = limit.data?.maxSpendPerRunUsd ?? null;
  const draft = edited ?? current?.toString() ?? "";
  const parsed = draft.trim() === "" ? null : Number(draft);
  const valid = parsed === null || (Number.isFinite(parsed) && parsed > 0);
  const dirty = limit.data !== undefined && parsed !== current;

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        The most one run may spend through the platform gateway. Applies to
        runs you launch from now on. Leave it blank for no limit.
      </p>

      <section className="surface-card space-y-3 p-4">
        <h2 className="text-[12.5px] font-medium">Max spend per run</h2>
        <div className="flex flex-wrap items-end gap-4 text-[12px]">
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">USD</span>
            <input
              type="number"
              min="0"
              step="0.01"
              placeholder="no limit"
              disabled={limit.isLoading || write.isPending}
              value={draft}
              onChange={(event) => {
                write.reset();
                setEdited(event.target.value);
              }}
              className="input w-32"
            />
          </label>
          <Button
            variant="primary"
            disabled={!dirty || !valid || write.isPending}
            onClick={() => write.mutate(parsed, { onSuccess: () => setEdited(null) })}
          >
            {write.isPending ? "Saving…" : "Save"}
          </Button>
        </div>
        <p role="status" className="text-[11.5px] text-faint">
          {limit.isLoading
            ? "Loading…"
            : current === null
              ? "No limit set."
              : `Current limit: $${current}.`}
        </p>
      </section>

      {limit.error || write.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {(write.error ?? limit.error)?.message}
        </p>
      ) : null}
    </div>
  );
}
