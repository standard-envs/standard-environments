"use client";

import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { docsKeys, updateDocsFromRepo } from "@/data/docs-client";

/** Let an operator bring every checked-in guide up to its file. */
export function DocsRepoUpdate() {
  const client = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<{ error?: string; summary?: string }>({});
  /** Run the update and report what it changed. */
  async function update(publish: boolean) {
    setBusy(true);
    setOutcome({});
    try {
      const result = await updateDocsFromRepo(publish);
      setOutcome({ summary: `${result.created.length} created, ${result.updated.length} updated, ${result.unchanged.length} unchanged, ${result.published.length} published` });
      await client.invalidateQueries({ queryKey: docsKeys.all });
    } catch (error) {
      setOutcome({ error: error instanceof Error ? error.message : "The update failed." });
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  }
  return <div className="mt-3">
    {confirming ? <div className="space-y-2">
      <p className="text-muted">This replaces every guide&apos;s draft with the repo&apos;s copy. Earlier drafts stay in History.</p>
      <div className="flex flex-wrap gap-x-3 gap-y-1">
        <button type="button" disabled={busy} className="font-medium text-accent" onClick={/** Update drafts only. */ () => update(false)}>Update drafts</button>
        <button type="button" disabled={busy} className="font-medium text-accent" onClick={/** Update and publish every guide. */ () => update(true)}>Update and publish</button>
        <button type="button" disabled={busy} className="text-muted" onClick={/** Back out without changing anything. */ () => setConfirming(false)}>Cancel</button>
      </div>
    </div> : <button type="button" className="text-muted hover:text-accent" onClick={/** Ask before replacing drafts. */ () => setConfirming(true)}>Update from repo</button>}
    {outcome.summary && <p role="status" className="mt-2 text-muted">{outcome.summary}</p>}
    {outcome.error && <p role="alert" className="mt-2 text-err">{outcome.error}</p>}
  </div>;
}
