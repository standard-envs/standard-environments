import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import * as api from "@/data/client";
import { usePickerRoster } from "@/data/hooks";
import { verdictOf } from "@/data/roster.test-support";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";

import { AgentSelector } from "./agent-selector";
import { CREDENTIAL_ID, OTHER_CREDENTIAL_ID, model, nativeRouteFixtures } from "./agent-selector.test-support";
import { pickedRowRefusal, runTargetRefusal } from "./run-setup";

const VIEWER = "held-viewer";
const { credential } = nativeRouteFixtures();
const VAULT = [
  credential(CREDENTIAL_ID, "OpenAI", { provider: "openai" }),
  credential(OTHER_CREDENTIAL_ID, "Anthropic"),
];

/** A harness on its own provider's sign-in, whose stored list holds exactly `models`. */
function stored(name: "codex" | "claude-code", models: string[]): AgentRosterEntry {
  const [provider, credentialId] = name === "codex" ? ["openai", CREDENTIAL_ID] : ["anthropic", OTHER_CREDENTIAL_ID];
  return {
    ...nativeRouteFixtures().claude,
    name,
    credentialProvider: provider,
    satisfyingCredentialId: credentialId,
    harnessVersions: { versions: ["2.0.0", "1.0.0"], newestVersion: "2.0.0", syncedAt: "2026-12-01T00:00:00Z" },
    modelCatalog: {
      state: "credential_derived", userListed: true, freshness: "fresh", choices: models,
      models: models.map((id) => ({ ...model(id), harborModelName: `${provider}/${id}`, provider })),
    },
  } as AgentRosterEntry;
}

let cards: Record<string, () => Promise<AgentRosterEntry>>;

/** A page as each one wires the box: real reads and rows, its targets, and what its Run button says. */
function Page({ maxTargets, versions }: { maxTargets?: number; versions?: boolean }) {
  const [targets, setTargets] = useState<readonly RunTargetSelection[]>([]);
  const agents = usePickerRoster(VIEWER, targets);
  const refusal = pickedRowRefusal(targets, agents.rows, agents.rowErrors) ??
    runTargetRefusal([...agents.rows.values()], targets);
  return <>
    <output data-testid="cards">{targets.map((target) => `${target.harness} ${target.providerModelId}`).join(", ") || "none"}</output>
    <output data-testid="run">{refusal ?? "can run"}</output>
    <AgentSelector agents={agents.verdicts} rows={agents.rows} rowErrors={agents.rowErrors} targets={targets}
      onTargetsChange={setTargets} devUserId={VIEWER} credentials={VAULT} maxTargets={maxTargets}
      pickHarnessVersions={versions} onLoadAgentModels={agents.loadAgentModels} heldAgentModels={agents.heldAgentModels} />
  </>;
}

/** Mount the page with a ready stream, and hand back what a person does and sees on it. */
async function open(props: Parameters<typeof Page>[0] = {}) {
  const user = userEvent.setup();
  // The app's own client: what a failed or refused read does to a held row is its rule.
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  const { Wrapper } = liveWrapper(client);
  render(<Page {...props} />, { wrapper: Wrapper });
  await waitFor(() => expect(screen.getByRole("option", { name: /^codex/ })).toBeInTheDocument());
  await waitFor(() => expect(streamSubjects()).toContain(`listings:${VIEWER}`));
  await act(async () => markReady());
  return {
    /** Pick a harness in the box. */
    pick: (name: string) => user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), name),
    /** Take the only card away. */
    remove: () => user.click(screen.getByRole("button", { name: /remove/i })),
    user,
    cards: () => screen.getByTestId("cards").textContent,
    run: () => screen.getByTestId("run").textContent,
  };
}

/** Make a card's next reads wait; the returned call answers them. */
function hold(name: string) {
  let land!: (row: AgentRosterEntry) => void;
  let fail!: (error: Error) => void;
  const answer = new Promise<AgentRosterEntry>((resolve, reject) => { land = resolve; fail = reject; });
  cards[name] = () => answer;
  return { land: (row: AgentRosterEntry) => act(async () => land(row)), fail: (error: Error) => act(async () => fail(error)) };
}

beforeEach(() => {
  installFakeEventSource();
  cards = {
    codex: async () => stored("codex", ["gpt-one", "gpt-two"]),
    "claude-code": async () => stored("claude-code", ["claude-one"]),
  };
  vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
    verdicts: [stored("codex", []), stored("claude-code", [])].map(verdictOf), unreadable: [],
  });
  vi.spyOn(api, "fetchAgentModels").mockImplementation(async (name, _signal, version) => {
    const row = await cards[name]!();
    return version ? { ...row, listedVersion: version } : row;
  });
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe("picking a harness the page already read", () => {
  it("waits for a first pick's read", async () => {
    const page = await open();
    const read = hold("codex");
    await page.pick("codex");
    expect(page.cards()).toBe("none");
    await read.land(stored("codex", ["gpt-one"]));
    expect(page.cards()).toBe("codex gpt-one");
  });

  it("shows a removed card again at once, and reads behind it", async () => {
    const page = await open();
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.remove();
    hold("codex");
    const reads = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await page.pick("codex");
    expect(page.cards()).toBe("codex gpt-one");
    expect(page.run()).toBe("can run");
    expect(api.fetchAgentModels).toHaveBeenCalledTimes(reads + 1);
  });

  it("switches back at once where one card replaces the other", async () => {
    const page = await open({ maxTargets: 1 });
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.pick("claude-code");
    await waitFor(() => expect(page.cards()).toBe("claude-code claude-one"));
    const read = hold("codex");
    await page.pick("codex");
    expect(page.cards()).toBe("codex gpt-one");
    // The read behind names the other harness's key, and still reaches the shown card.
    await read.land(stored("codex", ["gpt-two"]));
    await waitFor(() => expect(page.run()).toMatch(/does not offer gpt-one/));
    expect(page.cards()).toBe("codex gpt-one");
  });

  it.each(["credentials", "endpoints", "listings"])("waits again once %s changed, and shows the new card", async (subject) => {
    const page = await open();
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.remove();
    await act(async () => emitChange([`${subject}:${VIEWER}`]));
    const read = hold("codex");
    await page.pick("codex");
    expect(page.cards()).toBe("none");
    await read.land(stored("codex", ["gpt-new"]));
    expect(page.cards()).toBe("codex gpt-new");
  });

  it("keeps a model chosen while the read behind runs", async () => {
    const page = await open();
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.remove();
    const read = hold("codex");
    await page.pick("codex");
    await page.user.selectOptions(screen.getByRole("combobox", { name: /codex model/ }), "gpt-two");
    expect(page.cards()).toBe("codex gpt-two");
    await read.land(stored("codex", ["gpt-one", "gpt-two", "gpt-three"]));
    await waitFor(() => expect(within(screen.getByRole("combobox", { name: /codex model/ }))
      .getByRole("option", { name: /gpt-three/ })).toBeInTheDocument());
    expect(page.cards()).toBe("codex gpt-two");
    expect(page.run()).toBe("can run");
  });

  it("keeps a chosen model the new card lacks, and says why it cannot run", async () => {
    const page = await open();
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.remove();
    const read = hold("codex");
    await page.pick("codex");
    await page.user.selectOptions(screen.getByRole("combobox", { name: /codex model/ }), "gpt-two");
    await read.land(stored("codex", ["gpt-one"]));
    await waitFor(() => expect(page.run())
      .toBe("codex does not offer gpt-two with this credential; pick a model it lists."));
    expect(page.cards()).toBe("codex gpt-two");
  });

  it.each([500, 403])("keeps a sign-in's card and Run when the read behind answers %s, and waits on the next pick", async (status) => {
    const page = await open();
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.remove();
    cards.codex = async () => { throw new api.ApiRequestError("not now", status); };
    const reads = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await page.pick("codex");
    // The app reads a 5xx once more and a 403 never.
    await waitFor(() => expect(api.fetchAgentModels).toHaveBeenCalledTimes(reads + (status === 403 ? 1 : 2)));
    await act(async () => undefined);
    expect(page.cards()).toBe("codex gpt-one");
    expect(page.run()).toBe("can run");
    await page.remove();
    hold("codex");
    await page.pick("codex");
    expect(page.cards()).toBe("none");
  });

  it.each([500, 403])("waits on the next pick where one card replaces the other and the read behind answered %s", async (status) => {
    const page = await open({ maxTargets: 1 });
    // The first read names no sign-in, the failing one the replaced card's: each has its own row.
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    await page.pick("claude-code");
    await waitFor(() => expect(page.cards()).toBe("claude-code claude-one"));
    cards.codex = async () => { throw new api.ApiRequestError("not now", status); };
    const reads = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await page.pick("codex");
    expect(page.cards()).toBe("codex gpt-one");
    await waitFor(() => expect(api.fetchAgentModels).toHaveBeenCalledTimes(reads + (status === 403 ? 1 : 2)));
    await act(async () => undefined);
    await page.pick("claude-code");
    await waitFor(() => expect(page.cards()).toBe("claude-code claude-one"));
    const read = hold("codex");
    await page.pick("codex");
    expect(page.cards()).toBe("claude-code claude-one");
    await read.land(stored("codex", ["gpt-new"]));
    expect(page.cards()).toBe("codex gpt-new");
  });

  const pickIt = "Pick a model to start the run.";
  it.each([[500, pickIt], [403, "codex: not now"]])("treats a %s behind a card on no route as any re-read of it: %s", async (status, run) => {
    const gateway = { state: "gateway_proven", choices: [], freshness: "fresh", models: [model("vendor/gw")] };
    cards.codex = async () => ({
      ...stored("codex", []), credentialProvider: undefined, satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined, modelCatalog: { state: "gateway_proven", choices: ["vendor/gw"] },
      gatewayModels: gateway,
    }) as unknown as AgentRosterEntry;
    const page = await open();
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex undefined"));
    await page.remove();
    const read = hold("codex");
    const reads = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await page.pick("codex");
    expect(page.cards()).toBe("codex undefined");
    expect(page.run()).toBe(pickIt);
    await read.fail(new api.ApiRequestError("not now", status));
    await waitFor(() => expect(api.fetchAgentModels).toHaveBeenCalledTimes(reads + (status === 403 ? 1 : 2)));
    await act(async () => undefined);
    expect(page.run()).toBe(run);
    expect(page.cards()).toBe("codex undefined");
  });

  it("waits for a harness that could not run when last read", async () => {
    const page = await open();
    await page.pick("claude-code");
    await waitFor(() => expect(page.cards()).toBe("claude-code claude-one"));
    await page.remove();
    cards.codex = async () => ({ ...stored("codex", []), state: "unavailable", reason: "no key" }) as AgentRosterEntry;
    await page.pick("codex");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("codex: no key"));
    const read = hold("codex");
    await page.pick("codex");
    await read.land(stored("codex", ["gpt-one"]));
    expect(page.cards()).toBe("codex gpt-one");
  });

  it("reads a picked release as before, whatever the default card holds", async () => {
    const page = await open({ versions: true });
    await page.pick("codex");
    await waitFor(() => expect(page.cards()).toBe("codex gpt-one"));
    const read = hold("codex");
    const version = screen.getByRole("combobox", { name: /codex version/i });
    await page.user.clear(version);
    await page.user.type(version, "1.0.0{Enter}");
    expect(api.fetchAgentModels).toHaveBeenLastCalledWith("codex", expect.anything(), "1.0.0", false, [CREDENTIAL_ID]);
    expect(page.run()).toBe("Loading codex's models…");
    await read.land(stored("codex", ["gpt-one"]));
    await waitFor(() => expect(page.run()).toBe("can run"));
  });
});
