import { expect, it } from "vitest";

import { accountSourceHeaders } from "./account-source";

const SOURCE = "se_source=1.utm_source=test&referring_site=https%3A%2F%2Fnews.example";

/** The header's fields, or null when none is sent. */
function sent(cookies: string) {
  const header = accountSourceHeaders(cookies)["X-GE-Analytics"];
  return header === undefined ? null : Object.fromEntries(new URLSearchParams(header));
}

it("passes on Allow with Google's visitor ID and where the person came from", () => {
  expect(sent(`_ga=GA1.1.1234567890.1700000000; se_consent=1.allow; ${SOURCE}; wos-session=PRIVATE`)).toEqual({
    choice: "allow", client_id: "1234567890.1700000000", utm_source: "test", referring_site: "https://news.example",
  });
});

it("passes on Allow with no visitor ID while Google is not loaded or its cookie is unreadable", () => {
  expect(sent(`se_consent=1.allow; ${SOURCE}`)).not.toHaveProperty("client_id");
  expect(sent(`se_consent=1.allow; _ga=nonsense; ${SOURCE}`)).not.toHaveProperty("client_id");
});

it("passes on No thanks alone, whatever cookies are left", () => {
  expect(sent(`_ga=GA1.1.1.2; se_consent=1.deny; ${SOURCE}`)).toEqual({ choice: "deny" });
});

it.each([
  ["no choice was made", `_ga=GA1.1.1.2; ${SOURCE}`],
  ["the choice is an older version", `se_consent=0.allow; ${SOURCE}`],
  ["the browser is one of our agents, which gets no source cookie", "se_consent=1.allow; _ga=GA1.1.1.2"],
])("sends nothing when %s", (_, cookies) => {
  expect(sent(cookies)).toBeNull();
});

it("does not let a source cookie name its own choice or visitor", () => {
  const forged = "se_source=1.choice=deny&client_id=9.9&utm_source=test";
  expect(sent(`se_consent=1.allow; ${forged}`)).toEqual({ choice: "allow", utm_source: "test" });
});
