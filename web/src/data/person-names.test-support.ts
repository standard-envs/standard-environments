import type { PersonName } from "./person-names-client";

/** A names request answered as `GET /identity/names` does: a row for each requested id that is an account. */
export function answerNames(accounts: ReadonlyMap<string, PersonName>) {
  return /** Answer one request. */ async (userIds: readonly string[]) =>
    new Map([...accounts].filter(/** Keep an account the request named. */ ([userId]) => userIds.includes(userId)));
}
