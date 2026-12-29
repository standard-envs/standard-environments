"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button } from "@/components/ui/button";
import { isCreditRefusal } from "@/lib/credit-refusal";
import { isPlainLeftClick, saveBlob } from "@/lib/download";
import { displayModelName } from "@/lib/self-hosted";
import { Markdown } from "@/components/ui/markdown";
import {
  fetchTrialAnalysis,
  fetchTrialAnalysisReadiness,
  startTrialAnalysis,
  fetchTrialAnalysisHistory,
  fetchTrialAnalysisAttempt,
  fetchTrialAnalysisReport,
  TrialAnalysisRefusedError,
  trialAnalysisReportUrl,
  type TrialAnalysis,
} from "@/data/trial-stream";

/** One-click Harbor analysis with an inline, persistent attempt history. */
export function TrialAnalysisControl({
  trialId,
  devUserId,
  agent,
  title,
  panelTargetId,
  revealLinkedReport,
  shown,
  onShow,
  analysisRunning,
}: {
  trialId: string;
  devUserId: string;
  agent: string;
  model: string | null;
  title?: string;
  panelTargetId?: string;
  revealLinkedReport?: boolean;
  /** False hides this panel while a sibling control sharing the target shows its own. */
  shown?: boolean;
  /** Called when this control opens its panel, so the owner can hide the others. */
  onShow?: () => void;
  /** A run list's answer: an attempt is pending or running. Without one the control reads at once. */
  analysisRunning?: boolean;
}) {
  const cache = useQueryClient();
  const search = useSyncExternalStore(
    subscribeLocation,
    readLocation,
    emptyLocation,
  );
  const params = new URLSearchParams(search);
  const restoredId =
    params.get("analysisTrial") === trialId ? params.get("analysis") : null;
  const [expanded, setOpen] = useState<boolean | null>(null);
  const open = (expanded ?? Boolean(restoredId)) && shown !== false;
  const [historyOpen, setHistoryOpen] = useState(false);
  const [pickedId, setSelectedId] = useState<string | null | undefined>(
    undefined,
  );
  const selectedId = pickedId === undefined ? restoredId : pickedId;
  const [offset, setOffset] = useState(0);
  const [credentialId, setCredentialId] = useState("");
  const [analysisModel, setAnalysisModel] = useState("");
  const panelRef = useRef<HTMLElement>(null);
  const panelTarget = useSyncExternalStore(
    subscribeLocation,
    () => (panelTargetId ? document.getElementById(panelTargetId) : null),
    () => null,
  );
  const key = ["trial", trialId, "analysis", devUserId];
  const latest = useQuery({
    queryKey: key,
    queryFn: () => fetchTrialAnalysis(trialId),
    // A trial listed as idle is read once opened; an attempt read as running stays followed.
    // Review (STA-1495), accepted: an idle row subscribes to nothing, so one started elsewhere
    // after the list loaded leaves it reading "Analyze", and that click returns it.
    enabled: (query) => analysisRunning !== false || expanded !== null || Boolean(restoredId) || active(query.state.data),
  });
  // The list's answer labels the button until the read lands; a refused read reads "Analyze".
  const running = latest.data === undefined ? analysisRunning === true && !latest.isError : active(latest.data);
  const selected = useQuery({
    queryKey: [...key, selectedId],
    queryFn: () => fetchTrialAnalysisAttempt(trialId, selectedId!),
    enabled: Boolean(selectedId),
  });
  // A running analysis's row writes notify its trial, and its status is its job's: both
  // re-read every query under `key` (the latest, the picked attempt and the history).
  const watching = [latest.data, selected.data].filter(active);
  useLiveSubjects([watching.length > 0 && liveSubject.trial(trialId),
    ...watching.map((analysis) => liveSubject.job(analysis?.jobId))], key);
  const value = selectedId ? selected.data : latest.data;
  const history = useQuery({
    queryKey: [...key, "history", offset],
    queryFn: () => fetchTrialAnalysisHistory(trialId, offset),
    enabled: historyOpen,
  });
  const canReadReport = Boolean(value?.reportAvailable || value?.report);
  const report = useQuery({
    queryKey: [...key, "report", value?.jobId],
    queryFn: () => fetchTrialAnalysisReport(trialId, value!.jobId),
    enabled: open && canReadReport,
  });
  const reportReady = selected.isError || (Boolean(value) && (!canReadReport || !report.isPending));
  useEffect(() => {
    if (revealLinkedReport && panelTarget && open && restoredId && pickedId === undefined && reportReady) {
      panelRef.current?.scrollIntoView({ block: "start" });
    }
  }, [open, panelTarget, pickedId, reportReady, restoredId, revealLinkedReport]);
  const readiness = useQuery({
    queryKey: [...key, "readiness"],
    queryFn: () => fetchTrialAnalysisReadiness(trialId),
    enabled: false,
  });
  const credentialOptions = readiness.data?.credentialOptions ?? [];
  const selectedCredentialId = [credentialId, readiness.data?.preselectedCredentialId]
    .find((id) => id && credentialOptions.some((option) => option.id === id));
  const launch = useMutation({
    mutationFn: () =>
      startTrialAnalysis(trialId, {
        ...(selectedCredentialId ? { credentialId: selectedCredentialId } : {}),
        ...(analysisModel ? { model: analysisModel } : {}),
      }),
    onSuccess: async (result) => {
      // A click can start the latest read beside the launch; its older answer must not replace this.
      await cache.cancelQueries({ queryKey: key, exact: true });
      cache.setQueryData(key, result);
      cache.invalidateQueries({ queryKey: [...key, "history"] });
      select(result.jobId);
    },
    onError: () => {
      readiness.refetch();
    },
  });

  /** Keep terminal history current after the latest job finishes. */
  useEffect(() => {
    if (latest.data && !active(latest.data))
      cache.invalidateQueries({
        queryKey: ["trial", trialId, "analysis", devUserId, "history"],
      });
  }, [latest.data, cache, trialId, devUserId]);

  /** Open the panel and tell the owner, which hides any sibling's panel. */
  function show() {
    setOpen(true);
    onShow?.();
  }

  /** Select one retained attempt and give it a reloadable URL. */
  function select(id: string) {
    setSelectedId(id);
    show();
    const url = new URL(window.location.href);
    url.searchParams.set("analysisTrial", trialId);
    url.searchParams.set("analysis", id);
    window.history.replaceState(null, "", url);
  }

  /** Reuse active work; every terminal attempt permits a new launch. */
  function analyze() {
    show();
    if (active(latest.data)) {
      select(latest.data!.jobId);
      return;
    }
    setSelectedId(null);
    launch.mutate();
  }

  // Another credential cannot pay for a spent balance, so that refusal offers only its own link.
  const creditSpent = launch.error instanceof TrialAnalysisRefusedError &&
    launch.error.status === 402 && isCreditRefusal(launch.error.message);
  const panel = open ? (
    <section
      ref={panelRef}
      aria-label="Harbor analysis"
      className="w-full min-w-0 border-y border-border bg-panel p-4 text-left text-[13px]"
    >
      <div className="flex items-center gap-3">
        <strong>Harbor analysis</strong>
        <div className="flex-1" />
        <Button variant="ghost" onClick={() => setOpen(false)}>
          Close
        </Button>
      </div>
      {launch.isPending ? <p role="status">Starting analysis…</p> : null}
      {launch.error ? (
        <div className="space-y-2">
          <p role="alert"><CreditRefusalText text={launch.error.message} /></p>
          {!creditSpent && readiness.data?.credentialOptions.length ? (
            <label>
              Credential
              <select
                className="input"
                aria-label="Credential"
                value={selectedCredentialId ?? ""}
                onChange={(event) => setCredentialId(event.target.value)}
              >
                <option value="">Choose a credential</option>
                {readiness.data.credentialOptions.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.label}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {readiness.data?.blockedCode === "model_unknown" ? <label>Model<input className="input" value={analysisModel} onChange={(event) => setAnalysisModel(event.target.value)} /></label> : null}
          {creditSpent ? null : <Link href="/settings">Manage credentials</Link>}
          <Button onClick={analyze} disabled={launch.isPending}>
            Retry analysis
          </Button>
        </div>
      ) : null}
      {value && !launch.isPending ? (
        <div className="space-y-3">
          <p>
            {value.status} ·{" "}
            {value.createdAt
              ? new Date(value.createdAt).toLocaleString()
              : "Time unavailable"}{" "}
            · {value.agent} · {displayModelName(value.model)}
          </p>
          {active(value) ? (
            <p role="status">Harbor is analyzing the retained trajectory…</p>
          ) : null}
          {value.error ? (
            <p role="alert" className="whitespace-pre-wrap">
              {value.error}
            </p>
          ) : null}
          {report.data ? (
            <>
              <a
                href={trialAnalysisReportUrl(trialId, value.jobId)}
                download
                onClick={(event) => {
                  if (!isPlainLeftClick(event) || !report.data) return;
                  event.preventDefault();
                  saveBlob(
                    `trial-${trialId}-analysis-${value.jobId}.md`,
                    new Blob([report.data], { type: "text/markdown;charset=utf-8" }),
                  );
                }}
              >
                Download Markdown
              </a>
              <Markdown images={false}>{report.data}</Markdown>
            </>
          ) : null}
          {report.error ? <p role="alert" className="text-err"><CreditRefusalText text={report.error.message} /></p> : null}
        </div>
      ) : null}
      {latest.error || selected.error ? (
        <p role="alert">{(latest.error || selected.error)?.message}</p>
      ) : null}
      {historyOpen ? (
        <div className="mt-4 border-t border-border pt-3">
          <h3>Analysis history</h3>
          {history.isLoading ? <p>Loading history…</p> : null}
          {history.error ? <p role="alert">{history.error.message}</p> : null}
          {history.data?.items.length === 0 ? (
            <p>No analysis runs yet.</p>
          ) : null}
          <ul>
            {history.data?.items.map((item) => (
              <li key={item.jobId}>
                <button
                  className="py-2 text-left underline"
                  onClick={() => select(item.jobId)}
                >
                  {item.createdAt
                    ? new Date(item.createdAt).toLocaleString()
                    : "Time unavailable"}{" "}
                  · {item.status} · {item.agent} · {displayModelName(item.model)}
                </button>
              </li>
            ))}
          </ul>
          {offset > 0 ? (
            <Button onClick={() => setOffset(Math.max(0, offset - 20))}>
              Newer
            </Button>
          ) : null}
          {history.data &&
          offset + history.data.items.length < history.data.total ? (
            <Button onClick={() => setOffset(offset + 20)}>Older</Button>
          ) : null}
        </div>
      ) : null}
    </section>
  ) : null;
  return (
    <>
      <div className="flex flex-col items-center">
        <Button
          variant="ghost"
          title={title}
          data-agent={agent}
          disabled={launch.isPending}
          onClick={analyze}
        >
          {running ? "Analyzing…" : "Analyze"}
        </Button>
        <button
          className="text-[11px] text-muted underline"
          onClick={() => {
            show();
            setHistoryOpen(true);
          }}
        >
          History{history.data ? ` (${history.data.total})` : ""}
        </button>
      </div>
      {panelTarget ? createPortal(panel, panelTarget) : panel}
    </>
  );
}

/** Pending and running jobs remain one active operation. */
function active(value: TrialAnalysis | null | undefined): boolean {
  return value?.status === "pending" || value?.status === "running";
}

/** Observe navigation for report links restored without a full page load. */
function subscribeLocation(listener: () => void) {
  window.addEventListener("popstate", listener);
  return () => window.removeEventListener("popstate", listener);
}
/** Read the browser query for a selected report. */
function readLocation() {
  return window.location.search;
}
/** Keep server rendering independent of browser state. */
function emptyLocation() {
  return "";
}
