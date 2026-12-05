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
