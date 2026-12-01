// POST /api/contact: validate the form, verify Turnstile, send one email to the inbox, store nothing (R23, R24).

import { REQUEST_TYPES, isRequestType } from "../src/lib/request-types.ts";

/** The mail sender the handler calls; worker/index.ts builds it over SMTP (`smtpSender`, worker/smtp.ts). */
export interface SendEmail {
  /** Sends one message; rejects when delivery fails, with `code` "E_CONTENT_TOO_LARGE" for an oversized one and "E_SEND_REFUSED" when a retry would get the same refusal. */
  send(message: {
    from: { email: string; name: string };
    to: string;
    replyTo: { email: string; name: string };
    subject: string;
    text: string;
  }): Promise<unknown>;
}

export interface ContactEnv {
  TURNSTILE_SECRET?: string;
  CONTACT_TO?: string;
  CONTACT_FROM?: string;
  /** The brand in the sender name. It is optional only in this type: the wrangler.jsonc vars set it on every
   * deploy and every `wrangler dev` run, so a run this repo starts never sends from "undefined contact form". */
  SITE_NAME?: string;
  CONTACT_EMAIL?: SendEmail;
}


const SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify";
const EMAIL_SHAPE = /^(?:"(?:[\x20-\x21\x23-\x5b\x5d-\x7e]|\\[\x20-\x7e])*"|[^\s@"\\<>,;:()\[\]]+)@[^\s@"\\<>,;:()\[\]]+\.[^\s@"\\<>,;:()\[\]]+$/;

/** A JSON reply the contact form renders as sent, refused, try-again or unavailable. */
function reply(status: number, body: Record<string, string>): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json; charset=utf-8" } });
}

/** One line of form text with line breaks removed, so it cannot add email headers. */
function line(form: FormData, name: string): string {
  return String(form.get(name) ?? "").replace(/[\r\n]+/g, " ").trim();
}

/** Handles one contact submission; `verify` is the network call to Turnstile, replaceable in tests. */
export async function handleContact(request: Request, env: ContactEnv, verify: typeof fetch = fetch): Promise<Response> {
  if (request.method !== "POST") return new Response("Method not allowed", { status: 405, headers: { allow: "POST" } });
  if (!env.TURNSTILE_SECRET || !env.CONTACT_TO || !env.CONTACT_FROM || !env.CONTACT_EMAIL) {
    return reply(503, { status: "unavailable", message: "The contact form is not switched on yet." });
  }

  let form: FormData;
  try {
    form = await request.formData();
  } catch {
    return reply(400, { status: "refused", field: "form", message: "The form could not be read. Reload the page and try again." });
  }
  const name = line(form, "name");
  const email = line(form, "email");
  const organization = line(form, "organization");
  const type = line(form, "type");
  const message = String(form.get("message") ?? "").trim();
  if (!name) return reply(400, { status: "refused", field: "name", message: "Add your name." });
  if (!EMAIL_SHAPE.test(email)) return reply(400, { status: "refused", field: "email", message: "Check your email address; it needs a name, an @ and a domain." });
  if (!isRequestType(type)) return reply(400, { status: "refused", field: "type", message: "Choose what you are asking about." });
  if (!message) return reply(400, { status: "refused", field: "message", message: "Add a message." });

  const check = new FormData();
  check.set("secret", env.TURNSTILE_SECRET);
  check.set("response", String(form.get("cf-turnstile-response") ?? ""));
  const ip = request.headers.get("cf-connecting-ip");
  if (ip) check.set("remoteip", ip);
  let passed = false;
  try {
    const result = (await (await verify(SITEVERIFY, { method: "POST", body: check })).json()) as { success?: boolean };
    passed = result.success === true;
  } catch {
    return reply(502, { status: "retry", message: "The spam check did not answer. Your message is still here; try sending again." });
  }
  if (!passed) return reply(403, { status: "refused", field: "check", message: "The spam check did not pass. Complete it again, then send." });

  const label = REQUEST_TYPES[type];
  const text = [
    `Request: ${label}`,
    `Name: ${name}`,
    `Email: ${email}`,
    `Organization: ${organization || "(not given)"}`,
    "",
    message,
  ].join("\n");
  try {
    await env.CONTACT_EMAIL.send({
      from: { email: env.CONTACT_FROM, name: `${env.SITE_NAME} contact form` },
      to: env.CONTACT_TO,
      replyTo: { email, name },
      subject: `[${label}] ${name}${organization ? `, ${organization}` : ""}`,
      text,
    });
  } catch (error) {
    const code = (error as { code?: string }).code;
    console.error("contact send failed", code ?? "unclassified", (error as { cause?: unknown }).cause ?? error);
    if (code === "E_CONTENT_TOO_LARGE") {
      return reply(400, { status: "refused", field: "message", message: "This message is too long to send by email. Shorten it, then send again." });
    }
    if (code === "E_SEND_REFUSED") {
      return reply(503, { status: "unavailable", message: `The contact form cannot send messages right now. Email ${env.CONTACT_TO} instead.` });
    }
    return reply(502, { status: "retry", message: "Your message did not send. It is still in the form; try again in a minute." });
  }
  return reply(200, { status: "sent", message: "Sent. You will hear back by email." });
}
