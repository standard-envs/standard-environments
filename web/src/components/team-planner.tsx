"use client";

import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";

import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { API_BASE_URL } from "@/lib/api-base";

type Version = { id: string; title: string; version: number | string; tags?: readonly string[] };
type Seat = {
  name: string;
  role: string | null;
  start: string | null;
  cli: string;
  model_in_command: boolean;
  reasoning_in_command: boolean;
  model: string | null;
  reasoning: string | null;
};
type Axis = { seats: string[]; choices: string[] };
type Variant = { source: string; model?: string; reasoning?: string };
type Choices = {
  profiles?: Record<string, Variant>;
  uniform?: string[];
  mixed?: Record<string, string>[];
  axes?: Axis[];
};
type Plan = { members: Seat[]; trials: string; lineups: string; experiment: string };
type Preview = { tasks: Record<string, Plan | null>; trials: string };
type Request = { tasks: Record<string, Choices>; rounds: number; concurrency: number };

const input = "min-w-0 rounded border border-border bg-elev px-2 py-1 text-xs text-text";
const caption = "font-mono text-[11px] text-muted";

/** The server owns authorization, runtime equivalence and the CLI export. */
async function preview(body: Request, signal: AbortSignal): Promise<Preview> {
  const response = await fetch(`${API_BASE_URL}/tasks/team-plans`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal,
  });
  if (!response.ok) {
    throw new Error(response.status === 422 ? "Check the selected seats and profiles." : "Could not read the selected task versions.");
  }
  return response.json();
}

/** Avoid any extra requests for ordinary tasks. The tag is a discovery hint only. */
export function TeamSetup({ tasks, devUserId, children }: {
  tasks: readonly Version[]; devUserId: string; children: ReactNode;
}) {
  const teams = tasks.filter((task) => task.tags?.includes("team-harness"));
  if (!teams.length) return children;
  return <Planner key={JSON.stringify([devUserId, tasks.map((task) => task.id).sort(), teams.map((task) => task.id).sort()])}
    versions={teams} user={devUserId} selection={tasks.length}>{children}</Planner>;
}

/** Keep edits separate from the last server-confirmed choices. */
function Planner({ versions, user, children, selection }: {
  versions: Version[]; user: string; children: ReactNode; selection: number;
}) {
  const [original] = useState<Request>(() => ({
    tasks: Object.fromEntries(versions.map(({ id }) => [id, {}])), rounds: 1, concurrency: 1,
  }));
  const [draft, setDraft] = useState(original);
  const [submitted, setSubmitted] = useState(original);
  const [active, setActive] = useState(versions[0].id);
  const [rounds, setRounds] = useState("1");
  const [parallel, setParallel] = useState("1");
  const query = (body: Request) => ({
    queryKey: ["team-plans", user, body],
    queryFn: ({ signal }: { signal: AbortSignal }) => preview(body, signal),
    retry: false, staleTime: Infinity, gcTime: 0,
  });
  const initial = useQuery(query(original));
  const result = useQuery(query(submitted));
  // Review #4173: a failed read leaves the workflow unknown. Retry keeps the
  // same selection. A verified non-team response restores ordinary submission.
  if (!initial.data) return (
    <div className="p-3 text-xs text-muted">
      {initial.isError ? <Button type="button" onClick={() => void initial.refetch()}>Retry team setup</Button> : "Reading team workflows…"}
    </div>
  );
  const plans = initial.data.tasks;
  const teams = versions.filter(({ id }) => plans[id]);
  if (!teams.length) return children;
  const id = plans[active] ? active : teams[0].id;
  const members = plans[id]!.members;
  const choices = draft.tasks[id];
  const compatible = teams.filter((task) => JSON.stringify(plans[task.id]?.members) === JSON.stringify(members));
  const valid = [rounds, parallel].every((value) => Number.isSafeInteger(Number(value)) && Number(value) > 0);
  const emptyGrid = teams.find((task) => draft.tasks[task.id].axes?.length === 0);
  const body = { ...draft, rounds: Number(rounds), concurrency: Number(parallel) };
  const current = valid && !emptyGrid && JSON.stringify(submitted) === JSON.stringify(body);
  const confirmed = current && !result.isError ? result.data : undefined;

  /** Copy only across identical workflow seats, retaining task-specific rules. */
  function update(next: Choices, ids = [id]) {
    const tasks = { ...draft.tasks };
    for (const key of ids) tasks[key] = next;
    setDraft({ ...draft, tasks });
  }

  // Review #4173: the ordinary launcher cannot submit a team plan. Its children
  // stay unmounted for the whole selection, including a mix with ordinary tasks.
  return (
    <section aria-label="Team lineup" className="@container min-h-0 min-w-0 overflow-auto border-y border-border bg-panel p-4 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-semibold text-text">Team lineup</h3>
        <Chip tone="accent">Preview only</Chip>
        <span className="ml-auto font-mono text-ok" aria-live="polite">
          {confirmed ? `${confirmed.trials} trial${confirmed.trials === "1" ? "" : "s"}` : "Unconfirmed"}
        </span>
      </div>
      {selection !== teams.length && <p className="mt-2 text-warn">Only the {teams.length} team tasks are included. Select ordinary tasks separately to run them.</p>}
      <div className="my-3 grid gap-1">
        {teams.map((task) => {
          const plan = confirmed?.tasks[task.id];
          return (
            <div key={task.id} className="flex min-w-0 flex-wrap items-center gap-2">
              <button type="button" aria-pressed={task.id === id} className="min-w-0 flex-1 truncate rounded border border-border px-2 py-1.5 text-left text-muted aria-pressed:border-accent aria-pressed:bg-accent-dim aria-pressed:text-accent"
                onClick={() => setActive(task.id)}>{task.title} · v{task.version}</button>
              {plan && <>
                <span className={caption}>{plan.lineups} × {submitted.rounds} = {plan.trials}</span>
                <a download={`team-${task.id}.toml`} className={buttonVariants({ size: "sm" })}
                  href={`data:text/plain;charset=utf-8,${encodeURIComponent(plan.experiment)}`}>Download TOML</a>
              </>}
            </div>
          );
        })}
      </div>
      <Editor key={id} members={members} value={choices} change={update} />
      {compatible.length > 1 && <Button type="button" size="sm" className="mt-2 mr-2"
        onClick={() => update(choices, compatible.map((task) => task.id))}>Apply to {compatible.length} matching teams</Button>}
      <div className="mt-3 flex flex-wrap items-end gap-3 border-t border-border pt-3">
        <label className="grid gap-1">Rounds<input className={input + " w-24"} type="number" min={1} value={rounds} onChange={(event) => setRounds(event.target.value)} /></label>
        <label className="grid gap-1">Max concurrent trials<input className={input + " w-32"} type="number" min={1} value={parallel} onChange={(event) => setParallel(event.target.value)} /></label>
        <Button type="button" variant="primary" disabled={!valid || !!emptyGrid || (current && result.isFetching)}
          onClick={() => current ? void result.refetch() : setSubmitted(body)}>Preview trials</Button>
      </div>
      {emptyGrid && <p role="status" className="mt-2 text-warn">Add an axis for {emptyGrid.title} to preview the grid.</p>}
      {!valid && <p role="alert" className="mt-2 text-err">Enter positive whole numbers for rounds and concurrency.</p>}
      {current && result.error && <p role="alert" className="mt-2 text-err">{result.error.message}</p>}
    </section>
  );
}

/** Toggle a seat or profile without reordering the remaining choices. */
function toggle(list: string[], item: string) {
  return list.includes(item) ? list.filter((name) => name !== item) : [...list, item];
}

/** Authoring changes only which runtime each model-backed seat receives. */
function Editor({ members, value, change }: { members: Seat[]; value: Choices; change: (next: Choices) => void }) {
  const agents = members.filter((m) => m.cli !== "script");
  const [source, setSource] = useState(agents[0]?.name);
  const [model, setModel] = useState("");
  const [effort, setEffort] = useState("");
  const seat = agents.find((m) => m.name === source);
  const canModel = seat?.model_in_command;
  const canReason = seat?.reasoning_in_command || (canModel && (model.trim() || seat?.model)?.includes("{reasoning}"));
  const { profiles, axes, uniform, mixed } = value;
  const options = [
    ...agents.map((m) => ({ key: m.name, text: [m.name, m.cli, m.model, m.reasoning].filter(Boolean).join(" · ") })),
    ...Object.entries(profiles ?? {}).map(([key, p]) => ({ key, text: [key, p.source, p.model, p.reasoning].filter(Boolean).join(" · ") })),
  ];
  const mode = axes ? "Grid" : uniform ? "Uniform" : mixed ? "Mixed" : "Authored";
  const first = agents[0]?.name;
  const available = agents.filter((m) => !axes?.some((axis) => axis.seats.includes(m.name)));
  const choices = options.map(({ key, text }) => <option key={key} value={key}>{text}</option>);

  /** Reserve a profile name that cannot shadow a member. */
  function addProfile() {
    let index = 1;
    while (members.some((m) => m.name === `variant-${index}`) || profiles?.[`variant-${index}`]) index++;
    const profile = { source, model: model.trim() || undefined, reasoning: canReason && effort.trim() || undefined };
    change({ ...value, profiles: { ...profiles, [`variant-${index}`]: profile } });
    setModel("");
    setEffort("");
  }

  return <>
    <div className="flex flex-wrap items-center gap-1">
      {(["Authored", "Uniform", "Mixed", "Grid"] as const).map((name) => (
        <Button key={name} size="sm" type="button" aria-pressed={name === mode} variant={name === mode ? "primary" : "default"}
          disabled={!agents.length} onClick={() => name !== mode && change({
            profiles, ...({ Authored: {}, Uniform: { uniform: [first] }, Mixed: { mixed: [{}] }, Grid: { axes: [] } }[name]),
          })}>{name}</Button>
      ))}
      <span className={caption + " ml-auto"}>{members.length} seats · Fixed judge</span>
    </div>
    {mode !== "Authored" && <details className="my-2">
      <summary className="cursor-pointer text-accent">Add a model or reasoning variant</summary>
      <div className="mt-2 grid gap-2">
        <select aria-label="Source harness" className={input} value={source} onChange={(e) => { setSource(e.target.value); setModel(""); setEffort(""); }}>
          {agents.map((m) => <option value={m.name} key={m.name}>{m.name} · {m.cli} · {m.model} · {m.reasoning}</option>)}
        </select>
        <input aria-label="Model" className={input} disabled={!canModel} placeholder={canModel ? "Model (inherit if blank)" : "Model fixed by command"} value={model} onChange={(e) => setModel(e.target.value)} />
        <input aria-label="Reasoning" className={input} disabled={!canReason} placeholder={canReason ? "Reasoning (inherit if blank)" : "Reasoning fixed by command"} value={canReason ? effort : ""} onChange={(e) => setEffort(e.target.value)} />
        <Button type="button" disabled={!model.trim() && !(canReason && effort.trim())} onClick={addProfile}>Add profile</Button>
      </div>
    </details>}
    {uniform && <select aria-label="Uniform profile" className={input + " mt-2 w-full"} value={uniform[0]}
      onChange={(e) => change({ ...value, uniform: [e.target.value] })}>{choices}</select>}
    <div className={axes ? "grid items-start gap-3 @[950px]:grid-cols-[minmax(0,4fr)_minmax(0,5fr)]" : ""}>
    <div className="my-2 divide-y divide-border-soft rounded border border-border bg-elev/40">
      {members.map((member) => {
        const fixed = member.cli === "script";
        const linked = axes?.findIndex((axis) => axis.seats.includes(member.name)) ?? -1;
        return <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-2 py-1.5" key={member.name}>
          <div className="min-w-0 flex-1 break-all"><strong>{member.name}</strong>
            <span className={caption}>{[member.role !== member.name && member.role, member.start].filter(Boolean).map((label, i) => <span key={i}> · {label}</span>)}</span>
          </div>
          {linked >= 0 ? <Chip tone="accent">Axis {linked + 1}</Chip> : mixed && !fixed ? <select className={input + " max-w-full"} aria-label={`Profile for ${member.name}`}
            value={Object.hasOwn(mixed[0], member.name) ? mixed[0][member.name] : member.name}
            onChange={(e) => change({ ...value, mixed: [{ ...mixed[0], [member.name]: e.target.value }] })}>{choices}</select>
          : <span className="break-all font-mono text-[11px] text-model">
            {fixed ? "Fixed script" : uniform ? options.find((o) => o.key === uniform[0])?.text :
              [member.cli, member.model, member.reasoning].filter(Boolean).join(" · ")}
          </span>}
        </div>;
      })}
    </div>
    {axes && <div className="min-w-0">
    {axes.map((axis, index) => {
      /** Keep each seat on at most one independent axis. */
      function edit(patch: Partial<Axis>) {
        change({ ...value, axes: axes!.map((item, i) => i === index ? { ...item, ...patch } : item) });
      }
      return <fieldset className="my-2 grid min-w-0 gap-2 rounded border border-border p-2" key={index}>
        <legend className="px-1 font-semibold">Axis {index + 1}</legend>
        <div className="flex flex-wrap items-center gap-2">
          <span className={caption}>Linked seats</span>
          {agents.filter((m) => available.includes(m) || axis.seats.includes(m.name)).map(({ name }) =>
            <label key={name}><input type="checkbox" aria-label={`Link ${name}`} checked={axis.seats.includes(name)}
              disabled={axis.seats.length === 1 && axis.seats[0] === name}
              onChange={() => edit({ seats: toggle(axis.seats, name) })} /> {name}</label>)}
        </div>
        <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,265px),1fr))] gap-1">
          <span className={caption + " col-span-full"}>Profiles to compare</span>
          {options.map(({ key, text }) => <label className="break-words rounded border border-border-soft px-1.5 py-1 has-checked:border-accent has-checked:bg-accent-dim" key={key}>
            <input type="checkbox" aria-label={`Use ${key}`} checked={axis.choices.includes(key)}
              disabled={axis.choices.length === 1 && axis.choices[0] === key}
              onChange={() => edit({ choices: toggle(axis.choices, key) })} /> {text}
          </label>)}
        </div>
        <Button type="button" size="sm" variant="ghost" onClick={() => change({ ...value, axes: axes.filter((_, i) => i !== index) })}>Remove axis</Button>
      </fieldset>;
    })}
    <Button type="button" size="sm" disabled={!available.length}
      onClick={() => change({ ...value, axes: [...axes, { seats: [available[0].name], choices: [available[0].name] }] })}>Add axis</Button>
    </div>}
    </div>
  </>;
}
