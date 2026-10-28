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

/** A sender whose transport fails with the given error. */
const failingWith = (error) => smtpSender(settings, /** Fails with the given error instead of sending. */ async () => {
  throw error;
});

test("a 552 reply to the body becomes the too-large refusal", async () => {
  await assert.rejects(
    failingWith(new Error("Failed send email body: 552-5.3.4 Your message exceeded Google's message size limits.")).send(message),
    { code: "E_CONTENT_TOO_LARGE" },
  );
});

test("a 5xx refusal such as a rejected login becomes the no-retry refusal and keeps the server's reply", async () => {
  // Gmail's reply to the production login on 2026-10-28, as worker-mailer reported it.
  const login = new Error("Failed to plain authentication: 535-5.7.8 Username and Password not accepted. For more information, go to\r\n535 5.7.8  https://support.google.com/mail/?p=BadCredentials 00721157ae682-8b19e636170sm34335817b3.42 - gsmtp\r\n");
  await assert.rejects(failingWith(login).send(message), (error) => error.code === "E_SEND_REFUSED" && error.cause === login);
  const sender = new Error("Invalid MAIL FROM: <info@general-environments.ai> 553 5.7.1 Sender address rejected");
  await assert.rejects(failingWith(sender).send(message), { code: "E_SEND_REFUSED" });
});

test("a 4xx reply or a dropped connection passes through unchanged, so the form offers a retry", async () => {
  for (const transient of [new Error("Failed to plain authentication: 454 4.7.0 Too many login attempts, please try again later."), new Error("Socket timeout!")]) {
    await assert.rejects(failingWith(transient).send(message), (error) => error === transient);
  }
});
