// The contact form's SMTP sender: the settings it needs, what it hands the mailer, and how failures surface.
// Test callbacks take no docstring: each test's title says what it checks, as in landing-build.test.mjs.
import assert from "node:assert/strict";
import { test } from "node:test";
import { sendOnce, smtpSender } from "../worker/smtp.ts";

const settings = { SMTP_HOST: "smtp.gmail.com", SMTP_USER: "info@general-environments.ai", SMTP_PASSWORD: "app-password" };
const message = {
  from: { email: "info@general-environments.ai", name: "General Environments contact form" },
  to: "info@general-environments.ai",
  replyTo: { email: "ada@example.com", name: "Ada Lovelace" },
  subject: "[Platform access request] Ada Lovelace",
  text: "Name: Ada Lovelace",
};

test("a message logs in to the mailbox over TLS on 465 and keeps the visitor as reply-to", async () => {
  const calls = [];
  await smtpSender(settings, /** Records the server and message instead of sending. */ async (server, email) => void calls.push({ server, email })).send(message);
  assert.deepEqual(calls, [{
    server: { host: "smtp.gmail.com", port: 465, secure: true, startTls: false, credentials: { username: "info@general-environments.ai", password: "app-password" }, authType: "plain" },
    email: { from: message.from, to: message.to, reply: message.replyTo, subject: message.subject, text: message.text },
  }]);
});

test("a leftover SMTP_PORT cannot move the login off 465, the one port that opens with TLS", async () => {
  const calls = [];
  await smtpSender({ ...settings, SMTP_PORT: "587" }, /** Records the server settings instead of connecting. */ async (server) => void calls.push(server)).send(message);
  assert.equal(calls[0].port, 465);
  assert.equal(calls[0].secure, true);
  assert.equal(calls[0].startTls, false);
});

test("quotes in the visitor's name cannot close the Reply-To display name and add an address", async () => {
  const calls = [];
  const name = 'X" <victim@example.com>, "X\\';
  await smtpSender(settings, /** Records the message instead of sending. */ async (_server, email) => void calls.push(email))
    .send({ ...message, replyTo: { email: "ada@example.com", name } });
  assert.deepEqual(calls[0].reply, { email: "ada@example.com", name: "X <victim@example.com>, X" });
});

test("the SMTP session is closed after a send, and after a send that fails", async () => {
  const closed = [];
  const refusal = new Error("Failed send email body: 552 too large");
  const mailer = {
    /** Opens a stand-in session whose send fails when told to. */
    async connect() {
      return {
        /** Sends, or fails with the refusal for the "fail" subject. */
        async send(email) {
          if (email.subject === "fail") throw refusal;
        },
        /** Records that the session closed. */
        async close() {
          closed.push(true);
        },
      };
    },
  };
  await sendOnce(mailer, {}, { subject: "ok" });
  await assert.rejects(sendOnce(mailer, {}, { subject: "fail" }), (error) => error === refusal);
  assert.equal(closed.length, 2);
});

test("the form stays unconfigured until host, user and password are all set", () => {
  for (const missing of ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"]) {
    assert.equal(smtpSender({ ...settings, [missing]: "" }), undefined, missing);
  }
});

test("a 552 reply to the body becomes the too-large refusal; other failures pass through unchanged", async () => {
  const tooLarge = smtpSender(settings, /** Fails the way Gmail refuses an oversized body. */ async () => {
    throw new Error("Failed send email body: 552-5.3.4 Your message exceeded Google's message size limits.");
  });
  await assert.rejects(tooLarge.send(message), { code: "E_CONTENT_TOO_LARGE" });
  const login = new Error("Failed to plain authentication: 535-5.7.8 Username and Password not accepted.");
  const refused = smtpSender(settings, /** Fails the way Gmail refuses a bad app password. */ async () => {
    throw login;
  });
  await assert.rejects(refused.send(message), (error) => error === login);
});
