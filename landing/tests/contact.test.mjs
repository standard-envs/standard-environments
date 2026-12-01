// The contact endpoint: one email per passing submission, clear refusals, nothing sent otherwise.
import assert from "node:assert/strict";
import { test } from "node:test";
import { handleContact } from "../worker/contact.ts";

/** Builds an env whose send binding records every call, optionally failing like a binding error. */
function envWith({ sendFails = false, failCode = "E_DELIVERY_FAILED" } = {}) {
  const sent = [];
  return {
    sent,
    env: {
      TURNSTILE_SECRET: "secret",
      CONTACT_TO: "inbox@example.com",
      CONTACT_FROM: "contact@standardenvs.com",
      SITE_NAME: "Standard Environments",
      CONTACT_EMAIL: {
        async send(message) {
          if (sendFails) throw Object.assign(new Error("delivery failed"), { code: failCode });
          sent.push(message);
          return { messageId: "m-1" };
        },
      },
    },
  };
}

/** A Turnstile siteverify stand-in answering with the given success flag. */
const turnstile = (success) => async () => new Response(JSON.stringify({ success, "error-codes": success ? [] : ["invalid-input-response"] }));

/** A form POST shaped like the contact page's submission. */
function submission(fields = {}) {
  const form = new FormData();
  const values = { name: "Ada Lovelace", email: "ada@example.com", organization: "Analytical Engines", type: "workflow", message: "Build us a review workflow.", "cf-turnstile-response": "token", ...fields };
  for (const [k, v] of Object.entries(values)) if (v !== undefined) form.set(k, v);
  return new Request("https://standardenvs.com/api/contact", { method: "POST", body: form, headers: { "cf-connecting-ip": "203.0.113.7" } });
}

test("a valid submission sends one email with the request type in the subject and the visitor as reply-to", async () => {
  const { env, sent } = envWith();
  const res = await handleContact(submission(), env, turnstile(true));
  assert.equal(res.status, 200);
  assert.equal((await res.json()).status, "sent");
  assert.equal(sent.length, 1);
  assert.match(sent[0].subject, /^\[Workflow build request\] Ada Lovelace, Analytical Engines$/);
  assert.deepEqual(sent[0].replyTo, { email: "ada@example.com", name: "Ada Lovelace" });
  assert.equal(sent[0].to, "inbox@example.com");
  assert.deepEqual(sent[0].from, { email: "contact@standardenvs.com", name: "Standard Environments contact form" });
  assert.match(sent[0].text, /Build us a review workflow\./);
});

test("a failing Turnstile check is refused and sends nothing", async () => {
  const { env, sent } = envWith();
  const res = await handleContact(submission(), env, turnstile(false));
  assert.equal(res.status, 403);
  assert.deepEqual(await res.json(), { status: "refused", field: "check", message: "The spam check did not pass. Complete it again, then send." });
  assert.equal(sent.length, 0);
});

test("a malformed email or a missing message is refused naming the field, and sends nothing", async () => {
  for (const [fields, field] of [[{ email: "ada@" }, "email"], [{ message: "  " }, "message"], [{ type: "other" }, "type"], [{ name: "" }, "name"]]) {
    const { env, sent } = envWith();
    let verified = false;
    const res = await handleContact(submission(fields), env, async (...args) => ((verified = true), turnstile(true)(...args)));
    assert.equal(res.status, 400);
    assert.equal((await res.json()).field, field);
    assert.equal(sent.length, 0);
    assert.equal(verified, false, "fields are checked before Turnstile is called");
  }
});

/** Reject email characters the mail transport only removes from display names. */
test("quotes and backslashes in email are refused before verification", /** Refuse malformed local parts before the spam check. */ async () => {
  for (const email of ['ada"@example.com', "ada\\@example.com"]) {
    const { env, sent } = envWith();
    let verified = false;
    const res = await handleContact(submission({ email }), env, /** Record whether verification was reached. */ async () => { verified = true; return Response.json({ success: true }); });
    assert.equal(res.status, 400);
    assert.equal((await res.json()).field, "email");
    assert.deepEqual(sent, []);
    assert.equal(verified, false);
  }
});

test("a request type inherited from Object.prototype is refused, not mailed", async () => {
  for (const type of ["constructor", "toString", "__proto__"]) {
    const { env, sent } = envWith();
    const res = await handleContact(submission({ type }), env, turnstile(true));
    assert.equal(res.status, 400, type);
    assert.equal((await res.json()).field, "type");
    assert.equal(sent.length, 0);
  }
});

test("a send-binding failure returns try-again", async () => {
  const { env } = envWith({ sendFails: true });
  const res = await handleContact(submission(), env, turnstile(true));
  assert.equal(res.status, 502);
  assert.equal((await res.json()).status, "retry");
});

test("a send the mail server refuses outright names the inbox to write to, instead of offering a retry", async () => {
  const { env } = envWith({ sendFails: true, failCode: "E_SEND_REFUSED" });
  const res = await handleContact(submission(), env, turnstile(true));
  assert.equal(res.status, 503);
  assert.deepEqual(await res.json(), { status: "unavailable", message: "The contact form cannot send messages right now. Email inbox@example.com instead." });
});

test("a message too large for email is refused on the message field, not offered a retry", async () => {
  const { env } = envWith({ sendFails: true, failCode: "E_CONTENT_TOO_LARGE" });
  const res = await handleContact(submission(), env, turnstile(true));
  assert.equal(res.status, 400);
  assert.deepEqual(await res.json(), { status: "refused", field: "message", message: "This message is too long to send by email. Shorten it, then send again." });
});

test("line breaks in the name cannot add headers to the subject", async () => {
  const { env, sent } = envWith();
  await handleContact(submission({ name: "Ada\r\nBcc: someone@example.com" }), env, turnstile(true));
  assert.doesNotMatch(sent[0].subject, /[\r\n]/);
});

test("GET is not a form handler, and an unconfigured endpoint says so instead of sending", async () => {
  const { env } = envWith();
  const get = await handleContact(new Request("https://standardenvs.com/api/contact"), env, turnstile(true));
  assert.equal(get.status, 405);
  const res = await handleContact(submission(), { ...env, CONTACT_TO: "" }, turnstile(true));
  assert.equal(res.status, 503);
  assert.equal((await res.json()).status, "unavailable");
});

test("valid quoted local parts remain valid reply-to addresses", /** Preserve quoted addresses through the handler. */ async () => {
  for (const email of ['"ada"@example.com', '"ada\\"lovelace"@example.com']) {
    const { env, sent } = envWith();
    const res = await handleContact(submission({ email }), env, turnstile(true));
    assert.equal(res.status, 200);
    assert.equal(sent[0].replyTo.email, email);
  }
});

test("malformed quoted emails cannot break the reply-to header", /** Refuse malformed addresses before sending. */ async () => {
  for (const email of ['"ada@example.com', 'ada"@example.com', 'ada\\@example.com', 'ada>@example.com', '"ada"<>@example.com', 'ada,other@example.com', 'ada;other@example.com']) {
    const { env, sent } = envWith();
    const res = await handleContact(submission({ email }), env, turnstile(true));
    assert.equal(res.status, 400, email);
    assert.equal(sent.length, 0);
  }
});
