import { expect, it } from "vitest";

import type { EndpointModel, ModelEndpoint } from "@/contracts";

import { collectTeamModelSettings } from "./team-model-settings";

/** One model a connected server serves, with settings to edit. */
function served(gatewayAlias: string, modelId: string): EndpointModel {
  return { gatewayAlias, modelId, samplingFields: ["temperature"] } as unknown as EndpointModel;
}
const SMALL = served("sh-1a2b3c4d-small", "org/small");
const LARGE = served("sh-1a2b3c4d-large", "org/large");
const ENDPOINT = { id: "box", label: "studio box", status: "connected", models: [SMALL, LARGE] } as unknown as ModelEndpoint;
/** A seat on the server's model with this alias. */
const seat = (providerModelId: string) => ({ harness: "pi", providerModelId, gateway: "litellm" as const });
/** The editors for two teams that share one of the models. */
const editors = (editedElsewhere?: string[]) => collectTeamModelSettings({
  teams: [
    { title: "Alpha", seats: { lead: seat(SMALL.gatewayAlias), worker: seat(LARGE.gatewayAlias) } },
    { title: "Beta", seats: { lead: seat(SMALL.gatewayAlias) } },
  ],
  judgeBackend: "", judgeModel: "", endpoints: [ENDPOINT], studioBindings: new Map(),
  actions: { setSampling: async () => undefined }, disabled: false, editedElsewhere,
}).map(({ model, seats }) => [model.modelId, seats]);

it("gives each model one editor that names every seat on it", () => {
  expect(editors()).toEqual([["org/small", ["Alpha: lead", "Beta: lead"]], ["org/large", ["Alpha: worker"]]]);
});

it("leaves a model to the ordinary agent card that already edits it", () => {
  expect(editors([SMALL.gatewayAlias])).toEqual([["org/large", ["Alpha: worker"]]]);
});
