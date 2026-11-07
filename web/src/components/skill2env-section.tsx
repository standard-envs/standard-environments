"use client";

import { TERMINAL_JOB_STATUSES } from "@/lib/job-status";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";

import { fetchCredentials, fetchJudgeCatalog } from "@/data/client";
import { queryKeys } from "@/data/hooks";
import {
  cancelSkillGeneration,
  fetchSkill2EnvConfig,
  fetchSkillGenerations,
  fetchSkillHub,
  generateSkill,
  previewSkillSource,
  Skill2EnvRequestError,
  type GenerationSubmission,
  type SkillCandidate,
  type SkillGeneration,
  type SkillSource,
} from "@/data/skill2env-client";

import { Skill2EnvTaskActions } from "./skill2env-task-actions";


/** Restores a secret-free retry envelope when session storage is available. */
function storedSubmission(userId: string): GenerationSubmission | null {
  if (typeof window === "undefined") return null;
  try {
    return JSON.parse(
      sessionStorage.getItem(`skill2env:${userId}`) ?? "null",
    ) as GenerationSubmission | null;
  } catch {
    return null;
  }
}

/** Attempts persistence while keeping the current form's retry envelope authoritative. */
function persistSubmission(userId: string, request: GenerationSubmission | null) {
  try {
    if (request) {
      sessionStorage.setItem(`skill2env:${userId}`, JSON.stringify(request));
    } else {
      sessionStorage.removeItem(`skill2env:${userId}`);
    }
  } catch {
    // Blocked storage must not interrupt submission or its cleanup.
  }
}

/** Opens the conversion workflow from a tile and preserves its state while collapsed. */
export function Skill2EnvSection({
  userId,
  canWrite,
}: {
  userId: string;
  canWrite: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const [opened, setOpened] = useState(false);
  const panelId = useId();
  return (
    <section data-docs-target="tasks-skill2env" tabIndex={-1} aria-label="Skill2Env" className="surface-card mb-4 overflow-hidden">
      <div className="bg-elev/65">
        <button
          type="button"
          aria-label={expanded ? "Close Skill2Env" : "Open Skill2Env"}
          aria-expanded={expanded}
          aria-controls={panelId}
          className="flex w-full items-center justify-between gap-4 px-4 py-3 text-left transition-colors hover:bg-elev focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-primary"
          onClick={() => {
            setOpened(true);
            setExpanded(!expanded);
          }}
        >
          <span>
            <span className="section-label block">Skill2Env</span>
            <span className="mt-1 block text-[12px] text-muted">
              Turn an external Agent Skill into private Harbor tasks in your
              portfolio.
            </span>
          </span>
          <span className="shrink-0 text-[12px] text-muted">
            {expanded ? "Close" : "Open tool"}{" "}
            <span aria-hidden="true">{expanded ? "−" : "→"}</span>
          </span>
        </button>
        <p className="px-4 pb-3 text-[11px] text-faint">
          Based on{" "}
          <a
            className="underline"
            href="https://github.com/NVlabs/Skill2Env"
            target="_blank"
            rel="noreferrer"
          >
            Skill2Env by NVIDIA Research
          </a>
          {" · "}
          <a
            className="underline"
            href="https://www.alphaxiv.org/abs/2609.reinforcing-agents-collective-skills"
            target="_blank"
            rel="noreferrer"
          >
            Research paper
          </a>
        </p>
      </div>
      <div id={panelId} hidden={!expanded} className="border-t border-border-soft">
        {opened ? <Skill2EnvWorkflow userId={userId} canWrite={canWrite} /> : null}
      </div>
    </section>
  );
}

/** Converts one selected skill and resumes durable server jobs when the owner returns. */
function Skill2EnvWorkflow({
  userId,
  canWrite,
}: {
  userId: string;
  canWrite: boolean;
}) {
  const client = useQueryClient();
  const config = useQuery({
    queryKey: ["skill2env", "config", userId],
    queryFn: ({ signal }) => fetchSkill2EnvConfig(signal),
  });
  const enabled = config.data?.enabled === true;
  const generationsKey = ["skill2env", "generations", userId];
  const generations = useInfiniteQuery({
    queryKey: generationsKey,
    queryFn: ({ pageParam, signal }) => fetchSkillGenerations(pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: (page) =>
      page.items.length && page.offset + page.items.length < page.total
        ? page.offset + page.items.length
        : undefined,
    enabled,
  });
  // A generation's stage moves under its owner's subject and its status under its job's.
  const working = generations.data?.pages.flatMap((page) =>
    page.items.filter((item) => !TERMINAL_JOB_STATUSES.has(item.status))) ?? [];
  useLiveSubjects([working.length > 0 && liveSubject.skill2env(userId),
    ...working.map((item) => liveSubject.job(item.job_id))], generationsKey);
  const importedTaskIds = useRef(new Set<string>());
  useEffect(() => {
    const ids =
      generations.data?.pages.flatMap((page) =>
        page.items.flatMap((generation) =>
          generation.candidates.flatMap((candidate) =>
            candidate.task_id ? [candidate.task_id] : [],
          ),
        ),
      ) ?? [];
    if (ids.some((id) => !importedTaskIds.current.has(id))) {
      ids.forEach((id) => importedTaskIds.current.add(id));
      void client.invalidateQueries({ queryKey: ["tasks", userId] });
    }
  }, [client, generations.data, userId]);
  const credentials = useQuery({
    queryKey: queryKeys.credentials(userId),
    queryFn: ({ signal }) => fetchCredentials(signal),
    enabled: enabled && canWrite,
  });
  const [credentialChoice, setCredentialChoice] = useState("");
  const codexCredentials =
    credentials.data?.filter(
      (item) =>
        item.provider === "openai" && item.kind === "oauth_subscription",
    ) ?? [];
  const credentialId =
    credentialChoice ||
    codexCredentials.find((item) => item.usable && item.isDefault)?.id ||
    "";
  const credential = codexCredentials.find((item) => item.id === credentialId);
  const modelsKey = ["skill2env", "models", userId, credentialId];
  const models = useQuery({
    queryKey: modelsKey,
    queryFn: ({ signal }) => fetchJudgeCatalog(signal, credentialId),
    enabled: enabled && !!credential?.usable,
  });
  // A sign-in still listing re-reads when the main VM stores its models.
  const listing = models.data?.some((source) => source.id === "codex" && source.reason === "listing") ?? false;
  useLiveSubjects([listing && liveSubject.listings(userId)], modelsKey);
  const codexCatalog = models.data?.find((source) => source.id === "codex");
  const defaultModel = config.data?.default_model ?? "";
  const defaultEffort = config.data?.default_effort ?? "";
  const uploadLimit = config.data?.max_upload_bytes ?? 0;
  const uploadLimitMiB = uploadLimit / (1024 * 1024);
  const [modelChoice, setModel] = useState("");
  const [effortChoice, setEffort] = useState("");
  const model = modelChoice || defaultModel;
  const modelEntry = codexCatalog?.models.find((item) => item.slug === model);
  const configuredEfforts = config.data?.reasoning_efforts ?? [];
  const acceptedEfforts = modelEntry
    ? (modelEntry.efforts.length ? modelEntry.efforts : configuredEfforts).filter(
        (item) => configuredEfforts.includes(item),
      )
    : [];
  const effort = acceptedEfforts.includes(effortChoice)
    ? effortChoice
    : acceptedEfforts.includes(defaultEffort)
      ? defaultEffort
      : acceptedEfforts[0] ?? defaultEffort;
  const availableModel =
    codexCatalog?.state === "live" &&
    !!modelEntry &&
    acceptedEfforts.includes(effort);
  const [sourceKind, setSourceKind] = useState<
    "skillhub" | "github" | "upload"
  >("skillhub");
  const [search, setSearch] = useState("");
  const [hubOffset, setHubOffset] = useState(0);
  const hub = useQuery({
    queryKey: ["skill2env", "hub", userId, search, hubOffset],
    queryFn: ({ signal }) => fetchSkillHub(search, hubOffset, signal),
    enabled: enabled && sourceKind === "skillhub",
  });
  const [url, setUrl] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [sources, setSources] = useState<SkillSource[]>([]);
  const [sourceId, setSourceId] = useState("");
  const selectedSource = sources.find(
    (source) => source.source_id === sourceId,
  );
  const [cap, setCap] = useState("");
  const [projectUrl, setProjectUrl] = useState("");
  const [projectCommit, setProjectCommit] = useState("");
  const [comparisonCommit, setComparisonCommit] = useState("");
  const [assignment, setAssignment] = useState("");
  const [previewing, setPreviewing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const submitLock = useRef(false);
  const [pending, setPending] = useState<GenerationSubmission | null>(() =>
    storedSubmission(userId),
  );
  const [error, setError] = useState<string | null>(null);
  const active =
    generations.data?.pages.some((page) =>
      page.items.some((generation) => !TERMINAL_JOB_STATUSES.has(generation.status)),
    ) ??
    false;
  const locked = submitting || pending !== null;

  /** Refreshes imported tasks and generations without interrupting an active conversion. */
  async function refresh() {
    await client.invalidateQueries({
      queryKey: ["skill2env", "generations", userId],
    });
    await client.invalidateQueries({ queryKey: ["tasks"] });
  }

  /** Resolves one intake into previews and asks for an explicit selection when it contains several skills. */
  async function preview(value?: string) {
    if (previewing || locked) return;
    setPreviewing(true);
    setError(null);
    setSources([]);
    setSourceId("");
    try {
      const result = await previewSkillSource(
        sourceKind === "upload"
          ? { kind: "upload", file: file! }
          : { kind: sourceKind, value: value ?? url },
      );
      setSources(result);
      if (result.length === 1) setSourceId(result[0].source_id);
    } catch (failure) {
      setError(
        failure instanceof Error
          ? failure.message
          : "Could not preview this skill.",
      );
    } finally {
      setPreviewing(false);
    }
  }

  /** Reuses uncertain requests in memory and across navigation when storage is available. */
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (
      submitLock.current ||
      (!pending &&
        (!selectedSource || !credential?.usable || !availableModel || active))
    )
      return;
    const request = pending ?? {
      source_id: sourceId,
      credential_id: credentialId,
      model,
      reasoning_effort: effort,
      max_tasks_per_skill: cap ? Number(cap) : null,
      idempotency_key: crypto.randomUUID(),
      ...(projectUrl.trim() ? {
        project: {
          repository_url: projectUrl.trim(),
          commit: projectCommit.trim(),
          comparison_commit: comparisonCommit.trim() || null,
        },
        assignment: assignment.trim(),
      } : {}),
    };
    submitLock.current = true;
    setSubmitting(true);
    setError(null);
    setPending(request);
    try {
      persistSubmission(userId, request);
      await generateSkill(request);
      persistSubmission(userId, null);
      setPending(null);
      await refresh();
    } catch (failure) {
      const refused =
        failure instanceof Skill2EnvRequestError &&
        failure.status >= 400 &&
        failure.status < 500;
      if (refused) {
        persistSubmission(userId, null);
        setPending(null);
      }
      setError(
        `${failure instanceof Error ? failure.message : "Generation request failed."}${refused ? "" : " The server may have accepted it. Retry safely with the same request."}`,
      );
      await refresh();
    } finally {
      submitLock.current = false;
      setSubmitting(false);
    }
  }

  return (
      <div className="grid gap-4 p-4">
        {config.isPending ? (
          <p className="text-[12px] text-faint">
            Checking Skill2Env availability…
          </p>
        ) : config.error ? (
          <p role="alert" className="text-[12px] text-danger">
            Could not check Skill2Env availability.{" "}
            <button className="underline" onClick={() => void config.refetch()}>
              Retry
            </button>
          </p>
        ) : !enabled ? (
          <p className="text-[12px] text-muted">
            Skill2Env conversion is not enabled on this deployment yet.
          </p>
        ) : null}
        {enabled && canWrite ? (
          <form className="grid gap-3" onSubmit={submit}>
            <fieldset disabled={locked || previewing} className="grid gap-3">
              <label className="grid gap-1 text-[12px]">
                Skill source
                <select
                  className="input"
                  value={sourceKind}
                  onChange={(event) => {
                    setSourceKind(event.target.value as typeof sourceKind);
                    setFile(null);
                    setSources([]);
                    setSourceId("");
                    setError(null);
                  }}
                >
                  <option value="skillhub">SkillHub collection</option>
                  <option value="github">Public GitHub folder</option>
                  <option value="upload">ZIP upload</option>
                </select>
              </label>
              {sourceKind === "skillhub" ? (
                <div className="grid gap-2">
                  <label className="grid gap-1 text-[12px]">
                    Search SkillHub
                    <input
                      className="input"
                      value={search}
                      onChange={(event) => {
                        setSearch(event.target.value);
                        setHubOffset(0);
                      }}
                      placeholder="Skill name or source repository"
                    />
                  </label>
                  <p className="text-[11px] text-faint">
                    Search NVIDIA’s SkillHub collection on GitHub. Only your
                    selected skill is downloaded. Licenses vary by source.
                  </p>
                  {hub.isPending ? (
                    <p className="text-[12px]">Loading SkillHub…</p>
                  ) : hub.error ? (
                    <p role="alert" className="text-[12px] text-danger">
                      Could not load SkillHub.{" "}
                      <button
                        type="button"
                        className="underline"
                        onClick={() => void hub.refetch()}
                      >
                        Retry catalog
                      </button>
                    </p>
                  ) : (
                    <>
                      <ul className="grid max-h-64 gap-2 overflow-y-auto sm:grid-cols-2">
                        {hub.data?.items.map((item) => (
                          <li
                            key={item.path}
                            className="rounded-lg border border-border-soft p-3"
                          >
                            <button
                              type="button"
                              className="text-left font-medium text-[12px] underline"
                              onClick={() => void preview(item.path)}
                            >
                              {item.name}
                            </button>
                            <p className="text-[11px] text-muted">
                              {item.description}
                            </p>
                            <p className="text-[10px] text-faint">
                              {item.license}
                              {item.source_url ? (
                                <>
                                  {" "}
                                  ·{" "}
                                  <a
                                    href={item.source_url}
                                    className="underline"
                                    target="_blank"
                                    rel="noreferrer"
                                  >
                                    Source and license
                                  </a>
                                </>
                              ) : null}
                            </p>
                          </li>
                        ))}
                      </ul>
                      {hub.data?.items.length === 0 ? (
                        <p className="text-[12px] text-faint">
                          No matching skills.
                        </p>
                      ) : null}
                      <div className="flex gap-2">
                        <button
                          type="button"
                          className="button-secondary"
                          disabled={hubOffset === 0}
                          onClick={() =>
                            setHubOffset(Math.max(0, hubOffset - 20))
                          }
                        >
                          Previous skills
                        </button>
                        <button
                          type="button"
                          className="button-secondary"
                          disabled={
                            hubOffset + (hub.data?.items.length ?? 0) >=
                            (hub.data?.total ?? 0)
                          }
                          onClick={() => setHubOffset(hubOffset + 20)}
                        >
                          Next skills
                        </button>
                      </div>
                    </>
                  )}
                </div>
              ) : sourceKind === "github" ? (
                <label className="grid gap-1 text-[12px]">
                  Public GitHub skill-folder URL
                  <input
                    className="input"
                    type="url"
                    value={url}
                    onChange={(event) => {
                      setUrl(event.target.value);
                      setSources([]);
                      setSourceId("");
                      setError(null);
                    }}
                    placeholder="https://github.com/owner/repo/tree/main/skills/example"
                  />
                </label>
              ) : (
                <label className="grid gap-1 text-[12px]">
                  Skill ZIP (up to {uploadLimitMiB} MiB)
                  <input
                    className="input"
                    type="file"
                    accept=".zip,application/zip"
                    onChange={(event) => {
                      const selected = event.target.files?.[0] ?? null;
                      setFile(selected);
                      setSources([]);
                      setSourceId("");
                      setError(
                        selected && selected.size > uploadLimit
                          ? `ZIP files must be at most ${uploadLimitMiB} MiB.`
                          : null,
                      );
                    }}
                  />
                </label>
              )}
              {sourceKind !== "skillhub" ? (
                <button
                  type="button"
                  className="button-secondary justify-self-start"
                  disabled={
                    sourceKind === "github"
                      ? !url.trim()
                      : !file || file.size > uploadLimit
                  }
                  onClick={() => void preview()}
                >
                  Preview skill
                </button>
              ) : null}
              {sources.length > 0 ? (
                <label className="grid gap-1 text-[12px]">
                  Skill to convert
                  <select
                    className="input"
                    value={sourceId}
                    onChange={(event) => setSourceId(event.target.value)}
                  >
                    <option value="">Select one skill</option>
                    {sources.map((source) => (
                      <option key={source.source_id} value={source.source_id}>
                        {source.name} — {source.skill_path}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              {selectedSource ? (
                <div className="rounded-lg border border-border-soft p-3 text-[12px]">
                  <b>{selectedSource.name}</b>
                  <p className="text-muted">{selectedSource.description}</p>
                  <p className="text-faint">
                    {selectedSource.license} · {selectedSource.file_count} files
                    · {(selectedSource.size_bytes / 1024).toFixed(1)} KiB
                  </p>
                  <p className="break-all font-mono text-[10px] text-faint">
                    {selectedSource.skill_path} ·{" "}
                    {selectedSource.source_revision ??
                      selectedSource.bundle_digest}
                  </p>
                  {selectedSource.source_url ? (
                    <a
                      href={selectedSource.source_url}
                      target="_blank"
                      rel="noreferrer"
                      className="underline"
                    >
                      Source and license
                    </a>
                  ) : null}
                </div>
              ) : null}
              <details className="rounded-lg border border-border-soft p-3">
                <summary className="cursor-pointer text-[12px]">Use a project at a commit (optional)</summary>
                <div className="mt-3 grid gap-3">
                  <p className="text-[12px] text-muted">Supply a public GitHub repository and an exact revision. The creator will use this checkout as the task&apos;s starting environment.</p>
                  <label className="grid gap-1 text-[12px]">
                    Project repository URL
                    <input className="input" type="url" value={projectUrl} disabled={locked}
                      maxLength={512} required={!!(projectCommit.trim() || comparisonCommit.trim() || assignment.trim())}
                      placeholder="https://github.com/theskumar/python-dotenv"
                      onChange={(event) => setProjectUrl(event.target.value)} />
                  </label>
                  <label className="grid gap-1 text-[12px]">
                    Target commit SHA
                    <input className="input font-mono" value={projectCommit} disabled={locked}
                      required={!!projectUrl.trim()} pattern="[0-9a-f]{40}" maxLength={40}
                      title="Full 40-character lowercase commit SHA"
                      onChange={(event) => setProjectCommit(event.target.value)} />
                  </label>
                  <label className="grid gap-1 text-[12px]">
                    Comparison commit SHA (optional)
                    <input className="input font-mono" value={comparisonCommit} disabled={locked}
                      pattern="[0-9a-f]{40}" maxLength={40} title="Full 40-character lowercase commit SHA"
                      onChange={(event) => setComparisonCommit(event.target.value)} />
                  </label>
                  <label className="grid gap-1 text-[12px]">
                    Assignment
                    <textarea className="input" value={assignment} disabled={locked}
                      required={!!projectUrl.trim()} maxLength={8000} rows={3}
                      placeholder="Review the diff between the comparison and target commits; report actionable defects with evidence."
                      onChange={(event) => setAssignment(event.target.value)} />
                  </label>
                </div>
              </details>
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="grid gap-1 text-[12px]">
                  Saved Codex credential
                  <select
                    className="input"
                    value={credentialId}
                    onChange={(event) => {
                      setCredentialChoice(event.target.value);
                      setModel("");
                      setEffort("");
                    }}
                  >
                    <option value="">Select credential</option>
                    {codexCredentials.map((item) => (
                      <option
                        key={item.id}
                        value={item.id}
                        disabled={!item.usable}
                      >
                        {item.label}
                        {!item.usable
                          ? ` — ${item.unusableReason ?? item.health}`
                          : ""}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="grid gap-1 text-[12px]">
                  Model
                  <select
                    className="input"
                    value={model}
                    onChange={(event) => {
                      setModel(event.target.value);
                      setEffort("");
                    }}
                    disabled={
                      !credential?.usable || models.isPending || !!models.error
                    }
                  >
                    <option value={defaultModel}>
                      {defaultModel}
                      {modelEntry || model !== defaultModel
                        ? ""
                        : " — unavailable"}
                    </option>
                    {codexCatalog?.models
                      .filter((item) => item.slug !== defaultModel)
                      .map((item) => (
                        <option key={item.slug} value={item.slug}>
                          {item.slug}
                        </option>
                      ))}
                  </select>
                </label>
                <label className="grid gap-1 text-[12px]">
                  Reasoning effort
                  <select
                    className="input"
                    value={effort}
                    onChange={(event) => setEffort(event.target.value)}
                  >
                    {acceptedEfforts.map((item) => (
                      <option key={item} value={item}>
                        {item}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="grid gap-1 text-[12px]">
                  Task limit
                  <select
                    className="input"
                    value={cap}
                    onChange={(event) => setCap(event.target.value)}
                  >
                    <option value="">Planner decides (up to 8)</option>
                    {Array.from({ length: 8 }, (_, index) => (
                      <option key={index + 1} value={index + 1}>
                        At most {index + 1}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
            </fieldset>
            {previewing ? (
              <p role="status" className="text-[12px]">
                Resolving source and checking its files…
              </p>
            ) : null}
            {credentials.error ? (
              <p role="alert" className="text-[12px] text-danger">
                Could not load credentials.{" "}
                <button
                  type="button"
                  className="underline"
                  onClick={() => void credentials.refetch()}
                >
                  Retry credentials
                </button>
              </p>
            ) : codexCredentials.length === 0 && !credentials.isPending ? (
              <p className="text-[12px] text-muted">
                Add a Codex OAuth credential in{" "}
                <Link className="underline" href="/settings">
                  Settings
                </Link>{" "}
                to generate tasks.
              </p>
            ) : null}
            {models.error ? (
              <p role="alert" className="text-[12px] text-danger">
                Could not load this credential’s model catalog.{" "}
                <button
                  type="button"
                  className="underline"
                  onClick={() => void models.refetch()}
                >
                  Retry models
                </button>
              </p>
            ) : codexCatalog?.reason === "listing" ? (
              <p role="status" className="text-[12px] text-muted">
                Loading this login’s available models…
              </p>
            ) : credential?.usable && !models.isPending && !availableModel ? (
              <p className="text-[12px] text-warn">
                {model} with {effort} is unavailable for this credential. Select
                an available model and effort to continue.
              </p>
            ) : null}
            <p className="text-[11px] text-faint">
              The planner may produce fewer tasks than the limit. Accepted tasks
              remain private; sharing requires a separate review request.
              Generation continues when you leave this page.
            </p>
            {active ? (
              <p role="status" className="text-[12px] text-muted">
                You already have an active conversion.
              </p>
            ) : null}
            {error ? (
              <p role="alert" className="text-[12px] text-danger">
                {error}
              </p>
            ) : null}
            <button
              className="button-primary justify-self-start"
              type="submit"
              disabled={
                submitting ||
                (!pending &&
                  (previewing ||
                    !selectedSource ||
                    !credential?.usable ||
                    !availableModel ||
                    active))
              }
            >
              {submitting
                ? "Submitting…"
                : pending
                  ? "Retry same generation request"
                  : "Generate Harbor tasks"}
            </button>
          </form>
        ) : null}
        {enabled && generations.error ? (
          <p role="alert" className="text-[12px] text-danger">
            Could not load your conversions.{" "}
            <button
              className="underline"
              onClick={() => void generations.refetch()}
            >
              Retry conversions
            </button>
          </p>
        ) : null}
        {generations.data?.pages.flatMap((page) => page.items).map((generation) => (
          <GenerationCard
            key={generation.generation_id}
            generation={generation}
            userId={userId}
            canWrite={canWrite}
            onRefresh={refresh}
            onReuse={canWrite && !locked && !active && !previewing ? () => {
              setSources([generation.source]);
              setSourceId(generation.source.source_id);
              setSourceKind(generation.source.source_kind);
              setUrl(generation.source.source_url ?? "");
              setError(null);
            } : undefined}
          />
        ))}
        {generations.hasNextPage ? (
          <button
            type="button"
            className="button-secondary justify-self-start"
            disabled={generations.isFetching}
            onClick={() => void generations.fetchNextPage()}
          >
            {generations.isFetchingNextPage ? "Loading conversions…" : "Load more conversions"}
          </button>
        ) : null}
      </div>
  );
}

/** Shows partial candidate outcomes and offers explicit cancellation for a durable job. */
function GenerationCard({
  generation,
  userId,
  canWrite,
  onRefresh,
  onReuse,
}: {
  generation: SkillGeneration;
  userId: string;
  canWrite: boolean;
  onRefresh: () => Promise<void>;
  onReuse?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** Cancels only after the owner presses the control and refreshes the server's state. */
  async function cancel() {
    setBusy(true);
    setError(null);
    try {
      await cancelSkillGeneration(generation.generation_id);
      await onRefresh();
    } catch (failure) {
      setError(
        failure instanceof Error ? failure.message : "Cancellation failed.",
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <article className="grid gap-2 rounded-lg border border-border-soft p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-[12px] font-medium">{generation.source.name}</h3>
        <span role="status" className="text-[11px] text-muted">
          {generation.status} ·{" "}
          {generation.stage?.replaceAll("_", " ") ?? "Queued"}
        </span>
      </div>
      {onReuse ? (
        <button type="button" className="button-secondary justify-self-start" onClick={onReuse}>
          Use this skill again
        </button>
      ) : null}
      <p className="text-[11px] text-faint">
        {generation.options.model} · {generation.options.reasoning_effort} ·{" "}
        {new Date(generation.created_at).toLocaleString()}
      </p>
      {generation.options.project ? (
        <div className="break-all text-[11px] text-faint">
          <a className="underline" href={generation.options.project.repository_url} target="_blank" rel="noreferrer">
            {generation.options.project.repository_url}
          </a>
          <p className="font-mono">Target: {generation.options.project.commit}</p>
          {generation.options.project.comparison_commit ? <p className="font-mono">Compare: {generation.options.project.comparison_commit}</p> : null}
          <p>{generation.options.assignment}</p>
        </div>
      ) : null}
      {!TERMINAL_JOB_STATUSES.has(generation.status) && canWrite ? (
        <button
          className="button-secondary justify-self-start"
          disabled={busy}
          onClick={() => void cancel()}
        >
          {busy ? "Requesting cancellation…" : "Cancel conversion"}
        </button>
      ) : null}
      {generation.error || error ? (
        <p role="alert" className="text-[12px] text-danger">
          {error ?? generation.error}
        </p>
      ) : null}
      <ul className="grid gap-2">
        {generation.candidates.map((candidate) => (
          <li key={candidate.variant}>
            <CandidateCard
              candidate={candidate}
              userId={userId}
              canWrite={canWrite}
            />
          </li>
        ))}
      </ul>
    </article>
  );
}

/** Keeps accepted tasks actionable even when other candidates were skipped or failed. */
function CandidateCard({
  candidate,
  userId,
  canWrite,
}: {
  candidate: SkillCandidate;
  userId: string;
  canWrite: boolean;
}) {
  return (
    <div className="grid gap-2 rounded-lg bg-elev/40 p-3">
      <p className="text-[12px]">
        <b>{candidate.task_name}</b> · {candidate.status.replaceAll("_", " ")}
      </p>
      {candidate.reason || candidate.reason_code ? (
        <p className="text-[11px] text-muted">
          {candidate.reason ?? candidate.reason_code?.replaceAll("_", " ")}
        </p>
      ) : null}
      {candidate.status === "retained" &&
      candidate.task_id &&
      candidate.task_digest ? (
        <Skill2EnvTaskActions
          taskId={candidate.task_id}
          digest={candidate.task_digest}
          name={candidate.task_name}
          userId={userId}
          canWrite={canWrite}
        />
      ) : null}
    </div>
  );
}
