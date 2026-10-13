export const JUDGE_RATES: Record<string, { label: string; method: string }> = {
  weighted_recall: { label: "Weighted recall", method: "Recorded recall reward: importance-weighted known-bug coverage. This is not a generic LLM judge score." },
  key_recall: { label: "Count recall", method: "Binary known-bug matches divided by known bugs. Every bug counts equally, independently of its importance weight." },
  key_precision: { label: "Key precision", method: "Binary known-bug matches divided by submitted findings. This is an answer-key proxy, not overall finding validity; novel valid findings can be unmatched. Zero submissions or more matches than findings are unavailable." },
  key_f1: { label: "Key F1", method: "2 × key precision × count recall / (key precision + count recall). Count recall is matched bugs / known bugs. Both inputs zero yields zero; missing inputs stay unavailable." },
  weighted_key_f1: { label: "Key F1 · weighted recall", method: "2 × key precision × weighted recall / (key precision + weighted recall). This mixes count precision with importance-weighted recall, so it differs from conventional count-based F1." },
};

/** Known-bug criteria: the plain `recall` dimension, else one namespaced `<step>/recall`; several namespaces stay ambiguous. */
export function answerKeyCriteria<T extends { dimension?: string | null }>(criteria: readonly T[]): T[] {
  const plain = criteria.filter((c) => c.dimension === "recall");
  if (plain.length) return plain;
  const namespaced = criteria.filter((c) => c.dimension?.endsWith("/recall"));
  return new Set(namespaced.map((c) => c.dimension)).size === 1 ? namespaced : [];
}

/** Answer-key metrics use explicit recall and finding counts, never a generic judge score. */
export function judgeMetrics(recall: number | null, submitted: number | null, criteria: { id?: string | null; name?: string | null; value: number | null; status?: string; error?: string | null }[]) {
  const result: Record<string, number | null> = Object.fromEntries(["weighted_recall", "key_recall", "key_precision", "key_f1", "weighted_key_f1", "known_bugs", "matched_bugs", "submitted_findings"].map((key) => [key, null]));
  if (recall == null || !Number.isFinite(recall) || recall < 0 || recall > 1 || submitted == null || !Number.isInteger(submitted) || submitted < 0) return result;
  Object.assign(result, { weighted_recall: recall, submitted_findings: submitted });
  const names = criteria.map((c) => c.id ?? c.name);
  if (!criteria.length || names.some((name) => typeof name !== "string" || !name) || new Set(names).size !== names.length || criteria.some((c) => ![0, 1].includes(c.value!) || c.value == null || c.error || (c.status ?? "scored") !== "scored")) return result;
  const matched = criteria.filter((c) => c.value === 1).length;
  Object.assign(result, { known_bugs: criteria.length, matched_bugs: matched, key_recall: matched / criteria.length });
  if (submitted === 0 || matched > submitted) return result;
  const precision = matched / submitted;
  result.key_precision = precision;
  for (const [key, sensitivity] of [["key_f1", result.key_recall!], ["weighted_key_f1", recall]] as const) result[key] = precision + sensitivity ? 2 * precision * sensitivity / (precision + sensitivity) : 0;
  return result;
}
