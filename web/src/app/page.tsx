import { redirect } from "next/navigation";

/** Every page needs a session under WorkOS; the app layout sends a signed-out visitor to sign-in. */
export default async function Home() {
  redirect("/tasks");
}
