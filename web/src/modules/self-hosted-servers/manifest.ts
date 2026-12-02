import { z } from "zod";

import { defineModule } from "../types";

export const selfHostedServersConfigSchema = z.object({
  /** Off makes this a read-only inventory, which is what an audit surface
   *  wants. New controls default to the existing behaviour. */
  allowAdd: z.boolean().default(true),
  allowRevoke: z.boolean().default(true),
});

export type SelfHostedServersConfig = z.infer<typeof selfHostedServersConfigSchema>;

export const selfHostedServersManifest = defineModule({
  id: "self-hosted-servers",
  name: "Self-hosted servers",
  description:
    "The caller's own model servers (LM Studio, Ollama, vLLM, LiteLLM) reached through the platform relay or a public HTTPS URL, with the models each one serves. Metadata only — no connector token or upstream key is ever readable back.",
  version: "1.0.0",
  configSchema: selfHostedServersConfigSchema,
  requires: ["endpoints", "agentRoster"],
  writes: [
    "endpoints.listRevoked",
    "endpoints.create",
    "endpoints.revoke",
    "endpoints.update",
    "endpoints.refresh",
    "endpoints.certifyJudge",
    "endpoints.declareQuantization",
    "endpoints.setSampling",
    "endpoints.load",
    "endpoints.unload",
    "endpoints.loadProgress",
  ],
  load: () => import("./module"),
});
