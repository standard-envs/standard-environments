import { fireEvent, within } from "@testing-library/react";
import { vi } from "vitest";

import { CREDENTIAL_ID, OTHER_CREDENTIAL_ID, model, openRouterAgent } from "@/components/agent-selector.test-support";
import * as api from "@/data/client";
import { stubAgentRoster } from "@/data/roster.test-support";

export const login = { credential_id: CREDENTIAL_ID, kind: "oauth_subscription", provider: "openai", label: "Personal" };
export const key = { credential_id: OTHER_CREDENTIAL_ID, kind: "api_key", provider: "deepseek", label: "Lab" };

/** A native sign-in and a separate key whose full account list is missing from the roster. */
export function offerModels() {
  const native = openRouterAgent("codex", [model("gpt-6.2-sol")]);
  stubAgentRoster({ items: [{
    ...native,
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription"],
    satisfyingCredentialSource: "byo_oauth",
    credentialChoices: [{
      credentialId: login.credential_id, label: login.label, kind: "oauth_subscription", source: "byo_oauth",
      preferred: true, provider: "openai", modelCatalog: native.modelCatalog,
    }],
    modelRoutes: [{ credentialId: key.credential_id, provider: "deepseek", gateway: "litellm",
      catalog: { state: "credential_derived", choices: [], truncated: true } }],
  }] });
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
    freshness: "fresh", total: 1, items: [{
      ...model("deepseek-v4-pro"), provider: "deepseek", harborModelName: "deepseek/deepseek-v4-pro",
      displayName: "deepseek-v4-pro", efforts: ["low"],
    }],
  });
  return { cli: "codex", credentials: [key, login], default_id: login.credential_id, default_problem: null };
}

/** Pick an option in the popover belonging to this model button. */
export function chooseModel(button: HTMLElement, name: string) {
  fireEvent.click(button);
  const panel = document.getElementById(button.getAttribute("aria-controls")!)!;
  fireEvent.click(within(panel).getByRole("option", { name }));
}
