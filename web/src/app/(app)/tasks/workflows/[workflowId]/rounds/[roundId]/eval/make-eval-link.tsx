import Link from "next/link";

import { evalFormHref } from "../../../../workflow-addresses";

/** The way to the eval form of one round, small enough for a card about that round to hold. */
export function MakeEvalLink({ workflowId, roundId }: { workflowId: string; roundId: string }) {
  return <Link className="button-secondary" href={evalFormHref(workflowId, roundId)}>Make an eval</Link>;
}
