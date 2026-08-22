import { z } from "zod";

import { defineModule } from "../types";

export const instructionEditorConfigSchema = z.object({
  /** Section heading. Defaults to the prototype's wording. */
  label: z.string().default("Instruction"),
  minRows: z.number().int().min(3).max(40).default(7),
  /** Show the canary-GUID / render-source footnote from the prototype. */
  showProvenanceHint: z.boolean().default(true),
  placeholder: z.string().default("Describe the work the agent must do…"),
});

export type InstructionEditorConfig = z.infer<typeof instructionEditorConfigSchema>;

export const instructionEditorManifest = defineModule({
  id: "instruction-editor",
  name: "Instruction",
  description:
    "Edits the task instruction with autosave and an unsaved-changes guard.",
  version: "1.0.0",
  configSchema: instructionEditorConfigSchema,
  requires: ["authoringDocument"],
  writes: ["authoringDocument.setInstruction"],
  load: () => import("./module"),
});
