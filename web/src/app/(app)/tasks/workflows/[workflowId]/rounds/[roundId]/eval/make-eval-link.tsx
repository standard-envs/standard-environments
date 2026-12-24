import Link from "next/link";

import { evalFormHref } from "../../../../workflow-addresses";

// Review note: nothing renders this yet, on purpose. The round's card that shows it is the next pull request.
/** The way to the eval form of one round, small enough for a card about that round to hold. */
export function MakeEvalLink({ workflowId, roundId }: { workflowId: string; roundId: string }) {
  return <Link className="button-secondary" href={evalFormHref(workflowId, roundId)}>Make an eval</Link>;
}
