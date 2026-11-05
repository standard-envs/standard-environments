import { redirect } from "next/navigation";
import { DEFAULT_APP_PATH } from "@/lib/app-path";

/** Open the docs beside the app instead of replacing its working view. */
export default async function DocsPage() {
  redirect(`${DEFAULT_APP_PATH}?docs=getting-started`);
}
