import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

import type {
  AgentRosterEntry,
  EndpointConnector,
  ModelEndpoint,
} from "@/contracts";

import type { ActionMap, ModuleCapabilities } from "../types";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import SelfHostedServers from "./module";
import { selfHostedServersConfigSchema } from "./manifest";
import type { SelfHostedServersConfig } from "./manifest";

/**
 * The module's own behaviour. The one secret it renders is the create call's
 * connector config, shown from component state once, never from `data`.
 */

const CAPS: ModuleCapabilities = { canWrite: true, canReview: true, isAdmin: true, isOwner: true };
const ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b";

function config(overrides: Partial<SelfHostedServersConfig> = {}) {
  return selfHostedServersConfigSchema.parse(overrides);
}

function roster(selfHostedProven: boolean): AgentRosterEntry[] {
  return [
    {
      name: "goose",
      state: "available",
      credentialKinds: [],
      modelCatalog: { state: "gateway_proven", choices: [] },
      routing: {
        classification: "shared-routing",
        acceptedProviders: [],
        credentialChannel: "harbor_env",
        selfHostedSmokeProven: selfHostedProven,
        evidenceFreshness: "fresh",
      },
    },
  ];
}

function endpoint(overrides: Partial<ModelEndpoint> = {}): ModelEndpoint {
  return {
    id: "1a2b3c4d-0000-4000-8000-000000000001",
    label: "workstation",
    access: "relay",
    serverKind: "lmstudio",
    relayPort: 20000,
    hasUpstreamKey: true,
    anthropicDialect: true,
    status: "connected",
    createdAt: "2026-09-02T10:00:00Z",
    lastSeenAt: new Date().toISOString(),
    models: [
      {
        modelId: "qwen/qwen3.8-27b",
        displayName: "Qwen 3.8 27B",
        gatewayAlias: ALIAS,
        harborModelName: `openai/${ALIAS}`,
        supportsTools: true,
        supportsVision: false,
        supportsReasoning: null,
        contextLength: 40553,
        loaded: true,
        modelFormat: null,
        quantization: null,
        declaredQuantization: null,
        quantizationSource: null,
        trainingContextLength: null,
        parameterCount: null,
        sizeBytes: null,
        parallelSlots: null,
        speculativeDecoding: null,
        serverBuild: null,
        judgeCertified: false,
        judgeCertificationReason: "empty content from a thinking model",
        seenAt: "2026-09-02T10:00:00Z",
        loadOptions: null,
      },
    ],
    ...overrides,
  };
}

const CA_PEM =
  "-----BEGIN CERTIFICATE-----\nMIIBrelayCAtestfixture\n-----END CERTIFICATE-----\n";

const CONNECTOR: EndpointConnector = {
  frpcToml:
    'serverAddr = "relay.example.com"\nserverPort = 7000\n\n[[proxies]]\nname = "1a2b3c4d.models"\nremotePort = 20000\nmetadatas.token = "tok-shown-once"\n',
  caPem: CA_PEM,
  caFileName: "ge-relay-ca.pem",
  runCommands: { linux: "./frpc -c frpc.toml", windows: "frpc.exe -c frpc.toml" },
  relayHost: "relay.example.com",
  relayPort: 7000,
  assignedPort: 20000,
  frpVersion: "0.71.0",
  downloads: [
    {
      platform: "linux_amd64",
      url: "https://github.com/fatedier/frp/releases/download/v0.71.0/frp_0.71.0_linux_amd64.tar.gz",
      sha256: "84f27e39aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      binary: "frpc",
    },
  ],
};

function renderModule(
  endpoints: readonly ModelEndpoint[] = [endpoint()],
  actions: Partial<ActionMap> = {},
  overrides: Partial<SelfHostedServersConfig> = {},
  agentRoster: readonly AgentRosterEntry[] = roster(true),
) {
  const create =
    actions["endpoints.create"] ??
    vi.fn(async () => ({ endpoint: endpoint({ status: "pending" }), connector: CONNECTOR }));
  const listRevoked = actions["endpoints.listRevoked"] ?? vi.fn(/** Default to an empty history. */ async () => []);
  const revoke = actions["endpoints.revoke"] ?? vi.fn(/** Return the persisted revocation. */ async (id: string) =>
    endpoint({ id, status: "revoked", revokedAt: "2026-09-03T00:00:00Z" }));
  const update = actions["endpoints.update"] ?? vi.fn(async () => {});
  const refresh = actions["endpoints.refresh"] ?? vi.fn(async () => {});
  const certify = actions["endpoints.certifyJudge"] ?? vi.fn(async () => {});
  const declare = actions["endpoints.declareQuantization"] ?? vi.fn(async () => {});
  const setSampling = actions["endpoints.setSampling"] ?? vi.fn(async () => {});
  const load =
    actions["endpoints.load"] ??
    vi.fn(async () => ({
      state: "loading" as const,
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: null,
      startedAt: null,
    }));
  const unload = actions["endpoints.unload"] ?? vi.fn(async () => {});
  const loadProgress =
    actions["endpoints.loadProgress"] ??
    vi.fn(async () => ({
      state: "loading" as const,
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: null,
      startedAt: null,
    }));
  installFakeEventSource();
  const { Wrapper } = liveWrapper();
  const moduleActions = {
    "endpoints.listRevoked": listRevoked,
    "endpoints.create": create,
    "endpoints.revoke": revoke,
    "endpoints.update": update,
    "endpoints.refresh": refresh,
    "endpoints.certifyJudge": certify,
    "endpoints.declareQuantization": declare,
    "endpoints.setSampling": setSampling,
    "endpoints.load": load,
    "endpoints.unload": unload,
    "endpoints.loadProgress": loadProgress,
  };
  const result = render(
    <SelfHostedServers
      instanceId="sh"
      config={config(overrides)}
      data={{ endpoints, agentRoster }}
      actions={moduleActions}
      capabilities={CAPS}
    />,
    { wrapper: Wrapper },
  );
  return {
    ...result,
    moduleActions,
    create,
    listRevoked,
    revoke,
    update,
    refresh,
    certify,
    declare,
    setSampling,
    load,
    unload,
    loadProgress,
  };
}

describe("what the servers panel shows", () => {
  it("renders a server row with kind, access, status, and model count", () => {
    renderModule();
    expect(screen.getByText("workstation")).toBeInTheDocument();
    expect(screen.getByText("LM Studio")).toBeInTheDocument();
    expect(screen.getByText("relay")).toBeInTheDocument();
    expect(screen.getByText("connected")).toBeInTheDocument();
    expect(screen.getByText(/1 model/)).toBeInTheDocument();
    expect(screen.getByText("Runnable with", { exact: false })).toHaveTextContent("goose");
  });

  it("says plainly when no harness has a self-hosted proof", () => {
    renderModule([endpoint()], {}, {}, roster(false));
    expect(screen.getByText(/No harness has a retained self-hosted proof/)).toBeInTheDocument();
  });

  it("expands models with capability chips and the failed judge reason", async () => {
    const user = userEvent.setup();
    renderModule();
    await user.click(screen.getByRole("button", { name: "Models" }));
    const list = screen.getByRole("list", { name: "workstation models" });
    expect(within(list).getByText("Qwen 3.8 27B")).toBeInTheDocument();
    expect(within(list).getByText(ALIAS)).toBeInTheDocument();
    expect(within(list).getByText("tools")).toBeInTheDocument();
    expect(within(list).queryByText("vision")).toBeNull();
    expect(within(list).getByText("40,553 ctx")).toBeInTheDocument();
    expect(within(list).getByText("loaded")).toBeInTheDocument();
    expect(within(list).getByText("empty content from a thinking model")).toBeInTheDocument();
  });

  it("shows why the last probe failed, in words, from the list row", () => {
    renderModule([endpoint({ probeReason: "provider_unavailable" })]);
    expect(
      screen.getByText(/last probe failed: the server could not be reached/),
    ).toBeInTheDocument();
  });

  it("does not claim a stored token was refused when no token is stored", () => {
    renderModule([
      endpoint({ probeReason: "credential_unusable", hasUpstreamKey: false }),
    ]);
    expect(
      screen.getByText(
        /last probe failed: the server requires authentication; no server token is stored/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/stored server token was refused/)).toBeNull();
  });

  it("reads a reason this build does not know under its own id", () => {
    renderModule([endpoint({ probeReason: "solar_flare" })]);
    expect(screen.getByText(/last probe failed: solar_flare/)).toBeInTheDocument();
  });

  it("says nothing about a probe that did not fail", () => {
    renderModule([endpoint()]);
    expect(screen.queryByText(/last probe failed/)).toBeNull();
  });

  it("loads revoked servers only when asked and keeps the add form mounted", /** History is a click-only read beside the live inventory. */ async () => {
    const listRevoked = vi.fn(/** Return the owner's one revoked row. */ async () =>
      [endpoint({ id: "old", label: "old box", status: "revoked", revokedAt: "2026-09-01T00:00:00Z" })]);
    renderModule([endpoint()], { "endpoints.listRevoked": listRevoked });
    expect(listRevoked).not.toHaveBeenCalled();
    expect(screen.queryByText("old box")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "+ Add server" }));
    const label = screen.getByLabelText("label");
    fireEvent.change(label, { target: { value: "unsent relay" } });
    fireEvent.click(screen.getByRole("button", { name: "Get connector config" }));
    const connector = await screen.findByLabelText("connector configuration");
    fireEvent.click(screen.getByRole("button", { name: "Show revoked" }));
    expect(await screen.findByText("old box")).toBeInTheDocument();
    expect(listRevoked).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Hide revoked (1)" })).toBeInTheDocument();
    expect(connector).toBeInTheDocument();
    expect(connector).toHaveValue(CONNECTOR.frpcToml);
  });

  it.each([false, true])("adds a newly revoked server to open history with one read (pending=%s)", /** Show the DELETE result despite a delayed history or replica response. */ async (historyPending) => {
    const live = endpoint();
    const revoked = endpoint({ status: "revoked", revokedAt: "2026-09-03T00:00:00Z" });
    const old = endpoint({ id: "old", label: "old box", status: "revoked", revokedAt: "2026-09-01T00:00:00Z" });
    let finishHistory!: (rows: ModelEndpoint[]) => void;
    const listRevoked = vi.fn(() => new Promise<ModelEndpoint[]>(/** Control the history snapshot. */ (resolve) => { finishHistory = resolve; }));
    const view = renderModule([live], {
      "endpoints.listRevoked": listRevoked,
      "endpoints.revoke": vi.fn(/** The server returns the revoked row on DELETE. */ async () => revoked),
    });
    fireEvent.click(screen.getByRole("button", { name: "Show revoked" }));
    if (!historyPending) await act(/** Complete the history snapshot. */ async () => { finishHistory([old]); });
    await act(/** Complete the revocation before Zero delivers. */ async () => { fireEvent.click(screen.getByRole("button", { name: "Revoke" })); });
    const rowsBeforeZeroCatchesUp = screen.getAllByText("workstation").length;

    view.rerender(<SelfHostedServers instanceId="sh" config={config()} data={{ endpoints: [], agentRoster: roster(true) }}
      actions={view.moduleActions} capabilities={CAPS} />);
    if (historyPending) await act(/** Complete the history snapshot. */ async () => { finishHistory([old]); });

    expect(screen.getByRole("button", { name: "Hide revoked (2)" })).toBeInTheDocument();
    expect(screen.getByText("workstation")).toBeInTheDocument();
    expect(rowsBeforeZeroCatchesUp).toBe(1);
    expect(listRevoked).toHaveBeenCalledOnce();
  });
});

// Review finding (split this suite once the file passed 890 lines), left as is:
// CLAUDE.md Code rule 12 forbids a line cap without a measured incident, and these
// cases stay with the module's other history tests.
describe("revoked history and live endpoint state", () => {
  it("hides the empty state while history is pending and shows it after an empty result", /** The empty message returns only after the optional read settles. */ async () => {
    let finishHistory!: (rows: readonly ModelEndpoint[]) => void;
    const listRevoked = vi.fn(/** Hold history until this test releases it. */
      () => new Promise<readonly ModelEndpoint[]>(/** Release the pending history read. */ (resolve) => { finishHistory = resolve; }),
    );
    renderModule([], { "endpoints.listRevoked": listRevoked });

    expect(screen.getByText(/No servers registered/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show revoked" }));
    expect(screen.getByRole("button", { name: "Loading revoked…" })).toBeDisabled();
    expect(screen.queryByText(/No servers registered/)).toBeNull();
    expect(listRevoked).toHaveBeenCalledTimes(1);

    await act(/** Settle the empty history read. */ async () => finishHistory([]));
    expect(screen.getByText(/No servers registered/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide revoked (0)" })).toBeInTheDocument();
    expect(listRevoked).toHaveBeenCalledTimes(1);
  });

  it("keeps a successful DELETE hidden after history closes and Zero is stale", /** Retain local suppression until the authorized live list catches up. */ async () => {
    const live = endpoint();
    const revoked = endpoint({ status: "revoked", revokedAt: "2026-09-03T00:00:00Z" });
    const listRevoked = vi.fn(/** History stays empty for this owner. */ async () => []);
    const revoke = vi.fn(/** The DELETE returns the revoked row. */ async () => revoked);
    const user = userEvent.setup();
    const view = renderModule([live], {
      "endpoints.listRevoked": listRevoked,
      "endpoints.revoke": revoke,
    });

    expect(listRevoked).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Show revoked" }));
    expect(screen.getByRole("button", { name: "Hide revoked (0)" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(revoke).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Hide revoked (1)" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Hide revoked (1)" }));
    expect(screen.queryByText("workstation")).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
    expect(listRevoked).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledTimes(1);

    view.rerender(
      <SelfHostedServers
        instanceId="sh"
        config={config()}
        data={{ endpoints: [], agentRoster: roster(true) }}
        actions={view.moduleActions}
        capabilities={CAPS}
      />,
    );
    view.rerender(
      <SelfHostedServers
        instanceId="sh"
        config={config()}
        data={{ endpoints: [live], agentRoster: roster(true) }}
        actions={view.moduleActions}
        capabilities={CAPS}
      />,
    );
    expect(screen.getByText("workstation")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke" })).toBeInTheDocument();
    expect(listRevoked).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledTimes(1);
  });

  it("keeps a successful DELETE hidden when its pending history read fails", /** A failed history snapshot cannot undo the successful local DELETE. */ async () => {
    const live = endpoint();
    const revoked = endpoint({ status: "revoked", revokedAt: "2026-09-03T00:00:00Z" });
    let failHistory!: (reason: Error) => void;
    const listRevoked = vi.fn(/** Hold the failing history read. */
      () => new Promise<readonly ModelEndpoint[]>(/** Fail that pending history read. */ (_, reject) => { failHistory = reject; }),
    );
    const revoke = vi.fn(/** The DELETE returns the revoked row. */ async () => revoked);
    renderModule([live], {
      "endpoints.listRevoked": listRevoked,
      "endpoints.revoke": revoke,
    });

    fireEvent.click(screen.getByRole("button", { name: "Show revoked" }));
    await act(/** Revoke while the history read is still pending. */ async () => { fireEvent.click(screen.getByRole("button", { name: "Revoke" })); });
    expect(revoke).toHaveBeenCalledTimes(1);
    expect(listRevoked).toHaveBeenCalledTimes(1);

    await act(/** Fail the history read after the revoke completed. */ async () => failHistory(new Error("history read failed")));
    expect(screen.getByRole("alert")).toHaveTextContent("history read failed");
    expect(screen.queryByText("workstation")).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
    expect(listRevoked).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledTimes(1);
  });

  it("does not apply a late DELETE to the replacement owner with the same endpoint id", /** Scope identity protects a reused row id from prior-owner completion. */ async () => {
    const oldEndpoint = endpoint();
    let finishDelete!: (row: ModelEndpoint) => void;
    const revoke = vi.fn(/** Hold the DELETE until the owner has changed. */
      () => new Promise<ModelEndpoint>(/** Release the late DELETE response. */ (resolve) => { finishDelete = resolve; }),
    );
    const listRevoked = vi.fn(/** The first owner does not open history. */ async () => []);
    const view = renderModule([oldEndpoint], {
      "endpoints.listRevoked": listRevoked,
      "endpoints.revoke": revoke,
    });
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    expect(revoke).toHaveBeenCalledWith(oldEndpoint.id);

    const replacement = endpoint({ label: "replacement owner's server" });
    const replacementHistory = vi.fn(/** The next owner has not asked for history. */ async () => []);
    view.rerender(
      <SelfHostedServers
        instanceId="sh"
        config={config()}
        data={{ endpoints: [replacement], agentRoster: roster(true) }}
        actions={{ ...view.moduleActions, "endpoints.listRevoked": replacementHistory }}
        capabilities={CAPS}
      />,
    );
    expect(screen.getByText("replacement owner's server")).toBeInTheDocument();

    await act(/** Deliver the old owner's DELETE after the replacement rendered. */ async () => finishDelete(
      endpoint({ status: "revoked", revokedAt: "2026-09-03T00:00:00Z" }),
    ));
    expect(screen.getByText("replacement owner's server")).toBeInTheDocument();
    expect(screen.queryByText("workstation")).toBeNull();
    expect(listRevoked).not.toHaveBeenCalled();
    expect(replacementHistory).not.toHaveBeenCalled();
  });

  it("shows the replacement owner's same id after the previous DELETE completed", /** A completed revoke stays with the action that recorded it. */ async () => {
    const oldEndpoint = endpoint();
    const revoked = endpoint({ status: "revoked", revokedAt: "2026-09-03T00:00:00Z" });
    const revoke = vi.fn(/** The first owner receives the revoked row. */ async () => revoked);
    const listRevoked = vi.fn(/** The first owner does not open history. */ async () => []);
    const view = renderModule([oldEndpoint], {
      "endpoints.listRevoked": listRevoked,
      "endpoints.revoke": revoke,
    });
    await act(/** Complete the revoke while this owner still lists the row. */ async () => {
      fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    });
    expect(screen.queryByText("workstation")).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();

    const replacement = endpoint({ label: "replacement owner's server" });
    const replacementHistory = vi.fn(/** The next owner has not asked for history. */ async () => []);
    view.rerender(
      <SelfHostedServers
        instanceId="sh"
        config={config()}
        data={{ endpoints: [replacement], agentRoster: roster(true) }}
        actions={{ ...view.moduleActions, "endpoints.listRevoked": replacementHistory }}
        capabilities={CAPS}
      />,
    );
    expect(screen.getByText("replacement owner's server")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke" })).toBeInTheDocument();
    expect(listRevoked).not.toHaveBeenCalled();
    expect(replacementHistory).not.toHaveBeenCalled();
  });

  it("keeps the live server visible when the revoke fails", /** A rejected DELETE must not look like a completed revoke. */ async () => {
    const revoke = vi.fn(/** Reject the revoke before any local hide. */ async () => {
      throw new Error("revoke failed");
    });
    renderModule([endpoint()], { "endpoints.revoke": revoke });
    await act(/** Click revoke and let the rejection settle. */ async () => {
      fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    });
    expect(revoke).toHaveBeenCalledTimes(1);
    expect(screen.getByText("workstation")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke" })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("revoke failed");
  });

  it("shows history and refresh failures independently and retries history on an explicit click", /** Keep both errors visible until the owner explicitly retries history. */ async () => {
    const revoked = endpoint({ id: "old", label: "revoked box", status: "revoked", revokedAt: "2026-09-03T00:00:00Z" });
    const listRevoked = vi.fn<() => Promise<readonly ModelEndpoint[]>>()
      .mockRejectedValueOnce(new Error("history request failed"))
      .mockResolvedValueOnce([revoked]);
    const refresh = vi.fn(/** Fail the live refresh on its own. */ async () => { throw new Error("live refresh failed"); });
    const user = userEvent.setup();
    renderModule([endpoint()], {
      "endpoints.listRevoked": listRevoked,
      "endpoints.refresh": refresh,
    });

    expect(listRevoked).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Show revoked" }));
    expect(await screen.findByText("history request failed")).toBeInTheDocument();
    expect(listRevoked).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Refresh models for workstation" }));
    expect(await screen.findByText("live refresh failed")).toBeInTheDocument();
    expect(screen.getByText("history request failed")).toBeInTheDocument();
    expect(listRevoked).toHaveBeenCalledTimes(1);
    expect(refresh).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Show revoked" }));
    expect(await screen.findByText("revoked box")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide revoked (1)" })).toBeInTheDocument();
    expect(screen.getByText("live refresh failed")).toBeInTheDocument();
    expect(screen.queryByText("history request failed")).toBeNull();
    expect(listRevoked).toHaveBeenCalledTimes(2);
    expect(refresh).toHaveBeenCalledTimes(1);
  });
});

describe("what the servers panel does", () => {
  it("names each server's model refresh by that server", () => {
    renderModule([
      endpoint({ id: "1a2b3c4d-0000-4000-8000-000000000001", label: "workstation" }),
      endpoint({ id: "1a2b3c4d-0000-4000-8000-000000000002", label: "spare box" }),
    ]);
    expect(
      screen.getByRole("button", { name: "Refresh models for workstation" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh models for spare box" })).toBeInTheDocument();
  });

  it("refreshes, revokes, and certifies through the declared actions", async () => {
    const user = userEvent.setup();
    const { refresh, revoke, certify } = renderModule();
    await user.click(screen.getByRole("button", { name: "Refresh models for workstation" }));
    expect(refresh).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001");
    await user.click(screen.getByRole("button", { name: "Models" }));
    await user.click(screen.getByRole("button", { name: "Certify as judge" }));
    expect(certify).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001", ALIAS);
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(revoke).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001");
  });

  it("keeps a row's refresh disabled while another action starts and ends", async () => {
    const user = userEvent.setup();
    const workstation = endpoint();
    const spareBox = endpoint({
      id: "1a2b3c4d-0000-4000-8000-000000000002",
      label: "spare box",
    });
    let finishRefresh: () => void = () => {};
    const refresh = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishRefresh = resolve;
        }),
    );
    const revoke = vi.fn(/** Return the persisted revocation. */ async (id: string) =>
      endpoint({ id, label: "spare box", status: "revoked", revokedAt: "2026-09-03T00:00:00Z" }));
    renderModule([workstation, spareBox], {
      "endpoints.refresh": refresh,
      "endpoints.revoke": revoke,
    });
    const refreshButton = screen.getByRole("button", { name: "Refresh models for workstation" });
    await user.click(refreshButton);
    expect(screen.getByRole("button", { name: "Probing models for workstation" })).toBeDisabled();
    await user.click(screen.getAllByRole("button", { name: "Revoke" })[1]!);
    expect(revoke).toHaveBeenCalledWith(spareBox.id);
    // Revoking another row must not re-enable the refresh still in flight.
    expect(screen.getByRole("button", { name: "Probing models for workstation" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Probing models for workstation" }));
    expect(refresh).toHaveBeenCalledTimes(1);
    finishRefresh();
    expect(await screen.findByRole("button", { name: "Refresh models for workstation" })).toBeEnabled();
  });

  it("surfaces a failed action's message verbatim", async () => {
    const user = userEvent.setup();
    renderModule([endpoint()], {
      "endpoints.refresh": vi.fn(async () => {
        throw new Error("public host resolved to a private address");
      }),
    });
    await user.click(screen.getByRole("button", { name: "Refresh models for workstation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "public host resolved to a private address",
    );
  });

  it("offers no add or revoke controls when the config turns them off", () => {
    renderModule([endpoint()], {}, { allowAdd: false, allowRevoke: false });
    expect(screen.queryByRole("button", { name: "+ Add server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
  });

  it("edits a label and URL through the declared action, sending only changed fields", async () => {
    const user = userEvent.setup();
    const { update } = renderModule([
      endpoint({ access: "public_url", publicUrl: "https://old.example.com" }),
    ]);
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const labelInput = screen.getByLabelText("label");
    await user.clear(labelInput);
    await user.type(labelInput, "renamed");
    const urlInput = screen.getByLabelText("public URL");
    await user.clear(urlInput);
    await user.type(urlInput, "https://new.example.com");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(update).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001", {
      label: "renamed",
      publicUrl: "https://new.example.com",
    });
  });

  it("clears a stored token and disables the clear box when none is stored", async () => {
    const user = userEvent.setup();
    const withToken = renderModule([endpoint()]);
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const clearBox = screen.getByRole("checkbox", { name: "clear stored token" });
    expect(clearBox).toBeEnabled();
    await user.click(clearBox);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(withToken.update).toHaveBeenCalledWith(
      "1a2b3c4d-0000-4000-8000-000000000001",
      { upstreamApiKey: null },
    );
    withToken.unmount();

    renderModule([endpoint({ hasUpstreamKey: false })]);
    await user.click(screen.getByRole("button", { name: "Edit" }));
    expect(
      screen.getByRole("checkbox", { name: "clear stored token" }),
    ).toBeDisabled();
  });

  it("a typed replacement token wins over a stale clear checkbox", async () => {
    const user = userEvent.setup();
    const { update } = renderModule([endpoint()]);
    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("checkbox", { name: "clear stored token" }));
    await user.type(screen.getByLabelText("server token"), "lm-studio-token-fresh");
    expect(
      screen.getByRole("checkbox", { name: "clear stored token" }),
    ).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(update).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001", {
      upstreamApiKey: "lm-studio-token-fresh",
    });
  });

  it("refuses a non-https URL locally before calling the action", async () => {
    const user = userEvent.setup();
    const { update } = renderModule([
      endpoint({ access: "public_url", publicUrl: "https://old.example.com" }),
    ]);
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const urlInput = screen.getByLabelText("public URL");
    await user.clear(urlInput);
    await user.type(urlInput, "http://insecure.example.com");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "A public server must be reachable over https://.",
    );
    expect(update).not.toHaveBeenCalled();
  });
});

describe("adding a relay server", () => {
  it("sends the port and token, then shows the connector config exactly once", async () => {
    const user = userEvent.setup();
    const { create } = renderModule([]);
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.type(screen.getByLabelText("label"), "workstation");
    await user.selectOptions(screen.getByLabelText("port preset"), "11434");
    await user.type(screen.getByLabelText("server token"), "lm-token-1234");
    await user.click(screen.getByRole("button", { name: "Get connector config" }));

    expect(create).toHaveBeenCalledWith({
      access: "relay",
      label: "workstation",
      localPort: 11434,
      upstreamApiKey: "lm-token-1234",
    });
    const toml = await screen.findByLabelText("connector configuration");
    expect(toml).toHaveValue(CONNECTOR.frpcToml);
    expect(screen.getByText("waiting for connector")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "linux_amd64" })).toHaveAttribute(
      "href",
      CONNECTOR.downloads[0]?.url,
    );
    expect(screen.getByText("./frpc -c frpc.toml")).toBeInTheDocument();
    // The typed token is cleared before the request resolves and never
    // rendered anywhere on the page.
    expect(document.body.textContent).not.toContain("lm-token-1234");
  });

  it("hands over the relay CA the connector has to pin", async () => {
    const user = userEvent.setup();
    renderModule([]);
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.click(screen.getByRole("button", { name: "Get connector config" }));
    expect(await screen.findByLabelText("relay CA certificate")).toHaveValue(CA_PEM);
    expect(
      screen.getByText(/Save this as ge-relay-ca\.pem/),
    ).toBeInTheDocument();
  });

  it("shows a refused clipboard write instead of an unclicked button", async () => {
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
      configurable: true,
    });
    renderModule([]);
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.click(screen.getByRole("button", { name: "Get connector config" }));
    const toml = await screen.findByLabelText("connector configuration");
    await user.click(screen.getAllByRole("button", { name: "Copy" })[0]!);

    expect(await screen.findByRole("alert")).toHaveTextContent("Copy failed");
    expect(screen.getByRole("button", { name: "copy failed" })).toBeInTheDocument();
    // The token stays selectable so it can be copied by hand.
    expect(toml).toHaveAttribute("readonly");
    expect(toml).toHaveValue(CONNECTOR.frpcToml);
  });

  it("confirms a clipboard write that succeeded", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    renderModule([]);
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.click(screen.getByRole("button", { name: "Get connector config" }));
    await screen.findByLabelText("connector configuration");
    await user.click(screen.getAllByRole("button", { name: "Copy" })[0]!);

    expect(writeText).toHaveBeenCalledWith(CONNECTOR.frpcToml);
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("refuses a non-numeric port locally", async () => {
    const user = userEvent.setup();
    const { create } = renderModule([]);
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.clear(screen.getByLabelText("local port"));
    await user.type(screen.getByLabelText("local port"), "http");
    await user.click(screen.getByRole("button", { name: "Get connector config" }));
    expect(screen.getByRole("alert")).toHaveTextContent("between 1 and 65535");
    expect(create).not.toHaveBeenCalled();
  });

  it("explains a no-oped create instead of pretending it worked", async () => {
    const user = userEvent.setup();
    renderModule([], { "endpoints.create": vi.fn(async () => undefined) });
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.click(screen.getByRole("button", { name: "Get connector config" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not available");
  });
});

describe("adding a public server", () => {
  it("requires https and probes right after registering", async () => {
    const user = userEvent.setup();
    const publicEndpoint = endpoint({
      id: "pub",
      access: "public_url",
      publicUrl: "https://models.example.net",
      relayPort: undefined,
    });
    const create = vi.fn(async () => ({ endpoint: publicEndpoint }));
    const { refresh } = renderModule([], { "endpoints.create": create });
    await user.click(screen.getByRole("button", { name: "+ Add server" }));
    await user.click(screen.getByRole("tab", { name: "Public HTTPS URL" }));
    await user.type(screen.getByLabelText("public URL"), "http://models.example.net");
    await user.click(screen.getByRole("button", { name: "Register and probe" }));
    expect(screen.getByRole("alert")).toHaveTextContent("https://");
    expect(create).not.toHaveBeenCalled();

    await user.clear(screen.getByLabelText("public URL"));
    await user.type(screen.getByLabelText("public URL"), "https://models.example.net");
    await user.click(screen.getByRole("button", { name: "Register and probe" }));
    expect(create).toHaveBeenCalledWith({
      access: "public_url",
      publicUrl: "https://models.example.net",
    });
    expect(await screen.findByText(/registered/)).toBeInTheDocument();
    expect(refresh).toHaveBeenCalledWith("pub");
  });
});


describe("declared quantization and server kinds", () => {
  function ggufModel(overrides: Partial<ModelEndpoint["models"][number]> = {}) {
    return {
      ...endpoint().models[0],
      modelId: "lmstudio-community/Muse-Glimmer-30B-GGUF",
      displayName: "Muse-Glimmer-30B-GGUF",
      modelFormat: "gguf",
      ...overrides,
    };
  }

  it("saves a model's sampling through the sampling action", async () => {
    const user = userEvent.setup();
    const { setSampling } = renderModule([
      endpoint({
        models: [
          ggufModel({
            samplingFields: [
              {
                name: "temperature",
                label: "Temperature",
                description: "Randomness of each token choice.",
                kind: "float",
                minimum: 0,
                maximum: 2,
                exclusiveMinimum: false,
                protocols: ["openai_compatible", "anthropic_compatible"],
              },
            ],
          }),
        ],
      }),
    ]);
    await user.click(screen.getByRole("button", { name: "Models" }));
    const form = screen.getByRole("form", {
      name: "Sampling for Muse-Glimmer-30B-GGUF",
    });
    await user.type(within(form).getByLabelText(/Temperature/), "0.6");
    await user.click(within(form).getByRole("button", { name: "Save sampling" }));
    expect(setSampling).toHaveBeenCalledWith(
      expect.any(String),
      expect.stringMatching(/^sh-/),
      { temperature: 0.6 },
    );
  });

  it("keeps a refused sampling save's message on the card after the row is gone", async () => {
    const user = userEvent.setup();
    const refusal = "the gateway did not confirm sampling; refresh the endpoint to restore the model";
    const withSampling = endpoint({
      models: [
        ggufModel({
          samplingFields: [
            {
              name: "temperature",
              label: "Temperature",
              description: "Randomness of each token choice.",
              kind: "float",
              minimum: 0,
              maximum: 2,
              exclusiveMinimum: false,
              protocols: ["openai_compatible", "anthropic_compatible"],
            },
          ],
        }),
      ],
    });
    renderModule([withSampling], {
      "endpoints.setSampling": vi.fn(async () => {
        throw new Error(refusal);
      }),
    });
    await user.click(screen.getByRole("button", { name: "Models" }));
    const form = screen.getByRole("form", {
      name: "Sampling for Muse-Glimmer-30B-GGUF",
    });
    await user.type(within(form).getByLabelText(/Temperature/), "0.6");
    await user.click(within(form).getByRole("button", { name: "Save sampling" }));
    // The server hid the model, so its row and form go; the card keeps the reason.
    expect(await screen.findByRole("alert")).toHaveTextContent(refusal);
  });

  it("declares a quantization for a bare GGUF model through the declared action", async () => {
    const user = userEvent.setup();
    const { declare } = renderModule([endpoint({ models: [ggufModel()] })]);
    await user.click(screen.getByRole("button", { name: "Models" }));
    expect(screen.getByText("quantization required to run")).toBeInTheDocument();
    const form = screen.getByRole("form", {
      name: "Declare quantization for Muse-Glimmer-30B-GGUF",
    });
    const save = within(form).getByRole("button", { name: "Declare" });
    expect(save).toBeDisabled();
    await user.type(within(form).getByLabelText("Quantization"), "ud-iq1_m");
    await user.click(save);
    expect(declare).toHaveBeenCalledWith(
      "1a2b3c4d-0000-4000-8000-000000000001",
      ALIAS,
      "ud-iq1_m",
    );
  });

  it("offers the Declare form for a model whose server stated a rejected build", async () => {
    const user = userEvent.setup();
    renderModule([
      endpoint({
        models: [
          ggufModel({
            modelId: "qwen3",
            displayName: "qwen3",
            modelFormat: null,
            quantizationUnrecognized: true,
          }),
        ],
      }),
    ]);
    await user.click(screen.getByRole("button", { name: "Models" }));
    expect(screen.getByText("quantization required to run")).toBeInTheDocument();
    expect(
      screen.getByRole("form", { name: "Declare quantization for qwen3" }),
    ).toBeInTheDocument();
  });

  it("shows a declared quantization as such and offers to clear it", async () => {
    const user = userEvent.setup();
    const { declare } = renderModule([
      endpoint({
        models: [
          ggufModel({
            quantization: "Q4_K_M",
            declaredQuantization: "Q4_K_M",
            quantizationSource: "declared",
          }),
        ],
      }),
    ]);
    await user.click(screen.getByRole("button", { name: "Models" }));
    expect(screen.getByText("Q4_K_M (declared)")).toBeInTheDocument();
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear declared quantization" }));
    expect(declare).toHaveBeenCalledWith(
      "1a2b3c4d-0000-4000-8000-000000000001",
      ALIAS,
      null,
    );
  });

  it("labels Unsloth Studio and llama.cpp servers by name", () => {
    renderModule([
      endpoint({ serverKind: "unsloth_studio" }),
      endpoint({ id: "1a2b3c4d-0000-4000-8000-000000000002", serverKind: "llamacpp" }),
    ]);
    expect(screen.getByText("Unsloth Studio")).toBeInTheDocument();
    expect(screen.getByText("llama.cpp")).toBeInTheDocument();
  });
});

describe("studio load/unload (ticket 144, studio-load layer 2)", () => {
  function studioModel(overrides: Partial<ModelEndpoint["models"][number]> = {}) {
    return {
      ...endpoint().models[0],
      loadOptions: {
        nativeContextLength: 262144,
        contextLength: 40553,
        parallelSlots: 4,
        ggufVariant: "UD-IQ1_M",
        speculativeDecoding: true,
        serverBuild: "b10840-58670d128",
      },
      ...overrides,
    };
  }

  it("shows the load form only for a Studio model, not a plain LM Studio one", async () => {
    const user = userEvent.setup();
    renderModule([
      endpoint({ serverKind: "unsloth_studio", models: [studioModel()] }),
      endpoint({
        id: "1a2b3c4d-0000-4000-8000-000000000002",
        label: "plain box",
        models: [endpoint().models[0]],
      }),
    ]);
    const toggles = screen.getAllByRole("button", { name: "Models" });
    await user.click(toggles[0]);
    await user.click(toggles[1]);
    expect(screen.getAllByLabelText(/context length/i)).toHaveLength(1);
  });

  it("Load calls endpoints.load with the endpoint id and alias", async () => {
    const user = userEvent.setup();
    const { load } = renderModule([
      endpoint({
        serverKind: "unsloth_studio",
        models: [studioModel({ loaded: false })],
      }),
    ]);
    await user.click(screen.getByRole("button", { name: "Models" }));
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(load).toHaveBeenCalledWith(
      "1a2b3c4d-0000-4000-8000-000000000001",
      ALIAS,
      expect.objectContaining({ contextLength: 40553, lanes: 4 }),
    );
  });

  it("keeps a verified save successful without another endpoint probe", async () => {
    const user = userEvent.setup();
    const refresh = vi.fn().mockRejectedValue(new Error("redundant probe failed"));
    const {load} = renderModule([
      endpoint({serverKind: "unsloth_studio", models: [studioModel({loaded: false})]}),
    ], {"endpoints.refresh": refresh, "endpoints.load": vi.fn().mockResolvedValue({
      state: "loaded", phase: null, fraction: null, bytesLoaded: null, bytesTotal: null,
      error: null, startedAt: null,
    })});
    await user.click(screen.getByRole("button", {name: "Models"}));
    await user.click(screen.getByRole("button", {name: "Save settings"}));
    expect(load).toHaveBeenCalledOnce();
    expect(refresh).not.toHaveBeenCalled();
    expect(screen.queryByText("redundant probe failed")).not.toBeInTheDocument();
  });

  it("reports failed progress reads without a second endpoint probe", async () => {
    vi.useFakeTimers();
    const refresh = vi.fn(async () => {});
    const { load, loadProgress } = renderModule(
      [endpoint({ serverKind: "unsloth_studio", models: [studioModel({ loaded: false })] })],
      {
        "endpoints.refresh": refresh,
        "endpoints.load": vi.fn(async () => ({
          state: "loading" as const,
          phase: null,
          fraction: null,
          bytesLoaded: null,
          bytesTotal: null,
          error: null,
          startedAt: null,
        })),
        "endpoints.loadProgress": vi.fn(async () => {
          throw new Error("network blip");
        }),
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "Models" }));
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    // Without a change, nothing reads before the form's first 2 s sample (#1600).
    await act(async () => { await vi.advanceTimersByTimeAsync(1_999); });
    expect(loadProgress).not.toHaveBeenCalled();
    const [subject] = streamSubjects();
    expect(subject).toMatch(/^endpoints:/);
    // One change's read fails, and its retries after 1, 2 and 4 s fail too.
    await act(async () => { emitChange([subject!]); await vi.advanceTimersByTimeAsync(7_000); });
    expect(load).toHaveBeenCalledTimes(1);
    expect(loadProgress).toHaveBeenCalledTimes(4);
    expect(refresh).not.toHaveBeenCalled();
    expect(screen.getAllByText("network blip").length).toBeGreaterThan(0);
    // The failed load stops sampling, so no read follows without another change.
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(loadProgress).toHaveBeenCalledTimes(4);
  });

  it("Unload only renders once the model is loaded", async () => {
    const user = userEvent.setup();
    renderModule([
      endpoint({
        serverKind: "unsloth_studio",
        models: [studioModel({ loaded: false })],
      }),
    ]);
    await user.click(screen.getByRole("button", { name: "Models" }));
    expect(screen.queryByRole("button", { name: /^unload$/i })).toBeNull();
  });
});


it("shows coarse liveness only for connected relays without a timestamp", /** A Zero relay does not need per-heartbeat writes to report that it is live. */ () => {
  const view = renderModule([endpoint({ lastSeenAt: undefined })]);
  expect(screen.getByText(/seen recently/)).toBeInTheDocument();
  view.unmount();
  renderModule([endpoint({ status: "disconnected", lastSeenAt: undefined })]);
  expect(screen.queryByText(/seen recently/)).not.toBeInTheDocument();
});


it.each([
  ["connected", undefined, "seen recently", "ok"],
  ["disconnected", "2026-12-02T10:57:00Z", "seen 3 min ago", "err"],
] as const)("styles the %s endpoint's seen hint as status separately from its model count", /** Liveness gets the established status colors without changing its readable text. */ (status, lastSeenAt, hint, tone) => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-02T11:00:00Z"));
  renderModule([endpoint({ status, lastSeenAt })]);
  const seen = screen.getByText(new RegExp(hint));
  expect(seen).toHaveClass("rounded-full", `text-${tone}`, `bg-${tone}-dim`);
  expect(seen.className).not.toMatch(/\b(?:border|shadow)\b/);
  expect(screen.getByText("1 model")).toHaveClass("text-faint");
  expect(screen.getByText(hint)).not.toHaveTextContent("1 model");
});


it.each([false, true])("discards loaded or pending history when owner authority changes; pending=%s", /** A new scoped history action hides old rows immediately and never loads itself. */ async (pending) => {
  const oldRow = endpoint({ id: "old", label: "former owner history", status: "revoked", revokedAt: "2026-09-01T00:00:00Z" });
  let finish!: (rows: readonly ModelEndpoint[]) => void;
  const history = vi.fn(/** Defer the first owner's history answer. */ () =>
    new Promise<readonly ModelEndpoint[]>(/** Hold the first owner's optional read. */ (resolve) => { finish = resolve; }));
  const view = renderModule([endpoint()], { "endpoints.listRevoked": history });
  fireEvent.click(screen.getByRole("button", { name: "Show revoked" }));
  if (!pending) {
    await act(/** Deliver history while the first owner is still verified. */ async () => finish([oldRow]));
    expect(screen.getByText("former owner history")).toBeInTheDocument();
  }
  const replacement = vi.fn(/** The replacement owner has no revoked rows. */ async () => []);
  view.rerender(<SelfHostedServers instanceId="sh" config={config()} data={{ endpoints: [endpoint()], agentRoster: roster(true) }}
    actions={{ ...view.moduleActions, "endpoints.listRevoked": replacement }} capabilities={CAPS} />);
  expect(screen.queryByText("former owner history")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Show revoked" })).toBeInTheDocument();
  if (pending) await act(/** A late first-owner result cannot enter the replacement view. */ async () => finish([oldRow]));
  expect(screen.queryByText("former owner history")).not.toBeInTheDocument();
  expect(replacement).not.toHaveBeenCalled();
});

it("wraps the Self-hosted servers header so Add server stays reachable on narrow viewports", () => {
  renderModule([endpoint()]);
  const addButton = screen.getByRole("button", { name: "+ Add server" });
  expect(addButton.closest("header")).toHaveClass("flex-wrap");
});
