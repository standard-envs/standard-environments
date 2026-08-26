"use client";

/**
 * The credential vault, OpenRouter-style (SPEC §5.3c, §8.4j — ticket 101).
 *
 * Three things this module is careful about, in descending order of how badly
 * getting them wrong would hurt:
 *
 * 1. **It never renders a secret, because it is never given one.** The module
 *    contract hands it `Credential[]`, which has no secret field, and the
 *    server has no endpoint that would populate one. The only place a secret
 *    exists in this file is inside the add form's own component state, and it
 *    is cleared on submit.
 * 2. **An unusable credential is shown disabled with its reason, not hidden.**
 *    A missing row makes "why can I not run Codex?" unanswerable, which is the
 *    exact support thread SPEC §8.4a's derived-selector rule exists to
 *    prevent.
 * 3. **The tier is on every row.** A BYO credential means self-testing only
 *    (D14), and a contributor who discovers that at submission time has
 *    already spent the run.
 *
 * The 8-character floor is checked here as well as on the server. That is not
 * a duplicated rule — the server refuses independently and is the authority —
 * it is the same number said in the place that can say it without a round
 * trip, with the reason attached, because "invalid credential" makes a person
 * retype the same thing.
 */

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip, Glyph } from "@/components/ui/chip";
import {
  MIN_CREDENTIAL_LENGTH,
  type Credential,
  type CredentialKind,
  type CredentialProvider,
} from "@/contracts";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { CredentialVaultConfig } from "./manifest";

type Props = ModuleProps<
  CredentialVaultConfig,
  "credentials",
  "credentials.add" | "credentials.revoke"
>;

const PROVIDER_LABEL: Record<CredentialProvider, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  google: "Google",
  openrouter: "OpenRouter",
  antigravity: "Antigravity (agy)",
};

/** Two letters, not an icon font: the glyph has to survive a font that has not
 *  loaded and a theme that inverted underneath it. */
const PROVIDER_GLYPH: Record<CredentialProvider, string> = {
  anthropic: "AN",
  openai: "OA",
  google: "GO",
  openrouter: "OR",
  antigravity: "AG",
};

const KIND_LABEL: Record<CredentialKind, string> = {
  oauth_subscription: "OAuth subscription",
  api_key: "API key",
};

/** What each kind's secret actually looks like, so the field says what to
 *  paste rather than "secret". A Codex credential is a whole file, and nobody
 *  guesses that from a password box. */
const SECRET_HINT: Record<CredentialProvider, Record<CredentialKind, string>> = {
  anthropic: {
    oauth_subscription: "Token from `claude setup-token`",
    api_key: "sk-ant-…",
  },
  openai: {
    oauth_subscription: "Contents of ~/.codex/auth.json",
    api_key: "sk-…",
  },
  google: {
    oauth_subscription: "Terms unverified — stored, not runnable",
    api_key: "AIza…",
  },
  openrouter: {
    oauth_subscription: "OpenRouter OAuth is not supported",
    api_key: "sk-or-v1-…",
  },
  antigravity: {
    oauth_subscription:
      "Contents of ~/.gemini/antigravity-cli/antigravity-oauth-token",
    api_key: "The Antigravity CLI has no API-key path",
  },
};

/** Which kinds each provider can actually be used with.
 *
 * Not cosmetic: offering a kind whose mapping `env_for` refuses puts a choice
 * in the picker that fails at launch, after the user committed to it. This was
 * `provider !== "openrouter"` inline, which stopped being the rule the moment
 * a second single-kind provider existed. `agy` has no API-key path at all and
 * OpenRouter has no OAuth one.
 */
const PROVIDER_KINDS: Record<CredentialProvider, readonly CredentialKind[]> = {
  anthropic: ["oauth_subscription", "api_key"],
  openai: ["oauth_subscription", "api_key"],
  google: ["oauth_subscription", "api_key"],
  openrouter: ["api_key"],
  antigravity: ["oauth_subscription"],
};

const ALL_PROVIDERS: readonly CredentialProvider[] = [
  "anthropic",
  "openai",
  "google",
  "openrouter",
  "antigravity",
];

export default function CredentialVault({
  instanceId,
  config,
  data,
  actions,
}: Props) {
  const [adding, setAdding] = useState(false);
  const credentials = data.credentials;
  const providers =
    config.providers.length > 0 ? config.providers : ALL_PROVIDERS;

  return (
    <div>
      <header className="flex items-center gap-2.5 border-b border-border-soft px-3 py-3">
        <span className="section-label">Stored credentials</span>
        <Chip>{credentials.length}</Chip>
        <div className="flex-1" />
        {config.allowAdd ? (
          <Button
            variant={adding ? "ghost" : "primary"}
            size="sm"
            onClick={() => setAdding((v) => !v)}
          >
            {adding ? "Cancel" : "+ Add credential"}
          </Button>
        ) : null}
      </header>

      {config.showTierNotice ? (
        <p className="border-b border-border-soft bg-elev px-3 py-2 text-[11.5px] leading-relaxed text-muted">
          Runs on your own credential are metered for compute only and are{" "}
          <b className="font-medium text-text">for self-testing</b> — they cannot
          be delivered against an RFQ or counted in a benchmark. OAuth is the
          cheaper path for every provider here.
        </p>
      ) : null}

      {adding && config.allowAdd ? (
        <AddCredentialForm
          instanceId={instanceId}
          providers={providers}
          onCancel={() => setAdding(false)}
          onSubmit={async (draft) => {
            await actions["credentials.add"](draft);
            setAdding(false);
          }}
        />
      ) : null}

      {credentials.map((credential) => (
        <CredentialRow
          key={credential.id}
          credential={credential}
          allowRevoke={config.allowRevoke}
          onRevoke={() => void actions["credentials.revoke"](credential.id)}
        />
      ))}

      {credentials.length === 0 && !adding ? (
        <div className="grid place-items-center gap-2 px-3 py-10 text-center">
          <div className="text-[24px] opacity-35">◈</div>
          <p className="max-w-[330px] text-[12.5px] leading-relaxed text-faint">
            No credentials stored. Add an OAuth subscription you already pay for
            and runs cost you nothing beyond compute — no balance to top up
            first.
          </p>
        </div>
      ) : null}
    </div>
  );
}

function CredentialRow({
  credential,
  allowRevoke,
  onRevoke,
}: {
  credential: Credential;
  allowRevoke: boolean;
  onRevoke: () => void;
}) {
  const revoked = Boolean(credential.revokedAt);
  return (
    <div
      className={cn(
        "flex items-center gap-2.5 border-b border-border-soft px-3 py-2.5",
        !credential.usable && "opacity-60",
      )}
    >
      <Glyph tone={credential.usable ? "accent" : "faint"} size="lg">
        {PROVIDER_GLYPH[credential.provider]}
      </Glyph>

      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="truncate text-[12.5px]">{credential.label}</span>
          {/* The hint is the OpenRouter affordance: recognisable, unusable. */}
          <span className="shrink-0 font-mono text-[10.5px] text-faint">
            {credential.hint}
          </span>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          <Chip>{PROVIDER_LABEL[credential.provider]}</Chip>
          <Chip tone={credential.kind === "oauth_subscription" ? "ok" : "neutral"}>
            {KIND_LABEL[credential.kind]}
          </Chip>
          <Chip tone="warn">self-testing only</Chip>
          <span className="font-mono text-[10.5px] text-faint">
            added {new Date(credential.createdAt).toLocaleDateString()}
            {credential.lastUsedAt
              ? ` · used ${new Date(credential.lastUsedAt).toLocaleDateString()}`
              : " · never used"}
          </span>
        </div>
        {credential.unusableReason ? (
          <p className="mt-1 font-mono text-[10.5px] text-warn">
            {credential.unusableReason}
          </p>
        ) : null}
      </div>

      {allowRevoke && !revoked ? (
        <Button variant="danger" size="sm" onClick={onRevoke}>
          Revoke
        </Button>
      ) : null}
    </div>
  );
}

function AddCredentialForm({
  instanceId,
  providers,
  onCancel,
  onSubmit,
}: {
  instanceId: string;
  providers: readonly CredentialProvider[];
  onCancel: () => void;
  onSubmit: (draft: {
    provider: CredentialProvider;
    kind: CredentialKind;
    label: string;
    secret: string;
  }) => Promise<void>;
}) {
  const initialProvider = providers[0] ?? "anthropic";
  const [provider, setProvider] = useState<CredentialProvider>(initialProvider);
  const [kind, setKind] = useState<CredentialKind>(
    PROVIDER_KINDS[initialProvider][0],
  );
  const [label, setLabel] = useState("");
  const [secret, setSecret] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const tooShort = secret.length > 0 && secret.length < MIN_CREDENTIAL_LENGTH;

  async function submit() {
    if (secret.length < MIN_CREDENTIAL_LENGTH) {
      setError(
        `A credential shorter than ${MIN_CREDENTIAL_LENGTH} characters is refused: ` +
          "the artifact scrubber would replace every occurrence of it in trial " +
          "logs and verifier output, corrupting them.",
      );
      return;
    }
    setBusy(true);
    setError(null);
    const submittedSecret = secret;
    // Clear browser-owned state before the network await. The request closure
    // is the only remaining reference and TanStack never receives this draft.
    setSecret("");
    try {
      await onSubmit({
        provider,
        kind,
        label: label.trim() || "Untitled",
        secret: submittedSecret,
      });
      setLabel("");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Could not store it.";
      setError(message.split(submittedSecret).join("[redacted]"));
    } finally {
      setBusy(false);
    }
  }

  const field =
    "h-7 w-full rounded-[var(--radius)] border border-border bg-elev px-2 text-[12.5px] text-text outline-none focus:border-accent";

  return (
    <div className="border-b border-border-soft bg-panel px-3 py-3">
      <div className="grid gap-2.5 sm:grid-cols-2">
        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">provider</span>
          <select
            id={`${instanceId}-provider`}
            className={field}
            value={provider}
            onChange={(e) => {
              const next = e.target.value as CredentialProvider;
              setProvider(next);
              // Constrain the kind to what the new provider actually offers.
              // This was `if (next === "openrouter") setKind("api_key")`, which
              // was correct while OpenRouter was the only single-kind provider
              // and silently wrong the moment Antigravity arrived: switching to
              // it with `api_key` selected left a pair the form still submits
              // and `env_for` refuses, so the user got a 422 for a combination
              // the picker had offered them. Keeping the current kind when it
              // is still valid means changing provider does not quietly move a
              // deliberate OAuth choice to an API key.
              const offered = PROVIDER_KINDS[next];
              if (!offered.includes(kind)) setKind(offered[0]);
            }}
          >
            {providers.map((value) => (
              <option key={value} value={value}>
                {PROVIDER_LABEL[value]}
              </option>
            ))}
          </select>
        </label>

        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">kind</span>
          <select
            id={`${instanceId}-kind`}
            className={field}
            value={kind}
            onChange={(e) => setKind(e.target.value as CredentialKind)}
          >
            {PROVIDER_KINDS[provider].map((offered) => (
              <option key={offered} value={offered}>
                {KIND_LABEL[offered]}
              </option>
            ))}
          </select>
        </label>
      </div>

      <label className="mt-2.5 grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">label</span>
        <input
          id={`${instanceId}-label`}
          className={field}
          value={label}
          placeholder="work subscription"
          onChange={(e) => setLabel(e.target.value)}
        />
      </label>

      <label className="mt-2.5 grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">
          {SECRET_HINT[provider][kind]}
        </span>
        <textarea
          id={`${instanceId}-secret`}
          aria-label="credential secret"
          rows={kind === "oauth_subscription" && provider === "openai" ? 4 : 2}
          className={cn(
            "w-full resize-y rounded-[var(--radius)] border bg-elev px-2 py-1.5 font-mono text-[11.5px] text-text outline-none focus:border-accent",
            tooShort ? "border-warn" : "border-border",
          )}
          value={secret}
          onChange={(e) => setSecret(e.target.value)}
        />
      </label>

      {error ? (
        <p role="alert" className="mt-2 rounded-[var(--radius)] border border-err bg-err-dim px-2 py-1.5 text-[11.5px] leading-relaxed text-err">
          {error}
        </p>
      ) : null}

      <p className="mt-2 text-[11px] leading-relaxed text-faint">
        Stored behind a reference and injected into runs as environment
        variables. It is never shown again — not to you, not to an admin.
      </p>

      <div className="mt-2.5 flex items-center gap-2">
        <Button variant="primary" size="sm" onClick={() => void submit()} disabled={busy}>
          {busy ? "Storing…" : "Store credential"}
        </Button>
        <Button variant="ghost" size="sm" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
      </div>
    </div>
  );
}
