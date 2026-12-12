"use client";

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { type CustomBenchmark, fetchBenchmarkShares, fetchShareCandidates, putBenchmarkShare, removeBenchmarkShare } from "@/data/custom-benchmarks-client";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import { SITE_NAME } from "@/lib/site";

/** Whether this caller is offered Share: an owner or operator, until the benchmark is
    published and every signed-in account already reads it. */
export function canShareBenchmark(benchmark: CustomBenchmark, userId: string, isAdmin: boolean): boolean {
  return benchmark.visibility !== "public" && (benchmark.canShare ?? (isAdmin || benchmark.ownerId === userId));
}

/** Manage named recipients without changing their application role; the email field
    suggests accounts in the caller's shared organization and takes any exact email. */
export function BenchmarkSharing({ benchmarkId, userId, onClose }: {
  benchmarkId: string; userId: string; onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const key = ["benchmark-shares", userId, benchmarkId];
  const recipients = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchBenchmarkShares(benchmarkId, signal) });
  const candidatesKey = ["benchmark-share-candidates", userId, benchmarkId];
  const candidates = useQuery({ queryKey: candidatesKey, queryFn: ({ signal }) => fetchShareCandidates(benchmarkId, signal) });
  const candidatesList = useId();
  const [email, setEmail] = useState("");
  const [canEdit, setCanEdit] = useState(false);
  const dialog = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  useRestoreFocus();
  useEffect(() => { input.current?.focus(); }, []);
  const change = useMutation({
    mutationFn: async (action: { email: string; canEdit: boolean } | { userId: string }) => {
      if ("userId" in action) await removeBenchmarkShare(benchmarkId, action.userId);
      else await putBenchmarkShare(benchmarkId, action.email, action.canEdit);
    },
    onSuccess: async () => {
      setEmail("");
      await Promise.all([key, candidatesKey].map((queryKey) => queryClient.invalidateQueries({ queryKey })));
    },
  });

  /** Submit only the email and selected permission shown in the form. */
  function submit(event: FormEvent) {
    event.preventDefault();
    change.mutate({ email: email.trim(), canEdit });
  }

  return (
    <div role="dialog" aria-modal="true" aria-labelledby="benchmark-sharing-title" className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
      onKeyDown={(event) => { trapTab(event, dialog.current); if (event.key === "Escape") onClose(); }}>
      <div ref={dialog} className="surface-card w-full max-w-lg space-y-4 p-5">
        <h2 id="benchmark-sharing-title" className="text-base font-medium">Share benchmark</h2>
        <p className="text-sm text-muted">Share its tasks, prompts and evaluation results with an existing {SITE_NAME} account. Edit also allows changes to the benchmark and tasks. Owner-only results stay private.</p>
        <form onSubmit={submit} className="flex flex-wrap items-end gap-2">
          <label className="grid grow gap-1 text-sm">Account email
            <input ref={input} className="input" type="email" required autoComplete="off" list={candidatesList} value={email} onChange={(event) => setEmail(event.target.value)} disabled={change.isPending} />
            <datalist id={candidatesList}>
              {candidates.data?.map((person) => (
                <option key={person.user_id} value={person.email} label={person.display_name ?? undefined} />
              ))}
            </datalist>
          </label>
          <label className="grid gap-1 text-sm">Access
            <select className="input" value={canEdit ? "edit" : "view"} onChange={(event) => setCanEdit(event.target.value === "edit")} disabled={change.isPending}>
              <option value="view">View</option><option value="edit">Edit</option>
            </select>
          </label>
          <Button type="submit" disabled={change.isPending || !email.trim()}>Share</Button>
        </form>
        <p className="text-xs text-muted">The recipient must sign in once before you can share. Sharing does not grant access to your provider credentials.</p>
        {recipients.isLoading ? <p role="status">Loading access…</p> : null}
        {recipients.data?.length === 0 ? <p className="text-sm text-muted">Only existing owner and operator access.</p> : null}
        <ul className="divide-y divide-border">
          {recipients.data?.map((person) => (
            <li key={person.user_id} className="flex flex-wrap items-center gap-2 py-2 text-sm">
              <span className="grow">{person.display_name || person.email || "Unnamed account"}{person.display_name && person.email ? <span className="block text-xs text-muted">{person.email}</span> : null}</span>
              <select aria-label={`Access for ${person.email || person.display_name}`} className="input" value={person.can_edit ? "edit" : "view"} disabled={change.isPending || !person.email}
                onChange={(event) => { if (person.email) change.mutate({ email: person.email, canEdit: event.target.value === "edit" }); }}>
                <option value="view">View</option><option value="edit">Edit</option>
              </select>
              <Button size="sm" variant="ghost" disabled={change.isPending} onClick={() => change.mutate({ userId: person.user_id })}>Remove</Button>
            </li>
          ))}
        </ul>
        {change.error || recipients.error ? <p role="alert" className="text-sm text-err">{(change.error ?? recipients.error)?.message}</p> : null}
        {candidates.error ? <p role="alert" className="text-sm text-err">Could not load account suggestions: {candidates.error.message}</p> : null}
        {change.isSuccess ? <p role="status" className="text-sm text-muted">Access updated.</p> : null}
        <div className="flex justify-end"><Button variant="ghost" onClick={onClose}>Done</Button></div>
      </div>
    </div>
  );
}
