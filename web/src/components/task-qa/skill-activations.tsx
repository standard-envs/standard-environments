"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { qaRequest } from "@/data/task-qa-client";

/** Recover private defaults even after the originating evidence becomes unavailable. */
export function SkillActivations() {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const activations = useQuery({
    queryKey: ["skill-activations"],
    queryFn: ({ signal }) =>
      qaRequest<
        { target_key: string; refinement_id: string; compatible: boolean }[]
      >("/skill-activations", "GET", undefined, signal),
  });
  /** Compare-and-swap the pointer; reset never returns revoked source evidence. */
  async function reset(target_key: string, expected_active_id: string) {
    setBusy(true);
    setError("");
    try {
      await qaRequest("/skill-activations/reset", "POST", {
        target_key,
        expected_active_id,
      });
    } catch (cause) {
      setError(String(cause));
    } finally {
      await activations.refetch();
      setBusy(false);
    }
  }
  return (
    <section data-docs-target="settings-skill-revisions-reset" tabIndex={-1} className="rounded border border-border-soft p-4 text-sm">
      <h2 className="font-semibold">Your private skill revisions</h2>
      <p>
        Plugin revisions apply to your launches. Benchmark revisions are an
        explicit choice in the run launcher.
      </p>
      {activations.data?.length === 0 ? <p>No active revisions.</p> : null}
      {activations.data?.map((item) => (
        <div key={item.target_key} className="mt-2 flex items-center gap-3">
          <span>
            {item.target_key} · {item.refinement_id.slice(0, 8)}
            {item.compatible
              ? ""
              : " · plugin updated; shipped skill is in use. Prepare a new refinement."}
          </span>
          <button
            className="button-secondary"
            disabled={busy}
            onClick={() => void reset(item.target_key, item.refinement_id)}
          >
            Reset to shipped skill
          </button>
        </div>
      ))}
      {error || activations.error ? (
        <p role="alert" className="text-err">
          {error || activations.error?.message}
        </p>
      ) : null}
    </section>
  );
}
