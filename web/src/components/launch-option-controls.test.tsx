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
