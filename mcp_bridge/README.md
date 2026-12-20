# Rattle On MCP

## Remote HTTPS

Use an MCP client that supports Streamable HTTP and bearer authentication.
Specify the endpoint URL and paste the key into the client's secret field.
For clients with custom headers, the equivalent configuration is below.
Replace the placeholder through your client's secret manager. Variable expansion
depends on the client. Never put a key in a URL or commit a populated file.

```json
{
  "mcpServers": {
    "rattle": {
      "type": "http",
      "url": "https://mcp.example.org:8443/mcp",
      "headers": {"Authorization": "Bearer <secret-key>"}
    }
  }
}
```

This endpoint uses operator-issued bearer keys. Clients that only support
interactive OAuth need a transport with custom header support. All twelve tools
are discoverable. A grant limits which calls and targets are allowed.
Use a separate key and owner for each agent.

Operators can [deploy the service](../deploy/HTTP.md) and run this optional
SDK smoke check from this directory with a key that allows `doctor`.

```sh
RATTLE_URL=https://mcp.example.org:8443/mcp RATTLE_KEY_FILE=/private/path/to/key \
  uv run --frozen python ../scripts/smoke_http.py
```

For a private CA, configure the client's trust store first. The smoke check
also accepts `SSL_CERT_FILE` pointing to the CA certificate. Never disable TLS
verification. A 401 means the key is missing, invalid or revoked. A 403 at
the transport layer indicates a Host or Origin mismatch. A tool error may
indicate insufficient permissions or an invalid job. Check the grant before
retrying. After a timeout, check `rattle_jobs` before repeating a submission.

## Local stdio

Run this stdio process on the agent host with Python 3.11+ and uv.
Use an absolute checkout path in your MCP client configuration.
The example uses a delegated key and a preconfigured SSH destination.

```json
{
  "mcpServers": {
    "rattle": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "/absolute/path/mcp_bridge", "python", "bridge.py"],
      "env": {
        "RATTLE_SSH": "user@example.test",
        "RATTLE_KEY_FILE": "/private/path/to/client-key"
      }
    }
  }
}
```

SSH runs in batch mode and requires an already trusted host key.
Use a destination name from local SSH configuration for custom ports.
Omit RATTLE_SSH for a local rattlectl on PATH.
RATTLE_KEY_FILE selects delegated access via rattlectl --gateway. Use a
private, single-line key file. The bridge rereads it for each request and
passes the key only through stdin. Omit the variable only for a trusted
operator running rattlectl directly. Keep client keys and SSH configuration
outside the repository.

Call rattle_capabilities, rattle_doctor and rattle_targets without arguments.
Use `rattle_version()` to compare the last observed installation with the pinned revision. Use
`rattle_upstream_status()` to read the last cached upstream check. Neither tool
starts a network check, build or upgrade. Both transports use the same
`version` and `upstream_status` scopes. Existing keys retain their original scopes.

Queue rattle_predesign(target). Poll rattle_status(id) and inspect
rattle_result(id). With a successful design ID, call rattle_verify(target,
design, adapter) or rattle_audit(target, design, adapter). Inspect the job
receipt before accepting a result. Use rattle_jobs() to find recent work
and rattle_cancel(id) to stop an unfinished job. A transport timeout can
occur after submission, so check jobs before resubmitting.

From this directory run `uv run --frozen python -m unittest discover -s tests`.
On a test host run `uv run --frozen python ../scripts/smoke_stdio.py` with the same environment
as the client. This uses the MCP SDK to initialize a real stdio session,
assert the twelve tool names and invoke rattle_doctor. It checks transport and
access, without starting a proof job.
