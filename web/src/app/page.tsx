import { redirect } from "next/navigation";

import { workosEnabled } from "@/lib/auth-config";

export default async function Home() {
  if (workosEnabled()) {
    const { withAuth } = await import("@workos-inc/authkit-nextjs");
    if (!(await withAuth()).user) redirect("/benchmarks");
  }
  redirect("/tasks");
}
