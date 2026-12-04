# Local Trace Studio spike

The fixture runs one disposable terminal and the installed Trace to Skill
dashboard over one launcher connection. Each run gives the page and relay
distinct hostnames under the same private `.localhost` site. The dashboard
cookie belongs to the relay hostname. TTS reads synthetic in-memory state and
retains its original Host, Origin and review-token checks. The adapter scopes
the dashboard's asset URLs to the session path.

Create a fresh directory beneath `~/.cache/ge-trace-studio/` for `SCRATCH` on
each launch. Stage fresh copies of the trusted installed TTS source at
`SCRATCH/tts/trace_to_skill` and the locally installed xterm assets at
`SCRATCH/assets/xterm.js` and `SCRATCH/assets/xterm.css`. Use an existing
repository virtual environment and its Python runtime directory. Run from the
worktree.

```sh
scripts/trace_studio_spike/run-isolated.sh "$SCRATCH" "$VENV" "$PYTHON_RUNTIME" \
  "$SCRATCH/tts" "$VENV/bin/python" \
  -m scripts.trace_studio_spike.local \
  --scratch "$SCRATCH" --xterm-js "$SCRATCH/assets/xterm.js" \
  --xterm-css "$SCRATCH/assets/xterm.css"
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
The fixture reads the xterm and dashboard assets at startup. Use a fresh
`SCRATCH` on restart because the terminal can write to the previous run's
scratch files.
To run browser automation inside the sandbox, stage its browser binary and
libraries inside scratch.

Run the transport authorization and fixture lifecycle tests under the same profile.

```sh
scripts/trace_studio_spike/run-isolated.sh "$SCRATCH" "$VENV" "$PYTHON_RUNTIME" \
  "$SCRATCH/tts" "$VENV/bin/python" \
  -m pytest --noconftest --confcutdir "$PWD" -p no:cacheprovider -q \
  scripts/trace_studio_spike/test_relay.py \
  scripts/trace_studio_spike/test_launcher_transport.py \
  scripts/trace_studio_spike/test_local_lifecycle.py \
  scripts/trace_studio_spike/test_dashboard_fixture.py
```

Run the browser client regressions with mocked browser APIs.

```sh
node --test scripts/trace_studio_spike/test_browser_client.cjs
```
