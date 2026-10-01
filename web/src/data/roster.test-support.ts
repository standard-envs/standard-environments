import { vi } from "vitest";

import type {
  AgentRosterEntry,
  AgentVerdict,
  Page,
  UnreadableAgent,
} from "@/contracts";

import * as api from "./client";
import type { PickerView } from "@/components/run-setup";
import { rowKeyOf } from "@/lib/harness-versions";

/** What the list read keeps of a full row; `roster.test-support.test.ts` pins it
 *  to the real verdict parse. */
export function verdictOf(entry: AgentRosterEntry): AgentVerdict {
  const verdict = without(entry, MODEL_KEYS) as unknown as AgentVerdict;
  return entry.credentialChoices
    ? {
        ...verdict,
        credentialChoices: entry.credentialChoices.map((choice) =>
          without(choice, ["modelCatalog"]),
        ) as unknown as AgentVerdict["credentialChoices"],
      }
    : verdict;
}

const MODEL_KEYS = [
  "harnessVersions",
  "modelCatalog",
  "gatewayModels",
  "selfHostedModels",
  "modelRoutes",
] as const;

function without(value: object, keys: readonly string[]): Record<string, unknown> {
  return Object.fromEntries(Object.entries(value).filter(([key]) => !keys.includes(key)));
}

type RosterPage = Pick<Page<AgentRosterEntry>, "items"> & Partial<Page<AgentRosterEntry>>;

/** Serves `items` the way production does: verdicts on the list read, each
 *  full row on its own per-agent read. `serve` swaps what later reads return. */
export function stubAgentRoster(
  page: RosterPage,
  unreadable: readonly UnreadableAgent[] = [],
) {
  let current = page;
  const verdicts = vi
    .spyOn(api, "fetchAgentVerdicts")
    .mockImplementation(async () => ({
      verdicts: current.items.map(verdictOf),
      unreadable,
    }));
  const models = vi
    .spyOn(api, "fetchAgentModels")
    .mockImplementation(async (name, _signal, version) => {
      const row = current.items.find((agent) => agent.name === name);
      if (!row) throw new Error(`Agent roster returned no row for ${name}.`);
      // The client tags a versioned read with its release, as `fetchAgentModels` does.
      return version ? { ...row, listedVersion: version } : row;
    });
  const serve = (next: RosterPage) => {
    current = next;
  };
  return { verdicts, models, serve };
}

/** The selector's view of loaded rows: their verdicts as options, the rows themselves as picked. */
export function pickerOf(rows: readonly AgentRosterEntry[]): PickerView {
  return {
    agents: rows.map(verdictOf),
    rows: new Map(rows.map((row) => [rowKeyOf(row), row])),
    rowErrors: new Map(),
    unreadable: [],
  };
}

/** A `loadAgentModels` that answers from `rows`, as the per-agent read would. */
export function modelsFrom(rows: readonly AgentRosterEntry[]) {
  return async (name: string): Promise<AgentRosterEntry> => {
    const row = rows.find((agent) => agent.name === name);
    if (!row) throw new Error(`Agent roster returned no row for ${name}.`);
    return row;
  };
}
