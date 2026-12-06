# Local Trace Studio spike

The fixture runs one disposable terminal and the installed Trace to Skill
dashboard over one launcher connection. Each run gives the page and relay
distinct hostnames under the same private `.localhost` site. The dashboard
cookie belongs to the relay hostname. TTS reads synthetic in-memory state and
retains its original Host, Origin and review-token checks. The adapter scopes
the dashboard's asset URLs to the session path.

Create a dedicated runtime directory beneath `~/.cache/ge-trace-studio/` for
`SCRATCH`. Point `TRUSTED_TTS_ROOT` at a trusted installation containing the
`trace_to_skill` package. Point `TRUSTED_XTERM_JS` and `TRUSTED_XTERM_CSS` at
trusted installed xterm assets. Keep both installations outside the scratch
tree. Use xterm files and TTS package files with a single hard link each.
The TTS package must be a real directory with no symlinks. Run from the
worktree with a trusted repository virtual environment and its Python runtime.
Preflight runs with Python site initialization disabled before the sandbox starts.

```sh
scripts/trace_studio_spike/run-isolated.sh "$SCRATCH" "$VENV" "$PYTHON_RUNTIME" \
  "$TRUSTED_TTS_ROOT" "$TRUSTED_XTERM_JS" "$TRUSTED_XTERM_CSS" "$VENV/bin/python" \
  -m scripts.trace_studio_spike.local \
  --scratch "$SCRATCH" --xterm-js "$TRUSTED_XTERM_JS" --xterm-css "$TRUSTED_XTERM_CSS"
```

Open the printed loopback URL in a disposable Chromium profile and use
**Connect**. The page reads the bootstrap credential from the URL fragment and
removes it from the address bar. Use the printed URL again after reloading the page.
**Refresh dashboard** replaces expired dashboard access while the terminal stays
connected. **Disconnect** followed by **Connect** reattaches and redraws the same
tmux session. Ctrl-C stops the three servers and the private tmux server.
A failed tmux shutdown reports the command's exit status.
The fixture binds only loopback. The sandbox grants its
three configured TCP ports and Unix sockets inside scratch. The profile refuses
AppleEvents and the local LaunchServices lookup requests. Use
`TRACE_SPIKE_APP_PORT`, `TRACE_SPIKE_RELAY_PORT`, and
`TRACE_SPIKE_DASHBOARD_PORT` to select unused ports when the defaults are busy.
HTTP port 80 is omitted from the printed browser origins; the launcher still
connects to the configured numeric loopback port.
The process environment contains synthetic fixture settings. The terminal uses
its own temporary directory inside its scratch HOME.
The launcher and shell use the standard Homebrew and system bin directories
on Apple Silicon and Intel Macs.
The fixture reads xterm and dashboard assets from the trusted installations at
startup. The terminal writes runtime files only inside `SCRATCH`.

Run the mocked Python and Node regressions without starting the fixture.

```sh
make test-trace-studio-local
```

For a manual browser check, start the macOS fixture and use a disposable
Chromium profile. Connect, refresh the dashboard, and verify that a scoped
dashboard request succeeds while the terminal stays attached.

## Disposable hosted fixture (STA-279 phase 2)

`phase2.py` is an experiment entrypoint, not a deployed GE feature. It has two
fixed Cloud Run modes (relay and job) and requires an explicitly configured
synthetic session, exact HTTPS relay origin, and separate ephemeral launcher and
browser authority. The synthetic app origin is not a real app login or deployment.
The browser ticket is one-use and checked before the WebSocket upgrade; the
launcher uses a separate trusted-parent bearer. The dashboard cookie is Secure,
HttpOnly and scoped to the session path. A browser that blocks the cross-site
cookie is not given a fallback that weakens its privacy settings.

The job starts one named sandbox without network egress. The disposable image
build verifies protected credential paths are absent and removes the pinned
base's root home; its final user is 65534:65534. At runtime every fixed sandbox
action requires real/effective/saved UID and GID 65534 with supplementary
groups empty or only the same GID, checks credential-path absence without
following links (inaccessible paths or links refuse), and closes inherited
extra descriptors. No runtime identity change is attempted.
The echo and dashboard children assert the same identity. The probe checks
non-root, isolated HOME, credential absence, and denied metadata and relay
connectivity before starting the fixture. The terminal is a fixed byte-echo program inside
private tmux, not an arbitrary command shell. The dashboard request adapter
accepts only the pinned synthetic dashboard's exact methods and paths over the
provider command channel. No model or private traces are needed for this test.
Both hosted listeners share the signal-driven shutdown path, without polling.
The provider CLI is required; unsupported isolation or command transport fails
closed. Refused isolation emits only a fixed category, known boolean check results,
and an allowlisted failing step and symbolic errno if available. An identity
assertion refusal can also include only the observed numeric UID/GID triplets,
supplementary GIDs and fixed expected ID. No provider
output, environment values or credential material crosses this receipt. The job deletes its
owned sandbox on exit, joins deletion even when signaled, and reports cleanup
independently. Only the atomically finalized receipt file reports acceptance; stdout points
to it without asserting success. A failed receipt write cannot report accepted
completion.

`phase2-assets.json` records the immutable parent image and upstream asset pins;
`prepare_image.py` checks clean committed source and hashes of those exact inputs
before staging an offline build context. `Dockerfile.phase2` is separate from
shared release images. The default image command verifies imports rather than
starting a listener. The fixture must never be used as a general remote terminal.

Hosted outcome: the seventh and final disposable Cloud Run Job execution
observed UID/GID triplets `[0,0,0]` and no supplementary groups despite the
image's fixed non-root user. The unchanged identity check refused admission.
Cloud Run v1's `securityContext.runAsUser` is unsupported; v2's container spec
and the named-sandbox CLI have no run UID/GID field. See the
[provider v1 reference](https://docs.cloud.google.com/run/docs/reference/rest/v1/Container#SecurityContext),
[v2 reference](https://docs.cloud.google.com/run/docs/reference/rest/v2/Container),
and [sandbox CLI reference](https://docs.cloud.google.com/run/docs/reference/sandbox-cli).
This configured hosted lane cannot satisfy the fixed identity policy. Keep
the existing chat and rows-only fallback; no additional hosted run or runtime
identity change is authorized.

The host-only experiment controller and manual Chromium harness live with this
source, not inside the deployed image. The controller requires an explicitly
approved disposable launch and verifies the clean source and image provenance.
It configures the provider-reported exact origin while the relay is private,
checks that profile before opening public transport, verifies the effective job
profile before execution, and waits for confirmed isolation admission before
starting the browser. Control requests ignore ambient proxies. Teardown steps are independent
so recording an execution or cleanup receipt cannot prevent later owned-resource
deletes. A failed hosted isolation check is not a browser acceptance result.
