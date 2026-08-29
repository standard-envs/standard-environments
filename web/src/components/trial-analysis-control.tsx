"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  fetchTrialAnalysis,
  startTrialAnalysis,
  type TrialAnalysis,
} from "@/data/trial-stream";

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
  const analysis = useQuery({
    queryKey: ["trial", trialId, "analysis", devUserId],
    queryFn: () => fetchTrialAnalysis(trialId, devUserId),
    refetchInterval: (query) => {
      const value = query.state.data as TrialAnalysis | null | undefined;
      return value?.status === "pending" || value?.status === "running" ? 1500 : false;
    },
  });
  const launch = useMutation({
    mutationFn: () => {
      if (!model) throw new Error("An explicit model is required to analyze this trial.");
      return startTrialAnalysis(trialId, devUserId, { agent, model });
    },
    onSuccess: (value) => {
      queryClient.setQueryData(
        ["trial", trialId, "analysis", devUserId],
        value,
      );
      setOpen(true);
    },
  });
  const value = analysis.data;
  const busy = launch.isPending || value?.status === "pending" || value?.status === "running";

  if (!model && !value) return null;

  return (
    <>
      <Button
        variant="ghost"
        disabled={busy}
        title={title}
        onClick={() => {
          if (value) setOpen(true);
          else launch.mutate();
        }}
      >
        {busy ? "Analyzing…" : value ? "View analysis" : "Analyze"}
      </Button>
      {launch.error ? (
        <span className="max-w-64 truncate font-mono text-[11px] text-err">
          {launch.error.message}
        </span>
      ) : null}
      {open && value ? (
        <div
          role="dialog"
          aria-label="Trial analysis"
          className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
        >
          <section className="max-h-[80vh] w-full max-w-2xl overflow-auto border border-border bg-panel p-5 shadow-xl">
            <div className="mb-4 flex items-center gap-3">
              <h2 className="text-[15px] font-semibold">Trial analysis</h2>
              <Chip>{value.status}</Chip>
              <div className="flex-1" />
              <Button variant="ghost" onClick={() => setOpen(false)}>
                Close
              </Button>
            </div>
            {value.error ? <p className="text-err">{value.error}</p> : null}
            {value.report ? (
              <AnalysisReport report={value.report} />
            ) : value.error ? null : (
              <p className="font-mono text-[12px] text-muted">
                Harbor is evaluating this retained trajectory against the analysis rubric.
              </p>
            )}
          </section>
        </div>
      ) : null}
    </>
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
