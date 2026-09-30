import { redirect } from "next/navigation";

import { DEFAULT_APP_PATH } from "@/lib/app-path";

/** Every page needs a session under WorkOS; the app layout sends a signed-out visitor to sign-in. */
export default async function Home() {
  redirect(DEFAULT_APP_PATH);
}
