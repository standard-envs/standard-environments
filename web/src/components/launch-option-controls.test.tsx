import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LaunchOptionControls } from "@/components/launch-option-controls";
import type {
  AgentCatalogModel,
  AgentRosterEntry,
  LaunchOption,
  RunTargetSelection,
} from "@/contracts";

afterEach(cleanup);

const contextWindowOption: LaunchOption = {
  name: "context_window",
  kind: "int",
  choices: [],
  source: "agent_option",
  catalogField: "context_windows",
  required: false,
};

const maxTurnsOption: LaunchOption = {
  name: "max_turns",
  kind: "int",
  choices: [],
  source: "cli_flag",
};

const grokModel: AgentCatalogModel = {
  providerModelId: "grok-4.7",
  harborModelName: "xai/grok-4.7",
  displayName: "Grok 4.7",
  contextLength: 256_000,
  contextWindows: [256_000, 500_000],
  inputModalities: ["text"],
  outputModalities: ["text"],
  supportedParameters: [],
  price: null,
  efforts: ["high"],
  defaultEffort: "high",
  isFree: false,
  available: true,
};

const grokAgent: AgentRosterEntry = {
  name: "grok-build",
  state: "available",
  credentialProvider: "xai",
  credentialKinds: ["oauth_subscription"],
  satisfyingCredentialId: "cred-1",
  satisfyingCredentialSource: "byo_oauth",
  routing: {
    classification: "adapter-routing",
    acceptedProviders: ["xai"],
    credentialChannel: "harbor_env",
    evidenceFreshness: "fresh",
  },
  modelCatalog: {
    state: "credential_derived",
    choices: ["grok-4.7"],
    freshness: "fresh",
    models: [grokModel],
  },
  launchOptions: [contextWindowOption, maxTurnsOption],
};

it("lets a user clear a self-hosted level after an endpoint stops listing it", () => {
  const alias = "sh-00000001-local-demo";
  const target = { harness: "codex", gateway: "litellm" as const, providerModelId: alias };
  const agent: AgentRosterEntry = { ...grokAgent, name: "codex",
    launchOptions: [{ name: "reasoning_effort", kind: "enum", source: "cli_flag",
      catalogField: "efforts", choices: ["high", "low"], gatewayProviders: ["self_hosted"] }] };
  const onChange = vi.fn();
  render(<LaunchOptionControls agent={agent} target={{ ...target, options: { reasoning_effort: "high" } }}
    model={{ ...grokModel, providerModelId: alias, harborModelName: `openai/${alias}`, provider: "self_hosted",
      efforts: [], defaultEffort: undefined }} onChange={onChange} />);
  const select = screen.getByLabelText("codex reasoning effort");
  expect(select).toHaveDisplayValue("high (no longer offered)");
  fireEvent.change(select, { target: { value: "" } });
  expect(onChange).toHaveBeenCalledWith(target);
});

describe("LaunchOptionControls context_window select", () => {
  /** Renders <select> with formatted k labels, catalog contextLength default, and int wire values. */
  it("renders a select with 256k/500k labels, model default from contextLength, and integer wire values", () => {
    const onChange = vi.fn();
    const target: RunTargetSelection = {
      harness: "grok-build",
      providerModelId: "grok-4.7",
      credentialId: "cred-1",
    };

    const { rerender } = render(
      <LaunchOptionControls
        agent={grokAgent}
        target={target}
        model={grokModel}
        onChange={onChange}
      />,
    );

    const select = screen.getByRole("combobox", { name: "grok-build context window" });
    const options = within(select).getAllByRole("option") as HTMLOptionElement[];
    expect(options.map((opt) => [opt.value, opt.textContent])).toEqual([
      ["", "model default (256k)"],
      ["256000", "256k"],
      ["500000", "500k"],
    ]);
    expect(screen.getByRole("spinbutton", { name: "grok-build max turns" })).toBeTruthy();

    fireEvent.change(select, { target: { value: "500000" } });
    expect(onChange).toHaveBeenLastCalledWith({
      ...target,
      options: { context_window: 500_000 },
    });

    rerender(
      <LaunchOptionControls
        agent={grokAgent}
        target={{ ...target, options: { context_window: 500_000 } }}
        model={{ ...grokModel, contextLength: 128_000 }}
        onChange={onChange}
      />,
    );
    const updatedSelect = screen.getByRole("combobox", {
      name: "grok-build context window",
    });
    expect(
      (within(updatedSelect).getAllByRole("option")[0] as HTMLOptionElement).textContent,
    ).toBe("model default (128k)");

    fireEvent.change(updatedSelect, { target: { value: "" } });
    expect(onChange).toHaveBeenLastCalledWith(target);
  });

  /** A retained size a refresh removed stays visible and disabled, so the refusal names what is seen. */
  it("keeps a saved size a refresh removed, disabled, labeled 'no longer offered'", () => {
    const target: RunTargetSelection = {
      harness: "grok-build",
      providerModelId: "grok-4.7",
      credentialId: "cred-1",
      options: { context_window: 500_000 },
    };
    render(
      <LaunchOptionControls
        agent={grokAgent}
        target={target}
        model={{ ...grokModel, contextWindows: [256_000] }}
        onChange={vi.fn()}
      />,
    );

    const select = screen.getByRole("combobox", { name: "grok-build context window" });
    expect(select).toHaveValue("500000");
    const stale = within(select).getByRole("option", {
      name: "500k (no longer offered)",
    });
    expect(stale).toBeDisabled();
    expect(within(select).getByRole("option", { name: "256k" })).toBeTruthy();
  });

  /** A refresh that removes every size still shows the saved size, so it can be cleared. */
  it("keeps a saved size visible when the refresh removed every size", () => {
    const target: RunTargetSelection = {
      harness: "grok-build",
      providerModelId: "grok-4.7",
      credentialId: "cred-1",
      options: { context_window: 500_000 },
    };
    render(
      <LaunchOptionControls
        agent={grokAgent}
        target={target}
        model={{ ...grokModel, contextWindows: [] }}
        onChange={vi.fn()}
      />,
    );

    const select = screen.getByRole("combobox", { name: "grok-build context window" });
    expect(select).toHaveValue("500000");
    const stale = within(select).getByRole("option", {
      name: "500k (no longer offered)",
    });
    expect(stale).toBeDisabled();
  });
});

describe("LaunchOptionControls fixed single effort", () => {
  const effortOption: LaunchOption = {
    name: "reasoning_effort",
    kind: "enum",
    choices: ["high", "low", "medium"],
    source: "cli_flag",
    catalogField: "efforts",
    required: true,
  };
  const flashLow: AgentCatalogModel = {
    ...grokModel,
    providerModelId: "gemini-3.8-flash-low",
    harborModelName: "antigravity/gemini-3.8-flash-low",
    displayName: "gemini-3.8-flash-low",
    efforts: ["low"],
    defaultEffort: undefined,
  };
  const flashBase: AgentCatalogModel = {
    ...flashLow,
    providerModelId: "gemini-3.8-flash",
    harborModelName: "antigravity/gemini-3.8-flash",
    displayName: "Gemini 3.8 Flash",
    efforts: ["high", "medium", "low"],
  };
  const gptOssFolded: AgentCatalogModel = {
    ...grokModel,
    providerModelId: "gpt-oss-120b",
    harborModelName: "openai/gpt-oss-120b",
    displayName: "GPT-OSS 120B",
    efforts: ["medium"],
    defaultEffort: undefined,
  };
  const grokFoldedAgent: AgentRosterEntry = {
    ...grokAgent,
    modelCatalog: {
      state: "credential_derived",
      choices: [gptOssFolded.providerModelId],
      freshness: "fresh",
      models: [gptOssFolded],
    },
    launchOptions: [effortOption],
  };
  const agyAgent: AgentRosterEntry = {
    ...grokAgent,
    name: "antigravity-cli",
    credentialProvider: "antigravity",
    modelCatalog: {
      state: "credential_derived",
      choices: [flashLow.providerModelId, flashBase.providerModelId],
      freshness: "fresh",
      models: [flashLow, flashBase],
    },
    launchOptions: [effortOption],
  };

  it("hides the duplicate prompt when the derived fixed effort matches the model ID, and restores select on switch-away", () => {
    const onChange = vi.fn();
    const target: RunTargetSelection = {
      harness: "antigravity-cli",
      providerModelId: flashLow.providerModelId,
      credentialId: "cred-agy",
      options: { reasoning_effort: "low" },
    };
    const { rerender } = render(
      <LaunchOptionControls agent={agyAgent} target={target} model={flashLow} onChange={onChange} />,
    );
    expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull();
    expect(screen.queryByText("select reasoning effort")).toBeNull();
    expect(onChange).not.toHaveBeenCalled();

    rerender(
      <LaunchOptionControls
        agent={agyAgent}
        target={{ ...target, providerModelId: flashBase.providerModelId, options: undefined }}
        model={flashBase}
        onChange={onChange}
      />,
    );
    const select = screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" });
    expect(within(select).getByRole("option", { name: "select reasoning effort" })).toBeDisabled();
  });

  it("keeps the select for stale incompatible, folded unrelated single-choice, and optional single-choice models", () => {
    const target: RunTargetSelection = {
      harness: "antigravity-cli",
      providerModelId: flashLow.providerModelId,
      credentialId: "cred-agy",
      options: { reasoning_effort: "high" },
    };
    const { rerender } = render(
      <LaunchOptionControls agent={agyAgent} target={target} model={flashLow} onChange={vi.fn()} />,
    );
    const staleSelect = screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" });
    expect(within(staleSelect).getByRole("option", { name: "high (no longer offered)" })).toBeDisabled();

    rerender(
      <LaunchOptionControls
        agent={grokFoldedAgent}
        target={{ harness: "grok-build", providerModelId: gptOssFolded.providerModelId, credentialId: "cred-1" }}
        model={gptOssFolded}
        onChange={vi.fn()}
      />,
    );
    const foldedSelect = screen.getByRole("combobox", { name: "grok-build reasoning effort" });
    expect(within(foldedSelect).getByRole("option", { name: "select reasoning effort" })).toBeDisabled();
    expect(within(foldedSelect).getByRole("option", { name: "medium" })).toBeTruthy();

    rerender(
      <LaunchOptionControls
        agent={{ ...agyAgent, launchOptions: [{ ...effortOption, required: false }] }}
        target={{ ...target, options: undefined }}
        model={flashLow}
        onChange={vi.fn()}
      />,
    );
    const optionalSelect = screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" });
    expect(within(optionalSelect).getByRole("option", { name: "model default" })).toBeTruthy();
  });

  it("shows a removed stale level disabled on a gateway fixed effort and lets selecting low correct it", () => {
    const gwModel: AgentCatalogModel = {
      ...grokModel,
      providerModelId: "openrouter/openai/gpt-6-low",
      harborModelName: "openrouter/openai/gpt-6-low",
      displayName: "openrouter/openai/gpt-6-low",
      provider: "openrouter",
      efforts: ["low"],
      defaultEffort: undefined,
    };
    const gwAgent: AgentRosterEntry = {
      ...grokAgent,
      name: "codex",
      launchOptions: [{ ...effortOption, catalogField: "efforts", gatewayProviders: ["openrouter"] }],
    };
    const target: RunTargetSelection = {
      harness: "codex",
      providerModelId: gwModel.providerModelId,
      gateway: "litellm",
      options: { reasoning_effort: "high" },
    };
    const onChange = vi.fn();
    const { rerender } = render(
      <LaunchOptionControls agent={gwAgent} target={target} model={gwModel} onChange={onChange} />,
    );
    const select = screen.getByRole("combobox", { name: "codex reasoning effort" });
    expect(select).toHaveValue("high");
    expect(within(select).getByRole("option", { name: "high (no longer offered)" })).toBeDisabled();

    fireEvent.change(select, { target: { value: "low" } });
    expect(onChange).toHaveBeenCalledWith({ ...target, options: { reasoning_effort: "low" } });

    rerender(
      <LaunchOptionControls
        agent={gwAgent}
        target={{ ...target, options: { reasoning_effort: "low" } }}
        model={gwModel}
        onChange={onChange}
      />,
    );
    expect(screen.queryByRole("combobox", { name: "codex reasoning effort" })).toBeNull();
  });
});
