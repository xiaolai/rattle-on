# Run the HTTPS endpoint

Use a Linux service account with the worker already running. The HTTP process
uses the same state directory, grant store, targets and local gateway as the
worker. Install matching release contents. The service account is the trusted operator. Keep the checkout,
configuration and adapters private to that account. The service binds a
single interface. Restrict traffic to the intended clients with network ACLs.

## Configure

Use a certificate trusted by your clients with a SAN for the exact URL host.
Keep the private key outside the checkout, readable only by the service account.
Create `~/.config/rattle-server/http.conf` with mode 0600. Replace the example
values, including the port in the authority when the URL uses a nondefault port.

```ini
RATTLE_HTTP_HOST=192.0.2.10
RATTLE_HTTP_PORT=8443
RATTLE_HTTP_AUTHORITY=mcp.example.org:8443
RATTLE_TLS_CERT=/absolute/path/to/fullchain.pem
RATTLE_TLS_KEY=/absolute/path/to/private.key
```

If you override `RATTLE_STATE` or `RATTLE_REGISTRY` for the worker, use the same
absolute paths here and administer grants against that state. Use a dedicated
owner for each client. From the release root, issue a key to a new private file.

```sh
umask 077
python3 scripts/auth.py issue example-agent admission --out "$HOME/example-agent.key"
```

Limit operations with `--scopes` as needed. Transfer the key through a secret
manager. Revoke all keys of an owner with `python3 scripts/auth.py revoke example-agent`.
Use a new owner to rotate with overlap. Jobs belong to the original owner.
Revocation denies subsequent requests. It does not cancel accepted jobs.

## Install and update

Extract a reviewed archive to a fresh directory under the service account.
From that directory, with Python 3.11+ and uv available, run the following.

```sh
set -eu
umask 077
root="$HOME/.local/share/rattle-server"
(cd mcp_bridge && uv sync --frozen --no-dev)
mkdir -p "$root" "$HOME/.config/systemd/user"
ln -sTf "$PWD" "$root/http-next"
mv -Tf "$root/http-next" "$root/http-current"
install -m 600 deploy/rattle-http.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable rattle-http
systemctl --user restart rattle-http
```

For startup before login, an administrator must enable lingering for the service
account. Check with `loginctl show-user "$USER" -p Linger`.
If the private interface is still down at boot, the user service retries every
ten seconds. Process startup alone does not demonstrate readiness.
Run the [HTTPS smoke check](../mcp_bridge/README.md) from a client. Inspect
`systemctl --user status rattle-http` if startup fails. Before handing out keys, POST to the deployed URL without credentials (401),
with a query parameter (400), and with a foreign Origin (403). Confirm the
direct listener and any proxy reject unexpected Host headers. With disposable
test grants, verify that duplicate, malformed and revoked credentials fail
(401), authenticated GET fails (405) and a body over 64 KiB fails (413).
Try the expected hostname with a wrong port, an Origin with a suffix added
to the hostname and a same-host Origin using HTTP. Expect 403 in each case.
Probe plaintext HTTP on each external listener with a dummy Bearer value
only. Reject any deployment that processes the call or redirects credentials.
Use a targets-only grant to list targets and confirm it cannot start a job.
Create a job as owner A. Verify owner B cannot poll it, read results, or use
its design. Revoke A's key and check that its next tool call returns 401
while B retains access to B's own jobs. Remove disposable grants afterward.
For proxy deployments, confirm logs exclude authorization headers and the
plaintext backend cannot be reached from another host. Check configuration
before enabling the unit. Persistent startup errors retry until stopped. Monitor certificate
expiry and restart this unit after renewing certificates. Roll back by
repeating the install from the previous release. To disable the listener,
run `systemctl --user disable --now rattle-http`. The worker remains available.

## Transport boundary

The endpoint implements stateless MCP Streamable HTTP with JSON responses.
Use POST for each MCP message. There is no persistent event stream or session
cookie. Poll job status for long-running proofs. Requests require a single
Authorization header, the configured Host, and either no Origin or the exact
HTTPS origin. Query parameters are rejected. The HTTP body limit is 64 KiB.
The inner gateway request has a separate 16 KiB limit. Authenticated requests
are limited to eight per owner and 32 per process. A slow body times out
after ten seconds. Back off on 503 and check service capacity and grant store
health before retrying. A proof runs independently of the HTTP request.

A reverse proxy can terminate TLS if the backend binds only to loopback.
In that case omit both TLS variables, forward the public Host and Authorization
unchanged, disable request/header logging, set timeouts and rate limits,
and keep the backend private. Never expose a plaintext bearer endpoint.
