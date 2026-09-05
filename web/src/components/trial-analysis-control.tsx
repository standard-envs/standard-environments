"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  fetchTrialAnalysis,
  fetchTrialAnalysisReadiness,
  startTrialAnalysis,
  type TrialAnalysis,
  type TrialAnalysisReadiness,
} from "@/data/trial-stream";

/** Repair copy per blocked reason (ticket 170): each names a different fix,
 *  never one generic "cannot analyze" message. */
const REPAIR_COPY: Record<string, string> = {
  no_credential: "Register a credential for this agent, then recheck.",
  credential_expired: "That credential is no longer usable. Re-register it, then recheck.",
  unsupported_route: "This route is not wired up yet. Choose a different credential, or wait for it to ship.",
  artifact_unavailable: "The retained trajectory is unavailable, so there is nothing to analyze.",
};

export function TrialAnalysisControl({
  trialId,
  devUserId,
  agent,
  model,
  title,
}: {
  trialId: string;
  devUserId: string;
  agent: string;
  model: string | null;
  title?: string;
}) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  // `null` means "no explicit pick yet" -- readiness's own preselection is
  // used until the user overrides it, with no effect needed to sync the two.
  const [pickedCredentialId, setPickedCredentialId] = useState<string | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  const analysis = useQuery({
    queryKey: ["trial", trialId, "analysis", devUserId],
    queryFn: () => fetchTrialAnalysis(trialId, devUserId),
    refetchInterval: (query) => {
      const value = query.state.data as TrialAnalysis | null | undefined;
      return value?.status === "pending" || value?.status === "running" ? 1500 : false;
    },
  });
  const value = analysis.data;

  const readiness = useQuery({
    queryKey: ["trial", trialId, "analysis-readiness", devUserId],
    queryFn: () => fetchTrialAnalysisReadiness(trialId, devUserId),
    enabled: open && !value,
  });
  // A pick absent from the refreshed options is stale, not a selection: a
  // revoked or removed credential must not stay chosen after a recheck.
  const pickedIsCurrent =
    pickedCredentialId !== null &&
    (readiness.data?.credentialOptions ?? []).some(
      (credential) => credential.id === pickedCredentialId,
    );
  const credentialId =
    (pickedIsCurrent ? pickedCredentialId : null) ??
    readiness.data?.preselectedCredentialId ??
    "";

  const launch = useMutation({
    mutationFn: () => {
      const target = readiness.data;
      if (!target) throw new Error("Analysis readiness has not loaded yet.");
      return startTrialAnalysis(trialId, devUserId, {
        agent: target.agent,
        model: target.model,
        credentialId: credentialId || undefined,
      });
    },
    onSuccess: (launched) => {
      queryClient.setQueryData(["trial", trialId, "analysis", devUserId], launched);
    },
  });

  const busy = launch.isPending || value?.status === "pending" || value?.status === "running";

  const openDialog = () => {
    launch.reset();
    setPickedCredentialId(null);
    setOpen(true);
  };
  const recheckReadiness = () => {
    setPickedCredentialId(null);
    readiness.refetch();
  };
  const closeDialog = () => {
    setOpen(false);
    launch.reset();
    triggerRef.current?.focus();
  };

  useEffect(() => {
    if (open) dialogRef.current?.focus();
  }, [open]);

  if (!model && !value) return null;

  return (
    <>
      <Button
        ref={triggerRef}
        variant="ghost"
        disabled={busy}
        title={title}
        data-agent={agent}
        onClick={openDialog}
      >
        {busy ? "Analyzing…" : value ? "View analysis" : "Analyze"}
      </Button>
      {open ? (
        <div
          role="dialog"
          aria-label="Trial analysis"
          aria-modal="true"
          className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.stopPropagation();
              closeDialog();
            }
          }}
        >
          <section
            ref={dialogRef}
            tabIndex={-1}
            className="max-h-[80vh] w-full max-w-2xl overflow-auto border border-border bg-panel p-5 shadow-xl outline-none"
          >
            <div className="mb-4 flex items-center gap-3">
              <h2 className="text-[15px] font-semibold">Trial analysis</h2>
              {value ? <Chip>{value.status}</Chip> : null}
              <div className="flex-1" />
              <Button variant="ghost" onClick={closeDialog}>
                Close
              </Button>
            </div>
            {value ? (
              <AnalysisResult value={value} />
            ) : (
              <AnalysisSetup
                readiness={readiness.data}
                loading={readiness.isLoading}
                loadError={readiness.isError ? readiness.error : null}
                onRetryReadiness={recheckReadiness}
                credentialId={credentialId}
                onPickCredential={setPickedCredentialId}
                onLaunch={() => launch.mutate()}
                launching={launch.isPending}
                launchError={launch.error}
              />
            )}
          </section>
        </div>
      ) : null}
    </>
  );
}

function AnalysisResult({ value }: { value: TrialAnalysis }) {
  return (
    <>
      {value.error ? (
        <p role="alert" className="whitespace-pre-wrap text-err">
          {value.error}
        </p>
      ) : null}
      {value.report ? (
        <AnalysisReport report={value.report} />
      ) : value.error ? null : (
        <p className="font-mono text-[12px] text-muted">
          Harbor is evaluating this retained trajectory against the analysis rubric.
        </p>
      )}
    </>
  );
}

function AnalysisSetup({
  readiness,
  loading,
  loadError,
  onRetryReadiness,
  credentialId,
  onPickCredential,
  onLaunch,
  launching,
  launchError,
}: {
  readiness: TrialAnalysisReadiness | undefined;
  loading: boolean;
  loadError: Error | null;
  onRetryReadiness: () => void;
  credentialId: string;
  onPickCredential: (id: string) => void;
  onLaunch: () => void;
  launching: boolean;
  launchError: Error | null;
}) {
  if (loading) {
    return <p className="font-mono text-[12px] text-muted">Checking analysis readiness…</p>;
  }
  if (loadError || !readiness) {
    return (
      <div className="space-y-3">
        <p role="alert" className="whitespace-pre-wrap text-err">
          {loadError?.message ?? "Analysis readiness could not be read."}
        </p>
        <Button variant="default" onClick={onRetryReadiness}>
          Recheck
        </Button>
      </div>
    );
  }
  if (!readiness.runnable) {
    return (
      <div className="space-y-3">
        <p role="alert" className="whitespace-pre-wrap text-err">
          {readiness.blockedReason}
        </p>
        <p className="text-[12.5px] text-muted">
          {(readiness.blockedCode && REPAIR_COPY[readiness.blockedCode]) ??
            "Resolve the blocker above, then recheck."}
        </p>
        <div className="flex gap-2">
          {readiness.blockedCode === "no_credential" ||
          readiness.blockedCode === "credential_expired" ? (
            <Link href="/settings">
              <Button variant="default">Manage credentials</Button>
            </Link>
          ) : null}
          <Button variant="ghost" onClick={onRetryReadiness}>
            Recheck
          </Button>
        </div>
      </div>
    );
  }

  const needsCredential = readiness.credentialOptions.length > 0;
  const canLaunch = launching ? false : !needsCredential || Boolean(credentialId);

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 font-mono text-[12px] text-muted">
        <dt>agent</dt>
        <dd>{readiness.agent}</dd>
        <dt>model</dt>
        <dd>{readiness.model}</dd>
      </dl>
      {needsCredential ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          credential
          <select
            className="input"
            value={credentialId}
            onChange={(event) => onPickCredential(event.target.value)}
          >
            {credentialId ? null : <option value="">choose a credential…</option>}
            {readiness.credentialOptions.map((credential) => (
              <option key={credential.id} value={credential.id}>
                {credential.label} ({credential.provider}
                {credential.isDefault ? ", default" : ""})
              </option>
            ))}
          </select>
        </label>
      ) : (
        <p className="text-[12px] text-muted">This agent needs no credential to analyze.</p>
      )}
      {!readiness.platformGatewayAvailable ? (
        <p className="text-[11px] text-faint">
          Platform gateway route: unavailable — {readiness.platformGatewayReason}
        </p>
      ) : null}
      {launchError ? (
        <p role="alert" className="whitespace-pre-wrap text-err">
          {launchError.message}
        </p>
      ) : null}
      <div className="flex gap-2">
        <Button variant="primary" disabled={!canLaunch} onClick={onLaunch}>
          {launching ? "Launching…" : "Launch analysis"}
        </Button>
        <Button variant="ghost" onClick={onRetryReadiness}>
          Recheck
        </Button>
      </div>
    </div>
  );
}

function AnalysisReport({ report }: { report: Record<string, unknown> }) {
  const summary = typeof report.summary === "string" ? report.summary : null;
  const checks =
    typeof report.checks === "object" && report.checks !== null
      ? Object.entries(report.checks as Record<string, unknown>)
      : [];
  return (
    <div className="space-y-4 text-[13px]">
      {summary ? <p className="leading-6">{summary}</p> : null}
      {checks.map(([name, raw]) => {
        const check =
          typeof raw === "object" && raw !== null
            ? (raw as Record<string, unknown>)
            : {};
        return (
          <div key={name} className="border-t border-border-soft pt-3">
            <div className="flex gap-2 font-mono text-[12px]">
              <strong>{name.replaceAll("_", " ")}</strong>
              {typeof check.outcome === "string" ? <Chip>{check.outcome}</Chip> : null}
            </div>
            {typeof check.explanation === "string" ? (
              <p className="mt-2 leading-5 text-muted">{check.explanation}</p>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
