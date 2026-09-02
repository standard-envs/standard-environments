import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type {
  AgentRosterEntry,
  EndpointConnector,
  ModelEndpoint,
} from "@/contracts";

import type { ActionMap, ModuleCapabilities } from "../types";
import SelfHostedServers from "./module";
import { selfHostedServersConfigSchema } from "./manifest";
import type { SelfHostedServersConfig } from "./manifest";

/**
 * The module's own behaviour. As with the credential vault, the load-bearing
 * point is a negative one: the only secret that ever passes through here is
 * the connector configuration from the create call, and it is rendered from
 * component state exactly once, never from `data`.
 */

const CAPS: ModuleCapabilities = { canWrite: true, canReview: true, isAdmin: true };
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
        judgeCertified: false,
        judgeCertificationReason: "empty content from a thinking model",
        seenAt: "2026-09-02T10:00:00Z",
      },
    ],
    ...overrides,
  };
}

const CONNECTOR: EndpointConnector = {
  frpcToml:
    'serverAddr = "relay.example.com"\nserverPort = 7000\n\n[[proxies]]\nname = "1a2b3c4d.models"\nremotePort = 20000\nmetadatas.token = "tok-shown-once"\n',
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
  const revoke = actions["endpoints.revoke"] ?? vi.fn(async () => {});
  const refresh = actions["endpoints.refresh"] ?? vi.fn(async () => {});
  const certify = actions["endpoints.certifyJudge"] ?? vi.fn(async () => {});
  const result = render(
    <SelfHostedServers
      instanceId="sh"
      config={config(overrides)}
      data={{ endpoints, agentRoster }}
      actions={{
        "endpoints.create": create,
        "endpoints.revoke": revoke,
        "endpoints.refresh": refresh,
        "endpoints.certifyJudge": certify,
      }}
      capabilities={CAPS}
    />,
  );
  return { ...result, create, revoke, refresh, certify };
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

  it("hides revoked servers until asked", async () => {
    const user = userEvent.setup();
    renderModule([
      endpoint(),
      endpoint({ id: "old", label: "old box", status: "revoked", revokedAt: "2026-09-01T00:00:00Z" }),
    ]);
    expect(screen.queryByText("old box")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Show revoked (1)" }));
    expect(screen.getByText("old box")).toBeInTheDocument();
  });
});

describe("what the servers panel does", () => {
  it("refreshes, revokes, and certifies through the declared actions", async () => {
    const user = userEvent.setup();
    const { refresh, revoke, certify } = renderModule();
    await user.click(screen.getByRole("button", { name: "Refresh models" }));
    expect(refresh).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001");
    await user.click(screen.getByRole("button", { name: "Models" }));
    await user.click(screen.getByRole("button", { name: "Certify as judge" }));
    expect(certify).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001", ALIAS);
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(revoke).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001");
  });

  it("surfaces a failed action's message verbatim", async () => {
    const user = userEvent.setup();
    renderModule([endpoint()], {
      "endpoints.refresh": vi.fn(async () => {
        throw new Error("public host resolved to a private address");
      }),
    });
    await user.click(screen.getByRole("button", { name: "Refresh models" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "public host resolved to a private address",
    );
  });

  it("offers no add or revoke controls when the config turns them off", () => {
    renderModule([endpoint()], {}, { allowAdd: false, allowRevoke: false });
    expect(screen.queryByRole("button", { name: "+ Add server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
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
