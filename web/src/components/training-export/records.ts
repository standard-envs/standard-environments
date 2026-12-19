import { z } from "zod";
import { parseObservation } from "@/lib/atif";
import { redactArtifact, redactSecrets } from "@/lib/credential-patterns.mjs";

const call = z.object({
  tool_call_id: z.string().min(1),
  function_name: z.string().min(1),
  arguments: z.record(z.string(), z.unknown()),
});
const trace = z.object({
  schema_version: z.string().startsWith("ATIF-v1."),
  steps: z.array(z.object({
    step_id: z.number().int(),
    source: z.enum(["user", "agent", "system"]),
    message: z.string().nullish(),
    is_copied_context: z.boolean().nullish(),
    tool_calls: z.array(call).nullish(),
    observation: z.union([z.string(), z.object({
      results: z.array(z.object({ source_call_id: z.string(), content: z.string() })),
    })]).nullish(),
  })),
});

type Message = {
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  tool_call_id?: string;
  tool_calls?: { id: string; type: "function"; function: { name: string; arguments: string } }[];
};

/** Mask structured fields even when a tool returns JSON inside a string. */
function clean(text: string): string {
  if (/^\s*[\[{]/.test(text)) {
    try {
      const value = JSON.parse(text);
      const masked = JSON.stringify(redactArtifact(value));
      if (masked !== JSON.stringify(value)) return masked;
    } catch { /* Plain text can start with a bracket. */ }
  }
  return redactSecrets(text);
}

/** Keep visible turns only and require a one-to-one association for each group of tool results. */
export function conversation(raw: unknown, tools: readonly string[]): Message[] {
  const parsed = trace.safeParse(raw);
  if (!parsed.success) throw new Error("Unsupported trajectory or non-text content");
  const messages: Message[] = [];
  const ids = new Set<string>();
  let previous = 0;
  for (const step of parsed.data.steps) {
    if (step.is_copied_context || step.step_id !== ++previous) throw new Error("Context reset or missing turn");
    const calls = step.tool_calls ?? [];
    const results = parseObservation(step.observation);
    const side = step.source === "agent" ? "assistant" : step.source;
    const content = clean(step.message ?? "");
    if (/<\/?(?:think|analysis|reasoning)>/i.test(content)) throw new Error("Embedded reasoning");
    if (!content.trim() && !calls.length) throw new Error("Empty turn");
    if (results.length !== calls.length || (calls.length && side !== "assistant")) {
      throw new Error("Incomplete tool exchange");
    }
    const message: Message = { role: side, content };
    messages.push(message);
    if (!calls.length) continue;
    message.tool_calls = calls.map((item) => {
      const id = item.tool_call_id;
      if (!tools.includes(item.function_name)) throw new Error("Tool outside reviewed interface");
      if (ids.has(id) || clean(id) !== id) throw new Error("Invalid tool call ID");
      ids.add(id);
      return { id, type: "function", function: {
        name: item.function_name, arguments: JSON.stringify(redactArtifact(item.arguments)),
      } };
    });
    const pending = new Set(message.tool_calls.map((item) => item.id));
    for (const result of results) {
      if (!pending.delete(result.source_call_id)) throw new Error("Unmatched tool result");
      messages.push({ role: "tool", tool_call_id: result.source_call_id, content: clean(result.content) });
    }
  }
  const first = messages.findIndex((m) => m.role === "assistant");
  if (!messages.slice(0, first).some((m) => m.role === "user") || messages.at(-1)?.role !== "assistant") {
    throw new Error("Incomplete conversation");
  }
  return messages;
}

export type Attempt = {
  task: string; name: string; digest: string; family: string; trial: string; job: string;
  harness: string; model: string; judge: string; reward: number; solved: boolean;
  messages: Message[];
};
export type Filters = {
  format: "SFT" | "DPO"; all: boolean; minimum: number; model: string; harness: string;
};
export type Issue = { task: string; reason: string; trial?: string };
export type Example = {
  sources: Attempt[];
  data: { messages: Message[] } | { prompt: Message[]; chosen: Message[]; rejected: Message[] };
};

/** Compare substantive content without the generated IDs assigned by a harness. */
function signature(messages: Message[]) {
  return JSON.stringify(messages.map((m) => [m.role, m.content, m.tool_calls?.map((c) => c.function)]));
}

/** Prefer one successful demonstration or a strict same-context preference per task. */
export function selectExamples(attempts: Attempt[], filters: Filters) {
  const issues: Issue[] = [];
  const examples: Example[] = [];
  const groups = new Map<string, Attempt[]>();
  const grades = new Map<string, Set<string>>();
  const conflicts = new Map<Attempt, Set<string>>();
  const used = new Set<string>();
  /** Record why a trial is absent from the training file. */
  function skip(row: Attempt, reason: string) {
    issues.push({ trial: row.trial, task: row.name, reason });
  }
  const ordered = [...attempts].sort((a, b) => b.reward - a.reward || a.trial.localeCompare(b.trial));
  for (const row of ordered) {
    if ((filters.model && filters.model !== row.model) || (filters.harness && filters.harness !== row.harness)) {
      skip(row, "Model or harness filter");
      continue;
    }
    if (used.has(row.trial)) {
      skip(row, "Duplicate trial");
      continue;
    }
    used.add(row.trial);
    const taskKey = JSON.stringify([row.task, row.digest]);
    const group = groups.get(taskKey) ?? [];
    group.push(row);
    const transcript = JSON.stringify([taskKey, row.judge, signature(row.messages)]);
    const scores = grades.get(transcript) ?? new Set<string>();
    scores.add(JSON.stringify([row.reward, row.solved]));
    grades.set(transcript, scores);
    conflicts.set(row, scores);
    groups.set(taskKey, group);
  }
  const emitted = new Set<string>();
  for (const rows of groups.values()) {
    const available = new Set(rows.filter((row) => {
      if (conflicts.get(row)!.size === 1) return true;
      skip(row, "Conflicting grades for the same conversation");
      return false;
    }));
    for (const best of rows) {
      if (!available.has(best)) continue;
      available.delete(best);
      if (!best.solved || best.reward < filters.minimum) {
        skip(best, "No qualifying demonstration");
        continue;
      }
      const chosenSignature = signature(best.messages);
      if (emitted.has(chosenSignature)) {
        skip(best, "Duplicate conversation");
        continue;
      }
      if (filters.format === "SFT") {
        examples.push({ sources: [best], data: { messages: best.messages } });
      } else {
        const cut = best.messages.findIndex((m) => m.role === "assistant");
        const prompt = best.messages.slice(0, cut);
        const other = [...available].reverse().find((row) =>
          row.reward < best.reward && row.harness === best.harness &&
          row.judge === best.judge && row.messages[cut]?.role === "assistant" &&
          JSON.stringify(row.messages.slice(0, cut)) === JSON.stringify(prompt) &&
          row.messages.at(-1)?.content.trim() !== best.messages.at(-1)?.content.trim() &&
          !emitted.has(signature(row.messages)));
        if (!other) {
          skip(best, "No distinct lower score with matching prompt, harness and judge");
          continue;
        }
        available.delete(other);
        emitted.add(signature(other.messages));
        examples.push({ sources: [best, other], data: {
          prompt, chosen: best.messages.slice(cut), rejected: other.messages.slice(cut),
        } });
      }
      // The duplicate-attempt test checks this conversation signature. The task key only groups candidates.
      emitted.add(chosenSignature);
      if (!filters.all) {
        for (const rest of available) skip(rest, "Best per task");
        break;
      }
    }
  }
  return { examples, issues };
}

/** Assign entire related families together, preserving at least one training family. */
export function partition(rows: Example[], validation: boolean) {
  const families = [...new Set(rows.map((r) => r.sources[0].family))].sort();
  const count = validation && families.length > 1 ? Math.max(1, Math.round(families.length / 5)) : 0;
  const held = new Set(families.slice(0, count));
  return rows.map((row) => ({ ...row, split: held.has(row.sources[0].family) ? "validation" : "train" }));
}

/** Write one complete record on each line, including the last. */
export function jsonl(rows: Example[]) {
  return rows.map((r) => JSON.stringify(r.data) + "\n").join("");
}
