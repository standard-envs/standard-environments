import { redirect } from "next/navigation";

/** Preserve old library links after the harness rename. */
export default function AgentsPage() {
  return redirect("/harnesses");
}
