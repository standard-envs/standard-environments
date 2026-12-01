import { z } from "zod";

import rawRegistry from "./taxonomy-registry.json";

export interface TaxonomyAxis {
  readonly axis: string;
  readonly maxSelections: number;
  readonly requiresPrimary: boolean;
  readonly terms: readonly { readonly key: string; readonly label: string; readonly definition: string }[];
}

export interface TaxonomyRegistry {
  readonly version: string;
  readonly axes: readonly TaxonomyAxis[];
}

/** Shared Zod wire contract for `GET /custom-benchmarks/taxonomy` and the bundled JSON registry. */
export const taxonomyWireSchema = z.object({
  version: z.string(),
  axes: z.array(
    z.object({
      axis: z.string(),
      max_selections: z.number().int().positive(),
      requires_primary: z.boolean(),
      terms: z.array(
        z.object({ key: z.string(), label: z.string(), definition: z.string() }),
      ),
    }),
  ),
});

export type RawTaxonomyRegistry = z.infer<typeof taxonomyWireSchema>;

/** Normalize snake_case API/bundled taxonomy payloads into `TaxonomyRegistry`. */
export function normalizeTaxonomyRegistry(raw: RawTaxonomyRegistry): TaxonomyRegistry {
  return {
    version: raw.version,
    axes: raw.axes.map(
      /** Normalize snake_case axis metadata into UI taxonomy fields. */
      (axis) => ({
        axis: axis.axis,
        maxSelections: axis.max_selections,
        requiresPrimary: axis.requires_primary,
        terms: axis.terms.map(
          /** Copy controlled term labels and definitions into plain objects. */
          ({ key, label, definition }) => ({ key, label, definition }),
        ),
      }),
    ),
  };
}

/** Bundled custom-benchmark taxonomy registry matching `GET /custom-benchmarks/taxonomy`. */
export const BUNDLED_TAXONOMY_REGISTRY: TaxonomyRegistry = normalizeTaxonomyRegistry(rawRegistry);
