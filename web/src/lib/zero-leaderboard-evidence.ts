"use client";

import { useMemo, useState } from "react";
import { evidencePartsArgs } from "../../../services/zero/src/queries";
import { evidenceSchema, type BenchmarkLeaderboardPage, type BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";
import { useIdentity } from "./identity";
import { GROUPING_ROWS } from "./leaderboard-grouping";
import { ZERO_PENDING } from "./zero-connection";
import { useZeroRows, zeroReadQueries } from "./zero-reads";

export type EvidenceDemand = "all" | "first" | readonly string[];
type Row = BenchmarkLeaderboardRow & { model_group_id?: string };
type Expected = { part: string; count: number; digest?: string | null };
type Request = { ref: NonNullable<Row["evidence_ref"]>; expected: Expected[] };
type Samples = { part: string; evidence: Row["evidence"] };

/** Check the tuple's identity as well as the version and namespace checked by the query. */
function matchesRow(row: Row) {
  if (!row.evidence_part) return true;
  try {
    return JSON.parse(row.evidence_part)[2] === (row.model_group_id ?? row.configuration_id);
  } catch { return false; }
}

/** Open one version's parts and report an incomplete set as a loss to the listener-scoped reader. */
const openEvidence: Parameters<typeof useZeroRows<Samples>>[1] = (zero, id) => {
  const {ref, expected}: Request = JSON.parse(id);
  const view = zero.materialize(zeroReadQueries.leaderboards.evidenceParts({...ref, parts: expected.map(item => item.part)}), {ttl: 0});
  return {
    /** Validate the whole set before exposing any attempts, regardless of delivery order. */
    addListener: listener => view.addListener((rows, result) => {
      if (result !== "complete") return;
      const byName = new Map(rows.map(row => [row.part, row]));
      const samples: Samples[] = [];
      for (const {part, digest, count} of expected) {
        const row = byName.get(part);
        if (row?.boardId !== ref.boardId || (digest !== undefined && digest !== null && row.digest !== digest)) return listener([], result);
        const parsed = evidenceSchema.safeParse(row.content);
        if (!parsed.success || parsed.data.length !== count) return listener([], result);
        samples.push({part, evidence: parsed.data});
      }
      listener(rows.length === expected.length ? samples : [], result);
    }),
    /** Release the batch on selection change or unmount. */
    destroy: () => view.destroy(),
  };
};

/** Samples have already passed through evidenceSchema in the view. */
const pickSamples = (row: Samples) => row;

/** Restore one complete cut for Analyze or just the requested rows for the Metrics handoff. */
export function useZeroLeaderboardEvidence<P extends BenchmarkLeaderboardPage>(page: P | undefined, demand?: EvidenceDemand, storedRow?: object) {
  const { identity } = useIdentity();
  const selection = JSON.stringify(demand);
  // A recut shares its source row. A replacement, including a same-stamp edit, retires every prior offset.
  const source = page && (storedRow ?? page);
  const [visited, setVisited] = useState({source, pages: new Map<number, BenchmarkLeaderboardPage>()});
  if (visited.source !== source || (page && visited.pages.get(page.offset) !== page)) {
    const pages = new Map(visited.source === source ? visited.pages : []);
    if (page) pages.set(page.offset, page);
    setVisited({source, pages});
  }
  const request = useMemo(() => {
    if (!page || !selection || (page.offset > 0 && !page.items.length)) return;
    const wanted: EvidenceDemand = JSON.parse(selection);
    const ranked = Array.isArray(wanted) ? [...visited.pages.values()].flatMap(cut => cut.items) : page.items;
    // Model groups already include every unfinished group in items.
    const rows: Row[] = ranked.length && "model_group_id" in ranked[0] ? ranked : [...ranked, ...page.incomplete];
    const ref = rows[0]?.evidence_ref;
    const names = rows.flatMap(row => row.evidence_part ? [row.evidence_part] : []);
    if (names.length && (!ref || !evidencePartsArgs.safeParse({...ref, parts: names}).success || !rows.every(matchesRow))) return;
    let selected = rows;
    if (wanted === "first") selected = rows.slice(0, 1);
    else if (wanted !== "all") selected = rows.filter(row => wanted.includes(row.model_group_id
      ? GROUPING_ROWS.models.rowId(row.model_group_id) : GROUPING_ROWS.standard.rowId(row.configuration_id)));
    const expected: Expected[] = [];
    for (const row of selected) {
      if (row.evidence_count === undefined || row.evidence_count === row.evidence.length) continue;
      if (!row.evidence_part || row.evidence.length || !ref || row.evidence_ref?.boardId !== ref.boardId
        || row.evidence_ref.pageId !== ref.pageId || row.evidence_ref.readerBenchmarkId !== ref.readerBenchmarkId) return;
      expected.push({part: row.evidence_part, count: row.evidence_count, digest: row.evidence_digest});
    }
    const id = expected.length ? JSON.stringify({ref, expected, selection, viewer: [identity.userId, identity.role],
      cut: [page.group_id, page.partition_id, page.revision, page.offset, page.limit]}) : undefined;
    return {id, selected, all: wanted === "all", covered: ranked.length >= page.total};
  }, [page, selection, identity.userId, identity.role, visited]);
  const samples = useZeroRows(request?.id, openEvidence, pickSamples, !!request?.id, {scopeToListener: true, read: "leaderboards.evidenceParts"});
  return useMemo(() => {
    if (!request || !page) return {};
    if (request.id && !Array.isArray(samples)) return samples === ZERO_PENDING ? {pending: true} : {lostAt: samples?.zeroReadRevokedAt};
    const byName = new Map(Array.isArray(samples) ? samples.map(item => [item.part, item.evidence]) : []);
    /** Keep inline and known-empty rows intact. */
    const fill = (row: Row) => {
      const evidence = row.evidence_part && byName.get(row.evidence_part);
      return evidence ? {...row, evidence} : row;
    };
    return request.all ? {complete: {...page, items: page.items.map(fill), incomplete: page.incomplete.map(fill)}}
      : {selected: request.selected.map(fill), covered: request.covered};
  }, [request, page, samples]);
}
