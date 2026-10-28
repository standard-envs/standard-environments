// The contact form's mail transport: one SMTP login per message to the mailbox in SMTP_USER
// (Gmail on 465). Workers may open TCP sockets on any port but 25, so no paid email product is needed.
import type { SendEmail } from "./contact.ts";

export interface SmtpEnv {
  SMTP_HOST?: string;
  SMTP_USER?: string;
  SMTP_PASSWORD?: string;
}

/** The server settings worker-mailer's `WorkerMailer.connect` takes. */
type SmtpServer = { host: string; port: number; secure: boolean; startTls: boolean; credentials: { username: string; password: string }; authType: "plain" };
/** The one message a session's `send` takes. */
type SmtpEmail = { from: { email: string; name: string }; to: string; reply: { email: string; name: string }; subject: string; text: string };

/** Sends one message to the server; the contact handler's sender calls it once per submission. */
export type SmtpTransport = (server: SmtpServer, email: SmtpEmail) => Promise<void>;

/** A mailer that opens a session the way worker-mailer's `WorkerMailer` does. */
export interface SmtpMailer {
  connect(server: SmtpServer): Promise<{ send(email: SmtpEmail): Promise<void>; close(): Promise<void> }>;
}

/** SMTP with TLS from the first byte (RFC 8314); Gmail's 587 expects STARTTLS, which this never uses. */
const SMTPS_PORT = 465;

/** Sends one message in its own session and closes the session whether or not the send succeeded. */
export async function sendOnce(mailer: SmtpMailer, server: SmtpServer, email: SmtpEmail): Promise<void> {
  const session = await mailer.connect(server);
  try {
    await session.send(email);
  } finally {
    await session.close();
  }
}

/** An error the contact handler reads by `code`; `cause` keeps the server's reply for the log. */
function coded(code: string, message: string, cause: unknown): Error {
  return Object.assign(new Error(message, { cause }), { code });
}

/** worker-mailer, imported on first send because it needs `cloudflare:sockets`, which Node tests lack. */
const workerMailer: SmtpTransport = async (server, email) => sendOnce((await import("worker-mailer")).WorkerMailer, server, email);

/** A sender for the contact handler, or undefined while any SMTP setting is missing. */
export function smtpSender(env: SmtpEnv, transport: SmtpTransport = workerMailer): SendEmail | undefined {
  const { SMTP_HOST: host, SMTP_USER: username, SMTP_PASSWORD: password } = env;
  if (!host || !username || !password) return undefined;
  return {
    /** Sends one message over a fresh SMTP login; Gmail's 552 (too large) becomes `E_CONTENT_TOO_LARGE`,
     * and any other 5xx reply becomes `E_SEND_REFUSED`. */
    async send(message) {
      try {
        // TLS from the first byte: worker-mailer upgrades with STARTTLS only when the server
        // advertises it and then logs in anyway, so a stripped reply would send the app password in clear.
        await transport(
          { host, port: SMTPS_PORT, secure: true, startTls: false, credentials: { username, password }, authType: "plain" },
          {
            from: message.from,
            to: message.to,
            // worker-mailer quotes the display name without escaping, so a visitor's `"` could end it and add an address.
            reply: { email: message.replyTo.email, name: message.replyTo.name.replace(/["\\]/g, "") },
            subject: message.subject,
            text: message.text,
          },
        );
      } catch (error) {
        const text = String((error as Error).message);
        // 552 is SMTP's "exceeded storage allocation", Gmail's answer to a message over its size limit.
        if (/^Failed send email body: 552/.test(text)) throw coded("E_CONTENT_TOO_LARGE", "message too large", error);
        // Any other 5xx reply (a rejected login, a refused sender) is permanent: a retry gets the same answer.
        if (/[:>.] 5\d\d[ -]/.test(text)) throw coded("E_SEND_REFUSED", "mail server refused the message", error);
        throw error;
      }
    },
  };
}
