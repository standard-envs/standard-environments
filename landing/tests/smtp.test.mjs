// The contact form's SMTP sender: the settings it needs, what it hands the mailer, and how failures surface.
// Transport stand-ins (async arrows) take no docstring: each test's title says what it plays.
import assert from "node:assert/strict";
import { test } from "node:test";
import { smtpSender } from "../worker/smtp.ts";

const settings = { SMTP_HOST: "smtp.gmail.com", SMTP_PORT: "465", SMTP_USER: "info@general-environments.ai", SMTP_PASSWORD: "app-password" };
const message = {
  from: { email: "info@general-environments.ai", name: "General Environments contact form" },
  to: "info@general-environments.ai",
  replyTo: { email: "ada@example.com", name: "Ada Lovelace" },
  subject: "[Platform access request] Ada Lovelace",
  text: "Name: Ada Lovelace",
};

test("a message logs in to the mailbox over TLS on 465 and keeps the visitor as reply-to", async () => {
  const calls = [];
  await smtpSender(settings, async (server, email) => void calls.push({ server, email })).send(message);
  assert.deepEqual(calls, [{
    server: { host: "smtp.gmail.com", port: 465, secure: true, startTls: false, credentials: { username: "info@general-environments.ai", password: "app-password" }, authType: "plain" },
    email: { from: message.from, to: message.to, reply: message.replyTo, subject: message.subject, text: message.text },
  }]);
});

test("a submission port upgrades with STARTTLS instead of opening with TLS", async () => {
  const calls = [];
  await smtpSender({ ...settings, SMTP_PORT: "587" }, async (server) => void calls.push(server)).send(message);
  assert.equal(calls[0].port, 587);
  assert.equal(calls[0].secure, false);
  assert.equal(calls[0].startTls, true);
});

test("the form stays unconfigured until host, user and password are all set", () => {
  for (const missing of ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"]) {
    assert.equal(smtpSender({ ...settings, [missing]: "" }), undefined, missing);
  }
});

test("a 552 reply to the body becomes the too-large refusal; other failures pass through unchanged", async () => {
  const tooLarge = smtpSender(settings, async () => {
    throw new Error("Failed send email body: 552-5.3.4 Your message exceeded Google's message size limits.");
  });
  await assert.rejects(tooLarge.send(message), { code: "E_CONTENT_TOO_LARGE" });
  const login = new Error("Failed to plain authentication: 535-5.7.8 Username and Password not accepted.");
  const refused = smtpSender(settings, async () => {
    throw login;
  });
  await assert.rejects(refused.send(message), (error) => error === login);
});
