import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { StartEnvOptions } from "@/data/start-env-client";
import { emitChange, installFakeEventSource, liveWrapper, markReady } from "@/lib/live-events.test-support";

import { StartShSetup } from "./start-sh-setup";
import { TeamSetup } from "./team-planner";

const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const KEY = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
const PROXY = "c44d6bba-372d-4645-be3d-1867299e9067";
const OFFER: StartEnvOptions = {
  names: [
    { name: "PROXY", optional: false },
    { name: "PROXY_KEY", optional: false },
    { name: "JUDGE", optional: false },
    { name: "SEAT", optional: true },
  ],
  logins: [
    { credential_id: PROXY, label: "box", part: "address" },
    { credential_id: PROXY, label: "box", part: "key" },
    { credential_id: KEY, label: "work", part: "key" },
  ],
  agent_logins: [],
  judge_logins: [],
};

const start = vi.fn();
let answer: { status: number; body: unknown };

beforeEach(() => {
  installFakeEventSource();
  start.mockReset().mockResolvedValue(undefined);
  answer = { status: 200, body: OFFER };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(answer.body, { status: answer.status })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** The setup of a version with no team, seen by the person who added it unless *contributor* differs. */
function show(contributor = "me", disabled = false) {
  /** The page around the option, which holds whether it is on. */
  function Page() {
    const [on, setOn] = useState(false);
    return <StartShSetup taskId={TASK} contributorId={contributor} devUserId="me" on={on} onToggle={setOn}
      start={start} disabled={disabled} refusal={disabled ? "This run cannot start." : null}>
      {(startSh) => <TeamSetup devUserId="me" startSh={startSh} tasks={[{ id: TASK, title: "Solo", version: 1 }]}>
        <p>Agent and judge</p>
        <input aria-label="Seat model" />
      </TeamSetup>}
    </StartShSetup>;
  }
  const { client, Wrapper } = liveWrapper();
  render(<Page />, { wrapper: Wrapper });
  return client;
}

/** Switch the option, once the page knows the version has a start.sh. */
async function switchOption() {
  await userEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
}

it("is off by default and swaps the agent and judge pickers for the package's names", async () => {
  show();
  const option = await screen.findByRole("checkbox", { name: "Run the package's start.sh" });
  expect(option).not.toBeChecked();
  expect(screen.getByText("Agent and judge")).toBeVisible();
  expect(screen.queryByRole("textbox", { name: "PROXY value" })).toBeNull();

  await userEvent.click(option);

  expect(screen.getByText("Agent and judge")).not.toBeVisible();
  expect(screen.getByRole("textbox", { name: "PROXY value" })).toHaveAccessibleDescription(
    "Plain values and arguments are saved with the run and visible to anyone who can open it. Pick a saved login for a key.",
  );
  const folded = screen.getByText("Optional names (1)").closest("details")!;
  expect(folded).not.toHaveAttribute("open");
  expect(within(folded).getByLabelText("SEAT value")).toBeInTheDocument();
});

it("keeps what was picked on either side when the option is switched", async () => {
  let respond = (_: Response) => {};
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { respond = resolve; })));
  show();
  await userEvent.type(screen.getByLabelText("Seat model"), "ordinary");
  await act(async () => respond(Response.json(OFFER)));
  await switchOption();
  await userEvent.type(screen.getByLabelText("JUDGE value"), "claude-code");
  await userEvent.type(screen.getByLabelText("Add a name"), "HALF_TYP");

  await switchOption();
  expect(screen.getByLabelText("Seat model")).toBeVisible();
  expect(screen.getByLabelText("Seat model")).toHaveValue("ordinary");

  await switchOption();
  expect(screen.getByLabelText("JUDGE value")).toBeVisible();
  expect(screen.getByLabelText("JUDGE value")).toHaveValue("claude-code");
  expect(screen.getByLabelText("Add a name")).toHaveValue("HALF_TYP");
});

it("sends each filled name as a saved login or a plain value, and leaves out the empty ones", async () => {
  show();
  await switchOption();
  await userEvent.selectOptions(screen.getByLabelText("PROXY login"), "box · address");
  await userEvent.selectOptions(screen.getByLabelText("PROXY_KEY login"), "box · key");
  await userEvent.type(screen.getByLabelText("JUDGE value"), "claude-code");
  await userEvent.type(screen.getByLabelText("Add a name"), "TEAM_SEAT_1");
  await userEvent.click(screen.getByRole("button", { name: "Add" }));
  await userEvent.selectOptions(screen.getByLabelText("TEAM_SEAT_1 login"), "work · key");
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));

  expect(start).toHaveBeenCalledExactlyOnceWith({
    selection: "team-harness",
    sandbox: "gcpbatch",
    startEnv: {
      PROXY: { credential: PROXY, part: "address" },
      PROXY_KEY: { credential: PROXY, part: "key" },
      JUDGE: { value: "claude-code" },
      TEAM_SEAT_1: { credential: KEY, part: "key" },
    },
  });
});

it("sends a name that an object would take for its prototype", async () => {
  show();
  await switchOption();
  await userEvent.type(screen.getByLabelText("Add a name"), "__proto__");
  await userEvent.click(screen.getByRole("button", { name: "Add" }));
  await userEvent.type(screen.getByLabelText("__proto__ value"), "kept");
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));

  expect(JSON.stringify(start.mock.calls[0]?.[0].startEnv)).toBe('{"__proto__":{"value":"kept"}}');
});

it("runs with nothing filled in", async () => {
  answer.body = { names: [], logins: [] };
  show();
  await switchOption();
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start).toHaveBeenCalledExactlyOnceWith({ selection: "team-harness", sandbox: "gcpbatch", startEnv: {} });
});

it("never asks for a version another person added", () => {
  show("someone-else");
  expect(screen.getByText("Agent and judge")).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("shows only the ordinary setup for a version with no start.sh", async () => {
  answer = { status: 404, body: { detail: "no start.sh to run" } };
  const client = show();
  await waitFor(() => expect(client.getQueryState(["start-env", "me", TASK])?.fetchStatus).toBe("idle"));
  expect(fetch).toHaveBeenCalledOnce();
  expect(screen.getByText("Agent and judge")).toBeVisible();
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("offers a login saved after the page opened, and drops one that was removed", async () => {
  show();
  await switchOption();
  await userEvent.selectOptions(screen.getByLabelText("PROXY login"), "box · address");
  act(markReady);
  answer.body = { ...OFFER, logins: [{ credential_id: KEY, label: "new", part: "key" }] };
  act(() => emitChange(["credentials:me"]));

  await waitFor(() => expect(within(screen.getByLabelText("PROXY login")).getByText("new · key")).toBeInTheDocument());
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ startEnv: {} }));
});

it("cannot start while the page cannot start a run", async () => {
  show("me", true);
  await switchOption();
  expect(screen.getByRole("button", { name: "▸ Run start.sh" })).toBeDisabled();
  expect(screen.getByText("This run cannot start.")).toBeVisible();
});

it("sends zero exact arguments only when opted in, and notes that start.sh grades the run", async () => {
  show();
  await switchOption();
  const exact = screen.getByRole("checkbox", { name: "Pass exact arguments" });
  expect(exact).not.toBeChecked();

  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start.mock.lastCall?.[0]).not.toHaveProperty("startArgs");

  await userEvent.click(exact);
  expect(screen.getByText("start.sh receives 0 arguments. The platform adds no flags. The script grades the run.")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start.mock.lastCall?.[0]).toEqual({ selection: "team-harness", sandbox: "gcpbatch", startEnv: {}, startArgs: [] });
});

it("keeps exact literal arguments including empty strings, spaces, LF, duplicates, quotes, flags and Unicode", async () => {
  show();
  await switchOption();
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  const tokens = ["", "  two words  ", "line 1\nline 2", "--flag", "--flag", '"quoted"', "café 🚀"];
  for (let i = 0; i < tokens.length; i += 1) {
    await userEvent.click(screen.getByRole("button", { name: "Add argument" }));
    const field = screen.getByRole("textbox", { name: `Argument ${i + 1}` });
    expect(field.tagName).toBe("TEXTAREA");
    expect(field).toHaveAttribute("rows", "1");
    expect(field).toHaveAccessibleDescription(
      "Plain values and arguments are saved with the run and visible to anyone who can open it. Pick a saved login for a key.",
    );
    fireEvent.change(field, { target: { value: tokens[i] } });
    if (i === 0) {
      expect(screen.getByText("start.sh receives 1 argument. The platform adds no flags. The script grades the run.")).toBeVisible();
    }
  }
  expect(screen.getByText("start.sh receives 7 arguments. The platform adds no flags. The script grades the run.")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start.mock.lastCall?.[0].startArgs).toEqual(tokens);

  await userEvent.click(screen.getByRole("button", { name: "Remove argument 3" }));
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start.mock.lastCall?.[0].startArgs).toEqual(["", "  two words  ", "--flag", "--flag", '"quoted"', "café 🚀"]);
});

it("preserves exact argument drafts when toggling modes and resets across task or user changes", async () => {
  /** Render the keyed StartShSetup used by the task page. */
  function Keyed({ taskId, userId }: { taskId: string; userId: string }) {
    const [onKey, setOnKey] = useState<string | null>(null);
    const key = `${userId}:${taskId}`;
    return <StartShSetup key={key} taskId={taskId} contributorId={userId} devUserId={userId}
      on={onKey === key} onToggle={(next) => setOnKey(next ? key : null)} start={start} disabled={false} refusal={null}>
      {(startSh) => startSh?.form() ?? <p>Ordinary</p>}
    </StartShSetup>;
  }
  const { rerender } = render(<Keyed taskId={TASK} userId="me" />, { wrapper: liveWrapper().Wrapper });
  await switchOption();
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  await userEvent.click(screen.getByRole("button", { name: "Add argument" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Argument 1" }), { target: { value: "keep\nme" } });

  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  expect(start.mock.lastCall?.[0]).not.toHaveProperty("startArgs");

  await switchOption();
  await switchOption();
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  expect(screen.getByRole("textbox", { name: "Argument 1" })).toHaveValue("keep\nme");

  rerender(<Keyed taskId="238920ac-ccea-4887-b7f7-d8e53cd0d2f3" userId="me" />);
  await switchOption();
  expect(screen.getByRole("checkbox", { name: "Pass exact arguments" })).not.toBeChecked();
  expect(screen.queryByRole("textbox", { name: "Argument 1" })).toBeNull();

  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  await userEvent.click(screen.getByRole("button", { name: "Add argument" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Argument 1" }), { target: { value: "user-a" } });

  rerender(<Keyed taskId="238920ac-ccea-4887-b7f7-d8e53cd0d2f3" userId="other" />);
  await switchOption();
  expect(screen.getByRole("checkbox", { name: "Pass exact arguments" })).not.toBeChecked();
  expect(screen.queryByRole("textbox", { name: "Argument 1" })).toBeNull();
});
