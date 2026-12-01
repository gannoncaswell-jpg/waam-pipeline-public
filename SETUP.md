# Server, Reverse Proxy, and Tailnet Setup

This guide covers starting Fred, placing a reverse proxy in front of it, and publishing it over a Tailscale tailnet. All hostnames, ports, and paths below are placeholders; replace them with your own deployment values.

## Prerequisites

1. Python 3.10 or newer in a virtual environment with Fred installed:
   ```sh
   python -m venv .venv
   .venv/bin/pip install -e .
   ```
   Install any optional extras you use (`fill`, `packets`, `passkeys`, `ocr`, `release`, `thermal-gpu`, `cad`).
2. Separately supplied site assets in the repository root:
   - `hardware/cell_models/cell_models.py` and its mesh assets (required at startup; `--no-cell` does not skip asset loading).
   - Workbench typeface files (`IBM Plex Sans`) expected by the page renderer.
   - Any local calibration files (`docs/cell-calibration.json`, `docs/cell-hc-calibration.json`) required by your cell profile.

Keep all runtime secrets and state files (`.waam-token`, `.waam-tokens.json`, `.waam-auth.json`, `.waam-accounts.json`, `.waam-cell-key`) out of Git and readable only by the service account (`chmod 600` on Linux).

## 1. Running the server

Bind Fred to loopback and enforce authentication on every request:

```sh
python -m waam_pipeline.server --host 127.0.0.1 --port 8017 --require-token
```

Key flags:

- `--host 127.0.0.1` (default): keeps the plain HTTP server off the network. Do not bind `0.0.0.0` when running behind a local proxy or tunnel.
- `--port 8017` (default): local listen port.
- `--require-token`: enforces token or sign-in authentication even on loopback connections. Always pass this flag behind a reverse proxy or Tailscale tunnel.
- `--token <value>`: overrides `$WAAM_TOKEN` and the persisted `.waam-token` file. A `.waam-tokens.json` roster enables per-person token links.
- `--cell-profile lc50s|hc10`: selects the initial cell profile (`lc50s` by default).
- `--print-token`: prints `?k=` links when stdout is not a terminal. Leave this off in shared logs.

### Optional OIDC / account sign-in

To enable browser sign-in instead of raw token links, create `.waam-auth.json` in the repository root and validate it:

```sh
python -m waam_pipeline.authcheck --setup
python -m waam_pipeline.authcheck --template > .waam-auth.json
```

Fill in your provider details and `public_url` in `.waam-auth.json`, then run:

```sh
python -m waam_pipeline.authcheck
```

`public_url` must match the exact HTTPS origin users open in the browser, and `<public_url>/auth/callback` must match the OIDC redirect URI character for character. Fred re-reads `.waam-auth.json` without a restart.

### Minimal systemd service (Linux)

```ini
[Unit]
Description=Fred WAAM Planning Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=waam
WorkingDirectory=/opt/waam
ExecStart=/opt/waam/.venv/bin/python -m waam_pipeline.server --host 127.0.0.1 --port 8017 --require-token
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

## 2. Reverse proxy

Terminate TLS at the reverse proxy and forward traffic to `http://127.0.0.1:8017`.

Fred checks forwarded headers only when the TCP peer is loopback (`127.0.0.1` or `::1`). Your proxy must pass:

- `Host` (and `X-Forwarded-Host` if rewritten): checked by Fred's same-origin `POST` protection.
- `X-Forwarded-Proto: https`: tells Fred the client arrived over TLS so session cookies carry `Secure` and redirects stay on HTTPS.
- `X-Forwarded-For`: used for access logging (Fred reads the rightmost hop added by the loopback proxy).

The workbench also opens a Server-Sent Events stream at `/api/events`. Fred sends `X-Accel-Buffering: no`, and the proxy must not buffer or cut off that stream.

### Caddy example

Caddy sets the standard `X-Forwarded-*` headers and streams SSE automatically:

```caddyfile
<your-public-host> {
    reverse_proxy 127.0.0.1:8017 {
        flush_interval -1
    }
}
```

### nginx example

```nginx
server {
    listen 443 ssl http2;
    server_name <your-public-host>;

    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    location /api/events {
        proxy_pass http://127.0.0.1:8017;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }

    location / {
        proxy_pass http://127.0.0.1:8017;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        client_max_body_size 64m;
    }
}
```

## 3. Tailscale / tailnet setup

Keep Fred bound to `127.0.0.1:8017` with `--require-token`. Tailscale handles HTTPS certificates and forwards the headers Fred expects.

### Option A: Private tailnet access (`tailscale serve`)

Use `tailscale serve` when only devices signed into your tailnet should reach Fred:

```sh
tailscale up
tailscale serve --bg http://127.0.0.1:8017
tailscale serve status
```

Tailscale publishes Fred on your node's tailnet HTTPS hostname. No public ports are opened on the host firewall. If you use `.waam-auth.json`, set `public_url` to that exact `https://<your-tailnet-host>` address.

### Option B: Public HTTPS via Tailscale Funnel (`tailscale funnel`)

Use Funnel only if users outside the tailnet (or an external OIDC redirect flow) need to reach Fred over public HTTPS. Ensure `--require-token` is active and `.waam-auth.json` passes `authcheck` before enabling Funnel:

```sh
tailscale funnel --bg --https=8443 http://127.0.0.1:8017
tailscale funnel status
```

You can also serve on `--https=443` if port 443 is free on your Tailscale node. Match `public_url` in `.waam-auth.json` to the exact Funnel URL (including `:8443` if you use port 8443), and register `<public_url>/auth/callback` in your identity provider.

### Turning off Tailscale exposure

```sh
tailscale funnel reset
tailscale serve reset
```

## 4. Verification checklist

1. Confirm Fred is listening only on loopback (`127.0.0.1:8017`), not `0.0.0.0`.
2. Run `python -m waam_pipeline.authcheck` and confirm it reports `PASS` (if `.waam-auth.json` is configured).
3. Open the HTTPS URL in a browser and confirm sign-in completes, `/api/events` stays connected, and saving a setting (`POST`) does not return `403 cross-site request refused`.
