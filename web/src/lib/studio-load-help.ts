/**
 * What each Unsloth Studio load field does and what to type in it. Values are those
 * Studio's `/v1/load` schema and llama-server's help listed on 2026-10-04; fields stay free text.
 */

export interface LoadFieldHelp {
  label: string;
  what: string;
  enter: string;
  note?: string;
  /** Known values, offered as suggestions. */
  values?: readonly string[];
}

export const STUDIO_LOAD_HELP = {
  contextLength: {
    label: "Context length",
    what: "How many tokens of prompt and reply the model keeps in view. A larger window fits longer tasks and uses more memory.",
    enter: "a whole number of tokens, 1024 or more, up to the model's native maximum",
  },
  lanes: {
    label: "Lanes",
    what: "How many requests the model answers at the same time, so that many trials can run in parallel. Studio may start fewer to fit the GPU.",
    enter: "a whole number, 1 to 64",
    note: "All lanes share one context length. One request can use all of it; requests that together need more take turns.",
  },
  ggufVariant: {
    label: "GGUF variant",
    what: "Which quantized build of the model to load. Smaller builds use less memory and lose some quality.",
    enter: "the variant name as the model repo lists it, such as Q4_K_M",
  },
  cacheTypeKv: {
    label: "KV cache type",
    what: "The number format of the model's attention cache. A smaller type saves memory at long context for a small loss of quality.",
    enter: "one type name, such as q8_0",
    note: "Blank uses f16, llama.cpp's default.",
    values: ["f32", "f16", "bf16", "q8_0", "q5_1", "q5_0", "q4_1", "q4_0", "iq4_nl"],
  },
  speculativeType: {
    label: "Speculative decoding",
    what: "A faster way to generate: a cheap draft guesses the next tokens and the model checks them, which speeds replies up without changing the model.",
    enter: "auto to let Studio pick the best method the model supports, off to disable it, or one method by name",
    note: "Blank leaves Studio's default. GGUF models only.",
    values: ["auto", "off", "mtp", "dspark", "dflash", "ngram", "mtp+ngram"],
  },
  gpuMemoryMode: {
    label: "GPU memory mode",
    what: "Who decides how the model is placed on the GPUs. With auto, Studio picks the GPUs and shrinks the context to fit. With manual, placement is left to llama.cpp.",
    enter: "auto or manual",
    note: "Blank means auto.",
    values: ["auto", "manual"],
  },
  extraArgs: {
    label: "Extra arguments",
    what: "Other llama-server flags to start the model with. Sampling flags such as --temp have no effect on runs here; set Sampling on the model instead.",
    enter: "one per line: the flag on one line and its value on the next, such as --seed then 42",
    note: "Flags Studio manages itself (model, port, context length, GPU placement) are refused. What you enter is recorded on each run. You and the platform's admins see it on your runs; everyone else sees only a fingerprint that tells one set of arguments from another.",
  },
} as const satisfies Record<string, LoadFieldHelp>;
