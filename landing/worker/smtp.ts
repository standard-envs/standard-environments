// The contact form's mail transport: one SMTP login per message to the mailbox in SMTP_USER
// (Gmail on 465). Workers may open TCP sockets on any port but 25, so no paid email product is needed.
import type { SendEmail } from "./contact.ts";

export interface SmtpEnv {
  SMTP_HOST?: string;
  SMTP_PORT?: string;
  SMTP_USER?: string;
  SMTP_PASSWORD?: string;
}

/** The server and message worker-mailer's one-off `WorkerMailer.send` takes. */
export type SmtpTransport = (
  server: { host: string; port: number; secure: boolean; startTls: boolean; credentials: { username: string; password: string }; authType: "plain" },
  email: { from: { email: string; name: string }; to: string; reply: { email: string; name: string }; subject: string; text: string },
) => Promise<void>;

/** worker-mailer, imported on first send because it needs `cloudflare:sockets`, which Node tests lack. */
const workerMailer: SmtpTransport = async (server, email) => {
  const { WorkerMailer } = await import("worker-mailer");
  await WorkerMailer.send(server, email);
};

/** A sender for the contact handler, or undefined while any SMTP setting is missing. */
export function smtpSender(env: SmtpEnv, transport: SmtpTransport = workerMailer): SendEmail | undefined {
  const { SMTP_HOST: host, SMTP_USER: username, SMTP_PASSWORD: password } = env;
  if (!host || !username || !password) return undefined;
  const port = Number(env.SMTP_PORT || 465);
  return {
    /** Sends one message over a fresh SMTP login; Gmail's 552 (too large) becomes `E_CONTENT_TOO_LARGE`. */
    async send(message) {
      try {
        // TLS from the first byte on every port: worker-mailer upgrades with STARTTLS only when the server
        // advertises it and then logs in anyway, so a stripped reply would send the app password in clear.
        await transport(
          { host, port, secure: true, startTls: false, credentials: { username, password }, authType: "plain" },
          { from: message.from, to: message.to, reply: message.replyTo, subject: message.subject, text: message.text },
        );
      } catch (error) {
        // 552 is SMTP's "exceeded storage allocation", Gmail's answer to a message over its size limit.
        const tooLarge = /^Failed send email body: 552/.test(String((error as Error).message));
        throw tooLarge ? Object.assign(new Error("message too large", { cause: error }), { code: "E_CONTENT_TOO_LARGE" }) : error;
      }
    },
  };
}
