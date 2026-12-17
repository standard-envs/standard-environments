# Platform relay

The relay is how a user's own model server (LM Studio, Ollama, vLLM, a LiteLLM
proxy) becomes reachable by the platform without the user exposing anything.
The user runs `frpc` with a config the app rendered; the connector dials out to
`frps` here; the platform LiteLLM reaches the model on the port we assigned.

Pieces, all pinned to frp `0.71.0` (`frp-release.toml`):

- `frps.toml` — the server. Public TLS bind on 7000; assigned ports bound on
  loopback; every login and proxy decided by the GE plugin.
- `ge-relay.service` — systemd unit running `/opt/ge-relay/frps`.
- The plugin is the API route `POST /relay/plugin/<token>`
  (`ge_api.routers.relay_plugin`). frps sends no auth header to plugins, so
  set `GE_RELAY__PLUGIN_TOKEN` and put the same value as the last path segment
  in the installed `/etc/ge-relay/frps.toml`'s `[[httpPlugins]]` block.
  Leave the placeholder in the checkout. Keep frps and the API on one host
  over loopback as shipped. To put TLS between them, give `addr` an `https://`
  URL and add `tlsVerify = true` to the block, with a certificate the relay
  host's system CAs trust: frps 0.71.0 does not verify an `https://` plugin
  otherwise.

<!-- Review finding (connector CA) shown invalid: `connector_config.py:65-76` renders
`transport.tls.trustedCaFile` and `serverName` into every frpc.toml, and the API serves the CA
from `GE_RELAY__TLS_CA_FILE` (`endpoints.py`), refusing registration while it is unset. -->

Install:

```bash
sudo useradd --system --home /opt/ge-relay --shell /usr/sbin/nologin ge-relay
sudo mkdir -p /opt/ge-relay /etc/ge-relay/tls /var/log/ge-relay
sudo curl -sSL -o /opt/ge-relay/frp.tar.gz \
  https://github.com/fatedier/frp/releases/download/v0.71.0/frp_0.71.0_linux_amd64.tar.gz
echo "84f27e39f11169f7adcef8e8b70c9329de17747b1f14dad9fb95eef5682ea716  /opt/ge-relay/frp.tar.gz" | sudo sha256sum -c && \
sudo tar -xzf /opt/ge-relay/frp.tar.gz -C /opt/ge-relay --no-same-owner --strip-components=1 frp_0.71.0_linux_amd64/frps && \
sudo chmod 0755 /opt/ge-relay/frps && sudo rm /opt/ge-relay/frp.tar.gz
sudo install -o root -g ge-relay -m 0640 infra/relay/frps.toml /etc/ge-relay/frps.toml
sudoedit /etc/ge-relay/frps.toml  # Replace PLUGIN_TOKEN in the installed copy.
sudo install -m 0644 infra/relay/ge-relay.service /etc/systemd/system/ge-relay.service
sudo chown -R ge-relay:ge-relay /var/log/ge-relay
```

Install the certificate for `GE_RELAY__PUBLIC_HOST` and its private key before starting
the service. Replace the source paths with the files from your certificate provider:

```bash
sudo install -o root -g ge-relay -m 0644 /path/to/fullchain.pem /etc/ge-relay/tls/fullchain.pem
sudo install -o root -g ge-relay -m 0640 /path/to/privkey.pem /etc/ge-relay/tls/privkey.pem
sudo systemctl daemon-reload && sudo systemctl enable --now ge-relay
```

Platform settings that must agree with `frps.toml`:

```
GE_RELAY__PUBLIC_HOST=relay.example.com   # what users' connectors dial
GE_RELAY__PUBLIC_PORT=7000
GE_RELAY__INTERNAL_HOST=127.0.0.1         # where LiteLLM/API reach assigned ports
GE_RELAY__PORT_RANGE=20000-20999          # == allowPorts
GE_RELAY__PLUGIN_TOKEN=<random>           # last path segment of the plugin route
```

Security posture (ADR-0006): one token authorises one endpoint and exactly its
assigned port; unknown users, wrong ports, and non-TCP proxies are rejected at
the plugin; assigned ports are never public; the user never types a URL.
