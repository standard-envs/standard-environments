"use client";

import { Button } from "@/components/ui/button";
import { useRecordGatewayCalls, useSaveRecordGatewayCalls } from "@/data/api-keys-hooks";
import { useIdentity } from "@/lib/identity";

/** The call-record switch under the API keys: on unless turned off; a change counts once the gateway has it. */
export function GatewayCallRecords() {
  const { identity } = useIdentity();
  const recording = useRecordGatewayCalls(identity.userId);
  const save = useSaveRecordGatewayCalls(identity.userId);
  const error = save.error ?? recording.error;

  return (
    <div className="mx-auto max-w-6xl px-4 pb-4">
      <section data-docs-target="settings-api-keys-call-records" tabIndex={-1} className="surface-card space-y-2 p-4">
        <h2 className="text-[12.5px] font-medium">Call records</h2>
        <p className="max-w-3xl text-[12px] leading-relaxed text-muted">
          Each model call your keys make through the gateway is kept with its full request and response, grouped by
          session. Turning this off stops recording once the gateway has the change; records already
          kept stay.
        </p>
        {recording.data === undefined ? (
          recording.isLoading ? <p className="text-[11.5px] text-faint">Loading…</p> : null
        ) : (
          <div className="flex flex-wrap items-center gap-3 text-[12px]">
            <span role="status" className={recording.data ? "text-ok" : "text-warn"}>
              {recording.data ? "Recording your gateway calls" : "Not recording your gateway calls"}
            </span>
            <Button size="sm" disabled={save.isPending} onClick={() => save.mutate(!recording.data)}>
              {recording.data ? "Stop recording" : "Start recording"}
            </Button>
          </div>
        )}
        {error ? <p role="alert" className="font-mono text-[11px] text-err">{error.message}</p> : null}
      </section>
    </div>
  );
}
