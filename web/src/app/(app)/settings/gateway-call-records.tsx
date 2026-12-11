"use client";

import { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { useGatewayCallDeletion, useRecordGatewayCalls, useRequestGatewayCallDeletion, useSaveRecordGatewayCalls } from "@/data/api-keys-hooks";
import { useIdentity } from "@/lib/identity";

/** Keep local confirmation and request state scoped to the current account. */
export function GatewayCallRecords() {
  const { identity } = useIdentity();
  return <GatewayCallRecordsPanel key={identity.userId} userId={identity.userId} />;
}

/** The caller's call-record switch and deletion action. */
function GatewayCallRecordsPanel({ userId }: { userId: string }) {
  const recording = useRecordGatewayCalls(userId);
  const save = useSaveRecordGatewayCalls(userId);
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
        <GatewayCallDeletion userId={userId} />
      </section>
    </div>
  );
}

/** A confirmed deletion follows the durable generation, not the HTTP request's lifetime. */
function GatewayCallDeletion({ userId }: { userId: string }) {
  const deletion = useGatewayCallDeletion(userId);
  const request = useRequestGatewayCallDeletion(userId);
  const [confirmGeneration, setConfirmGeneration] = useState<number | null | undefined>(undefined);
  const submitted = useRef(false);
  const pending = request.isPending || deletion.data?.pending === true;
  const disabled = !deletion.data || deletion.isError || pending;
  const confirming = !disabled && confirmGeneration !== undefined && confirmGeneration === deletion.data?.generation;
  const error = request.error ?? deletion.error;

  /** Submit once, even for a second click before the pending render. */
  async function confirm() {
    if (!confirming || submitted.current) return;
    submitted.current = true;
    setConfirmGeneration(undefined);
    try { await request.mutateAsync(); } catch { /* The mutation exposes its own error. */ }
    finally { submitted.current = false; }
  }

  return (
    <div className="space-y-2 border-t border-border pt-2" data-docs-target="settings-api-keys-call-records-deletion" tabIndex={-1}>
      <div className="flex flex-wrap items-center gap-3 text-[12px]">
        {request.isPending && <span role="status" className="text-warn">Requesting deletion…</span>}
        {!request.isPending && deletion.data?.pending && <span role="status" className="text-warn">Deleting saved call records…</span>}
        {!pending && deletion.data?.requested && <span role="status" className="text-ok">Deletion complete</span>}
        {!confirming ? (
          <Button size="sm" variant="danger" disabled={disabled} onClick={() => {
            request.reset();
            setConfirmGeneration(deletion.data?.generation);
          }}>Delete saved call records…</Button>
        ) : null}
      </div>
      {confirming ? (
        <div role="group" aria-label="Confirm deletion" className="flex flex-wrap items-center gap-2 text-[12px]">
          <span>Delete call records saved through this request? Recording stays as set above.</span>
          <Button size="sm" variant="danger" onClick={() => void confirm()}>Delete call records</Button>
          <Button size="sm" onClick={() => setConfirmGeneration(undefined)}>Cancel</Button>
        </div>
      ) : null}
      {error ? <p role="alert" className="font-mono text-[11px] text-err">{error.message}</p> : null}
    </div>
  );
}
