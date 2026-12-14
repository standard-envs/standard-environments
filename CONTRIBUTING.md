# Contributing

New developers use their own WorkOS accounts and model credentials with GE's
shared Cloud SQL database, GCS artifact store and KMS credential vault. Coding
and review rules are in [CLAUDE.md](CLAUDE.md).

## 1. Request access

Ask the repository owner, David, for the access your work needs:

| Access | Needed for | What to request |
| --- | --- | --- |
| GitHub repository and private `harbor-patches` fork | Installing and changing GE | Read access to both repositories, and contribution access to GE |
| WorkOS invitation | Signing in to a local development stack | An invitation to the existing GE staging application; the hosted app needs none once the 2026-12-11 cutover puts it on WorkOS Production (open sign-up). GE roles/capabilities are assigned separately |
| GCP developer access | Running a local backend against shared data | An approved authentication method for Cloud SQL, GCS and the KMS vault, plus the configuration names below |
| GCP Batch or gateway access | Running trials on those lanes | The owner-approved lane configuration and any separate grants; basic browsing does not require them |
| Tailnet and Beast SSH access | Building images or working with Beast's dataset catalog | Tailnet invitation, approved SSH account and installation of your public key |

Create an account at
[app.standardenvs.com](https://app.standardenvs.com/auth/sign-in), which runs the
hosted app on the WorkOS Production application once the 2026-12-11 cutover
lands. A local stack signs in to the invite-only Staging application instead
(section 4); new or unmapped users have a separate GE account there. Before the
cutover, the owner maps reviewed Production subjects to existing hosted accounts
with `uv run python services/api/scripts/migrate_workos_identities.py reviewed-mapping.json --apply` as described in
[Explicit owner mapping](okf/runbooks/workos-identity-lifecycle.md#explicit-owner-mapping),
keeping their Staging and Production identities on the same GE account. After
first sign-in, ask the owner to grant your hosted GE account the Dev role through Settings → People if your
work needs developer permissions. First login otherwise creates a contributor
account. WorkOS authentication does not assign GE roles.

The public `standardenvs.com` site is separate from the app. A WorkOS
account does not grant GitHub, GCP or SSH access.

WorkOS authenticates browser users. GCP credentials authorize the backend process
and can reach shared data and secrets across users. The shared setup is for
trusted developers; a deployment name does not make that access per-user.

## 2. Install the tools and dependencies

Install uv, Node and pnpm at the versions in `.python-version`, `.nvmrc` and
`web/package.json`, plus mise and gcloud. In `web/` and `motion/`, pnpm switches
itself to the `packageManager` release and runs `.nvmrc`'s Node through
`use-node-version` in their `.npmrc`, downloading both on first use, so there the
system pnpm and Node only have to start it. Install Docker if you will run local
trials or build images. Local PostgreSQL and `psql` are for the Zero suite's
temporary database and `mise run dev:db`. Terraform and PostgreSQL 18 dump/restore clients are needed only for
checks or operator work that uses them.

Perl has to be on PATH for an SSH push. The keepalive probe is a perl process, and `make install-hooks` and a push stop when an SSH remote is checked and perl is missing. An HTTPS remote never runs that probe.

Authenticate Git so it can read the private Harbor fork, then run:

```bash
mise trust
mise install
uv sync --all-packages
(cd web && pnpm install --frozen-lockfile)
make install-hooks
```

Run commands below from the checkout root. A worktree needs its own uncommitted
`.env`; do not symlink an owner's environment or vault into it.

## 3. Configure the backend

Copy only the **Developer mode** block from [.env.local.example](.env.local.example)
into the root `.env`, replace the placeholders with owner-supplied values, and
restrict its permissions:

```bash
chmod 600 .env
```

Python services load the root `.env`; exported shell variables override it.
Use the documented uppercase variable names; the helper refuses differently
cased API and auth settings that can override the values it checks.
Next.js runs from `web/` and loads `web/.env.local` separately. The setup helper
refuses other development env files (`web/.env.development.local`,
`web/.env.development` and `web/.env`); review and consolidate their values into
`web/.env.local` before setup. Do not copy the entire Beast environment: it
includes operator secrets and host-specific paths.

| Variables | Value and source |
| --- | --- |
| `GE_ENVIRONMENT_NAME=local` | Keeps this a local deployment, even though its database is shared |
| `GE_DEPLOYMENT_NAME=local-<developer>-<checkout>` | Choose a unique name for every checkout running a worker; retain it across restarts |
| `GE_API_DATABASE_URL` | Owner-provided developer IAM URL, `postgresql+asyncpg://<percent-encoded-developer-iam-user>@/ge`; no host or password |
| `GE_API_CLOUD_SQL_INSTANCE` | Owner-provided `project:region:instance`; current instance is `general-envs-poc-20260824:us-east1:ge-dev-pg` |
| `GE_API_CLOUD_SQL_IMPERSONATE` | Dedicated developer service account for database-only impersonation; empty when ADC already acts as that developer identity |
| `GE_STORAGE__BACKEND=gcs`, `GE_STORAGE__BUCKET`, `GE_STORAGE__PROJECT`, `GE_STORAGE__SIGNING_SERVICE_ACCOUNT` | Shared artifact bucket/project and a developer signing account supplied by the owner |
| `GE_SECRETS__BACKEND=kms`, `GE_SECRETS__KMS_KEY`, `GE_SECRETS__VAULT_BUCKET` | Shared vault resource names supplied by the owner; these are not exported encryption keys |
| `GE_IDENTITY__BACKEND=oidc`, `GE_IDENTITY__WORKOS_CLIENT_ID`, `GE_IDENTITY__OIDC_ISSUER` | Existing staging WorkOS client; exact issuer is `https://api.workos.com/user_management/<client-id>`; leave `GE_IDENTITY__OIDC_AUDIENCE` absent from both env files and the shell |
| `GE_TEMPORAL__ENDPOINT=localhost:7233`, `GE_TEMPORAL__NAMESPACE=default` | Local Temporal, started with `mise run temporal`; no hosted certificates |

Retain the Developer block's non-secret required switches: harness version
freezing, BYOK routing, GCP reserve-first placement, image liveness checks and
worker launch capacity. They follow `deployment_switches.py`; they do not supply
GCP Batch credentials or enable an unconfigured lane.

Use a literal `GE_API_DATABASE_URL`; the helper refuses dotenv interpolation
such as `${DATABASE_USER}` because an unset reference can empty the URL.

The application opens Cloud SQL in-process. An application database proxy,
socket URL, Terraform apply and migrator credentials are not onboarding steps.
See the [database runbook](okf/runbooks/cloud-sql-database-cutover.md#local-restarts-after-cutover)
for the connection implementation.

### GCP authentication

`gcloud auth login` authenticates gcloud commands; Python services use Application
Default Credentials (ADC). The owner must grant access before either path works.
The owner provisions a dedicated developer identity with only the permissions
needed for the approved shared setup. Never request impersonation of the hosted
`ge-dev-runtime`, migrator or deployment accounts: the hosted runtime can also
read control-plane, tunnel, runner-trust and Temporal secrets. It is not a database-only
identity. The owner provisions a contributor with one row in `developers` in
`infra/control-plane/dev/dev.auto.tfvars`, which creates `ge-dev-<name>` and its grants
(`developers.tf`), then gives its database user application DML by running
`infra/control-plane/scripts/grant_developer.sql` as the migrator, with `developer_user` set to
that contributor's database user. Never add a contributor to
`operator_impersonator_member`, which impersonates the runtime and migrator accounts.
To remove a contributor, delete the row and apply, which deletes the account so no new login
succeeds. Open database sessions survive that, so as the migrator also run
`REVOKE CONNECT ON DATABASE ge FROM "<database-user>"` and
`SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '<database-user>'`.

For either impersonation path below, the owner must grant your Google identity
Service Account Token Creator (`roles/iam.serviceAccountTokenCreator`) on the
dedicated developer account only. Target-account database/storage/vault grants
do not grant the caller this permission. A direct personal Cloud SQL IAM login
uses no impersonation and does not need this binding.

For a developer service account, authenticate using your own Google account and
the dedicated account name the owner provides:

```bash
gcloud auth login
gcloud auth application-default login \
  --impersonate-service-account='<developer-service-account-email>'
```

In this setup, leave `GE_API_CLOUD_SQL_IMPERSONATE` empty: ADC already impersonates
the developer account. Its Cloud SQL IAM username must match `GE_API_DATABASE_URL`.
ADC is machine-wide, so changing it also affects other local applications that use ADC.

Alternatively, the owner can grant your personal ADC identity the required GCS
and vault permissions and let the database connector impersonate the dedicated
developer account. Use `gcloud auth application-default login` and set
`GE_API_CLOUD_SQL_IMPERSONATE` to that developer account. This setting affects
**only the database connector**, not GCS or KMS authentication. The owner can also
provision your own Cloud SQL IAM user, with no impersonation.

The backend needs Cloud SQL Client and Cloud SQL Instance User roles
(`roles/cloudsql.client`, `roles/cloudsql.instanceUser`), an IAM database user
with application DML privileges,
artifact object access, `iam.serviceAccounts.signBlob` on the configured signing account,
and KMS encrypt/decrypt plus vault object access. The owner provisions these
permissions; request them rather than creating service-account key files.
GCS bills requests to `GE_STORAGE__PROJECT` and vault storage to the project
named in `GE_SECRETS__KMS_KEY`. The ADC identity needs
`serviceusage.services.use` on each project (Service Usage Consumer). See
[Google's quota-project guidance](https://docs.cloud.google.com/docs/quotas/set-quota-project).
The owner chose shared infrastructure for trusted contributors this round.
Database DML and vault decrypt grants bypass WorkOS per-user filters; grant them
only to developers authorized to access all shared data and user credentials.
Developers without that authorization use the hosted app until an isolated
backend or authorizing broker is provided.
The signing account must be the developer identity or a separate account limited
to artifact reads. `signBlob` can also produce credentials for its target account;
never grant it on the hosted runtime, migrator or deployment identities. See
[Google's service-account permissions](https://docs.cloud.google.com/iam/docs/service-account-permissions).
Secret Manager, Batch, build and registry grants are separate requests.
A personal file vault cannot resolve credential references in the shared database.
Keep the shared fingerprint salt consistent too: the current deployment leaves
`GE_SECRETS__FINGERPRINT_SALT` unset and uses its default; do not invent a per-user
salt when writing to the shared database.

## 4. Configure local WorkOS sign-in

Local stacks use the WorkOS staging application, which the hosted app no longer
uses: the hosted app runs WorkOS Production (section 1). WorkOS issues a user per
environment and GE keys identity on that user (`identities` in the shared
database); new or unmapped users have separate local and hosted GE accounts,
while a reviewed cutover mapping keeps an existing user's identities together.
Saved credentials belong to one account. WorkOS staging permits HTTP localhost
callbacks; Production has different redirect requirements; see
[WorkOS environments](https://workos.com/docs/authkit/environments).

The existing staging application has these local URLs registered as of
2026-10-01, with its hosted URLs retained as defaults:

- Standard setup: `http://localhost:3000/auth/callback` and `/auth/signed-out`
- Separate validation stack: `http://localhost:3028/auth/callback` and `/auth/signed-out`

For another port, ask the owner to register the exact callback and sign-out URLs.
Keep the staging application's initiate-login URL on the stack that accepts its
invitations: the hosted `/auth/start` now serves the Production application, so
the switch belongs to the 2026-12-11 cutover.

Local contributor login uses WorkOS's public-client PKCE flow. You need the
staging client ID, which is public configuration, and a private cookie password;
you do not need the shared WorkOS administration API key. Hosted invitation and
identity administration stay with the owner. Never import that server key from
the owner's or Beast's environment.

After filling the root backend configuration, use the local setup helper:

```bash
mise run dev:workos -- --client-id <owner-supplied-staging-client-id>
mise run dev:workos -- --check
```

The helper generates a cookie password, leaves `WORKOS_API_KEY` empty and sets
auth fields in both files with mode 0600. It preserves unrelated infrastructure
settings and refuses symlinks, mismatched client IDs or an administrative key
present in the public setup's files or shell. Remove that key privately before
converting an existing owner checkout. Run the helper in the intended developer
checkout: it switches that checkout from dev-header identity to WorkOS. Its check
is static; verify sign-in in the browser. See the
[local WorkOS setup runbook](okf/runbooks/local-workos-setup.md).

The helper sets the backend issuer to the client-specific value used by the
hosted app. The API base URL `https://api.workos.com/` is not that issuer; a
mismatch causes successful callbacks to fail GE account verification.

The resulting `web/.env.local` settings are:

```dotenv
GE_ENVIRONMENT_NAME=local
GE_IDENTITY__BACKEND=oidc
GE_WEB_ORIGIN=http://localhost:3000
GE_API_INTERNAL_URL=http://127.0.0.1:8001
WORKOS_CLIENT_ID=<same-client-as-GE_IDENTITY__WORKOS_CLIENT_ID>
WORKOS_API_KEY=
WORKOS_COOKIE_PASSWORD=<your-generated-secret-at-least-32-characters>
WORKOS_COOKIE_MAX_AGE=28800
NEXT_PUBLIC_WORKOS_REDIRECT_URI=http://localhost:3000/auth/callback
```

Use the generated cookie password. Existing passwords must use the helper's
documented ASCII/base64 alphabet so Python and Next.js read the same literal
value; dollar signs, quotes, backslashes and control characters are refused.
The helper defaults cookie lifetime to eight hours and preserves valid shorter
overrides. WorkOS session policy is managed separately by the owner. Restart the
web dev server after changing auth settings. Rebuild a production web build when
the auth mode changes.
Use `localhost` consistently for the browser, callback and sign-out URLs.
The owner's existing dev-header setup is not the new-developer login workflow.

## 5. Start and verify the stack

Run each service in its own terminal:

| Command | When to run it |
| --- | --- |
| `mise run dev` | API on `127.0.0.1:8001` |
| `mise run web` | Web on `http://localhost:3000`; installs the locked packages before each start |
| `mise run temporal` | Before submitting workflows; Temporal on `:7233`, UI on `:8233` |
| `mise run worker` | To execute jobs submitted by this deployment |
| `mise run orchestrator` | Only when developing dataset/image workflows; coordinate its dataset queue and build host with the owner |

Check `curl --fail http://127.0.0.1:8001/health/ready`: `database` and
`object_storage` must both be `ok`. Then open `http://localhost:3000`, complete
WorkOS sign-in, and check that the account matches your hosted sign-in. Readiness
does not prove vault access or a working login; verify Settings separately.
The credential list reads metadata; registering a new personal credential tests
vault writes, and an approved trial tests retrieval and execution.

Temporal must stay on loopback for a local stack. If a port is occupied, choose
free ports and follow the [worktree runbook](okf/runbooks/isolated-worktree-dev-stack.md)
for matching web/API origins and WorkOS callbacks. Never point a local stack at
hosted Temporal to work around a port collision.

### Register your model credentials

In **Settings → Credentials**, add your own API key or supported OAuth bundle,
check its health and select it for the intended agent or judge role. The Dev
role does not grant spending the owner's keys; local WorkOS follows the hosted
owner check. Stored credential UUIDs are created for your account; do not copy another developer's
IDs, token files or `.ge-data` directory. Model-provider credentials do not belong
in the root or web environment files.

For Codex subscriptions, use a separate CLI home for the platform login:

```bash
mkdir -p -m 700 "$HOME/.codex-platform"
CODEX_HOME="$HOME/.codex-platform" codex -c 'cli_auth_credentials_store="file"' login
```

Import that home's `auth.json` in Settings. Keep the laptop CLI in its usual
home so its token refresh does not invalidate the vault copy. Delete
`~/.codex-platform` once the credential is saved and never run Codex with that
home again, because its own refresh would sign the saved copy out. To sign in
again later, delete the folder if it is still there, run the two commands above
again, and replace the saved credential's secret with Edit, choosing the new
`auth.json`. Importing it as a new credential instead saves a second copy, and Edit
on the first one then refuses the same secret as a duplicate. For Claude Code, use `claude setup-token` and paste the
supported long-lived token into Settings.
For other providers, follow the credential form's supported kind and format.
OAuth bundles are secrets; never commit them or print them in setup logs.

An API/web-only checkout can browse and edit authorized shared data. Trials need
a local worker and the selected lane's configuration. Docker tasks may also need
Artifact Registry pull access. Gateway-only harnesses need owner-provided gateway
configuration; starting the optional LiteLLM task is not required for every developer.

### Shared database boundaries

`GE_DEPLOYMENT_NAME` separates job dispatch and execution queues. It does not
separate schemas, datasets, credentials or every maintenance operation. A worker
can refresh shared subscriptions and reconcile the shared cloud estate. Shared
database DML and vault decrypt access can bypass application roles and expose
other users' credentials; a dedicated identity removes additional hosted authority,
but does not provide tenant isolation. Grant this setup only to developers trusted
with that access. Seeded isolated databases and vaults remain separate work. Coordinate
worker changes, imports, destructive cleanup and migrations with the owner.
Do not apply a branch migration to Cloud SQL to make your worker start.

Automated tests need no database: STA-107 removed the test-database fixtures,
so `make test-api` runs as it is. The Zero suite still builds a temporary migrated
copy on the local Postgres and drops it, so the local `ge` role needs login and
database-creation rights; ask for the test Postgres setup if those are missing. Other test commands are listed in
[README.md](README.md#testing). The pre-push gate also checks infrastructure:
use the Terraform version `mise install` pins in `mise.toml`, not Homebrew's. On macOS,
the TLS test fixtures need OpenSSL 3 on `PATH`; the system LibreSSL can produce
certificates Python rejects with `CA_MD_TOO_WEAK`. With Homebrew OpenSSL installed:

```bash
export PATH="$(brew --prefix openssl@3)/bin:$PATH"
```

`mise run dev:db` creates a migrated local database with the dev identities, one benchmark task and, when `GE_METER__LITELLM_BASE_URL` and `GE_METER__LITELLM_MASTER_KEY` are set, a fake gateway model list; it does not clone the shared catalog, credentials or artifacts.
It seeds no execution lane.

## 6. Optional Beast access

Beast has Docker, the dataset catalog and the image-build tooling. Hosted dataset
publication uses its release checkout; a developer normally does not need SSH
just to use GE. When your work needs Beast, ask the owner to add you to the
Tailnet and approve an SSH account. Install Tailscale using its
[quickstart](https://tailscale.com/docs/how-to/quickstart), accept the invitation,
and sign the client in with the invited account to connect to the approved Tailnet.
Generate a personal key:

```bash
mkdir -p ~/.ssh
chmod 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/ge_beast -C 'your-email'
```

Send the owner **only** `~/.ssh/ge_beast.pub`. Put the owner-confirmed hostname
and account in `~/.ssh/config`:

```sshconfig
Host beast
    HostName <owner-provided-tailnet-hostname>
    User <owner-approved-account>
    IdentityFile ~/.ssh/ge_beast
    IdentitiesOnly yes
```

After joining the Tailnet, verify with `ssh beast 'hostname; id -un'`. Tailnet
membership and SSH authorization are separate requirements. Use your assigned
checkout/worktree; do not edit the running release checkout or restart its services.

The current owner setup uses `/home/dave/Projects/general-environments` for
interactive development and `/home/dave/ge-release` for the dataset worker.
The release `.env` resolves to the development checkout's file; systemd overrides
it with `/home/dave/.config/ge/orchestrator.env` for hosted identity and Temporal.
The catalog is `/mnt/HDD14TB/datasets/harbor-datasets`. These are owner paths,
not defaults for a newly provisioned account.

The owner supplies `GE_API_IMAGE_BUILD_HOST` and `GE_API_DATASET_CATALOG_ROOT`
when remote builds are needed. Dataset UUIDs come from the target database;
credential UUIDs belong to the signed-in user; platform worker secret references
belong to the configured vault. A UUID or path copied from another setup is not
proof that the referenced object exists or is yours.

## Infrastructure and backups

Do not distribute operator configuration containing KMS key material, hosted
Temporal private keys, Tailnet enrollment keys, Cloudflare tunnel tokens or
CI/deployment keys. Shared vault access can reach every object its IAM grants
allow, including any platform credentials stored there. Resource names needed by the local backend
are provided in its `.env`; optional gateway and lane authority is supplied only
for work that uses it. Do not request the owner's complete environment file.

Cloud SQL keeps daily backups, seven retained, with seven-day point-in-time
recovery (read from the instance on 2026-10-06). The owner also keeps a nightly
dump of the database and the run files on the operator's Mac; the
[nightly dump runbook](okf/runbooks/nightly-database-dumps.md) describes it and
its restore steps. Backups and restores are operator work, not a contributor step.
