# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| 0.9.x   | ✅ Active |
| < 0.9   | ❌ Upgrade |

## Reporting a Vulnerability

**Do NOT open a public issue for security vulnerabilities.**

Email: **hello@qa10.io** (put "Security" in the subject)

Response time:
- Acknowledgment: 24 hours
- Assessment: 72 hours
- Fix (critical): 7 days

## Security Architecture

### Authentication

BeHive has one optional API key. It protects both servers: the REST API (port 8091) and the
MCP server (port 8090).

```bash
# Docker Compose: in .env next to docker-compose.yml.
# `behive serve`: in its environment or in ~/.behive_runtime.env (BEHIVE_ENV_FILE names
# another file). It does not read ./.env.
BEHIVE_API_KEY=<long random value, for example from: openssl rand -hex 32>
```

`BEHIVE_AUTH_TOKEN` is read when `BEHIVE_API_KEY` is empty. An empty or whitespace-only value
counts as not set.

When a key is set:
- Every request to the API and to the MCP server must send it as `Authorization: Bearer <key>`
  or `X-API-Key: <key>`. Without it the answer is `401 {"detail": "Invalid or missing API key"}`.
  The key is not accepted in the URL or in a cookie.
- This covers reads as well as writes: missions, reports, claims and search, the
  `/intelligence/*` and `/federation/*` routes, `/byok`, both brand-check routes, the event
  stream, and every call to `/mcp`, `initialize` and `tools/list` included. A route added
  later is covered by default.
- Open without the key: `GET /health` on the API (version, mission and claim counts, the
  database host and name or a short connection error; no stored content) and, on both ports,
  the generated API documentation `/docs`, `/redoc` and `/openapi.json` (the schema only).
- The MCP tool `research_topic` calls the API on loopback and passes the configured key on.
  Both servers must therefore run with the same key; `behive serve` and the Docker image
  start them together from one environment. If the API refuses the call, the tool result
  is an error (`isError: true`).
- The key is compared in constant time.

At start the API prints whether a key is required. Check that line after every change.

When no key is set (the default): nothing is checked and every route is open. This is meant
for a server that only listens on 127.0.0.1, which is the default (see Network Security).
`behive serve --host <another address>` without a key still starts, and prints a warning
that names `BEHIVE_API_KEY`.

How clients send the key:

```bash
curl -H "Authorization: Bearer $BEHIVE_API_KEY" http://localhost:8091/missions
curl -H "X-API-Key: $BEHIVE_API_KEY" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' http://localhost:8090/mcp
```

An MCP client must send the same header with every request. Clients that connect to an HTTP
MCP server usually have a `headers` setting for it, for example:

```json
{
  "mcpServers": {
    "behive": {
      "url": "http://localhost:8090/mcp",
      "headers": { "Authorization": "Bearer <key>" }
    }
  }
}
```

A client that cannot set request headers cannot use a BeHive server that has a key; put a
local bridge that can set them in between. The Python client (`BeHiveClient`) reads
`BEHIVE_API_KEY` (or `BEHIVE_AUTH_TOKEN`) or takes `api_key=`. Browser `EventSource` cannot
send headers: read `/research/{id}/events` with `fetch` instead.

### Rate Limiting

The API (port 8091) has a built-in rate limit per client address, kept in memory per process:

| Endpoint | Limit |
|----------|-------|
| General (all) | 60 requests/min |
| `/research` POST | 5 requests/min |

Sliding window; the answer is `429 Too Many Requests` with a `Retry-After` header. Refused
(401) requests count as well. The MCP server (port 8090) has no rate limit of its own. The
brand check also accepts at most 10 requests per hour for one brand name.

The client address is the address of the TCP peer. `X-Forwarded-For` is not read by BeHive.
Behind a reverse proxy, uvicorn replaces the peer address with the client from
`X-Forwarded-For` only when the peer is listed in `FORWARDED_ALLOW_IPS` (default
`127.0.0.1`), so clients of a proxy on the same host are counted separately and the header
from any other peer is ignored. If the proxy reaches BeHive from another address (with
Docker Compose: the gateway address of the Compose network), put that address in
`FORWARDED_ALLOW_IPS`; otherwise all clients of the proxy share one limit.

### Security Headers

API responses (port 8091), except the 429 answer of the general limits, CORS preflight answers
and the answer to an unexpected server error (500), include:
- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
- `X-XSS-Protection: 1; mode=block`
- `Strict-Transport-Security: max-age=31536000; includeSubDomains`
- `Referrer-Policy: strict-origin-when-cross-origin`

### CORS

One variable for both servers, read at start: `BEHIVE_CORS_ORIGINS`, a comma-separated list
of origins.

```bash
# Default: empty. No Access-Control-* header is sent, so a page from another
# origin cannot read any answer.

# Allow your own front ends:
BEHIVE_CORS_ORIGINS=https://yourdomain.com,https://app.yourdomain.com
```

- Listed origins are allowed, with credentials. Any other origin gets no CORS header at all.
- `*` has to be set explicitly. It allows every origin and never allows credentials.
- A preflight from an allowed origin needs no key. A 401 or 429 answer to an allowed origin
  carries the CORS headers, so the page can read the status.

CORS only tells browsers what a page may read. It is not access control: use the API key.

### Network Security (Self-Hosted)

Defaults:
- `behive serve` listens on `127.0.0.1` (API 8091, MCP 8090). `--host` sets another address
  for both servers.
- The Docker image runs `behive serve --host 0.0.0.0` inside the container; who can reach it
  is decided by the published ports.
- `docker-compose.yml` publishes every port on `127.0.0.1`. The API and MCP ports can be
  published on another address with `BEHIVE_BIND` (for example `BEHIVE_BIND=0.0.0.0`); set
  `BEHIVE_API_KEY` first. The database ports (PostgreSQL 5433, Neo4j 7474 and 7687, Qdrant
  6333) are always published on `127.0.0.1` and have no such switch. Ports published by
  Docker are not filtered by host firewalls such as ufw, which is why the address is fixed
  in the Compose file. Compose passes `BEHIVE_API_KEY`, `BEHIVE_AUTH_TOKEN`,
  `BEHIVE_CORS_ORIGINS` and `FORWARDED_ALLOW_IPS` from `.env` to the container.

Recommended production setup:

```
Internet → Reverse Proxy (Caddy/nginx + TLS) → BeHive API and MCP (127.0.0.1) with BEHIVE_API_KEY
```

**Do NOT** expose BeHive directly to the internet without a reverse proxy: BeHive itself
speaks plain HTTP, so the key would travel unencrypted. Use:
- Caddy with automatic HTTPS
- Or nginx with Let's Encrypt

### Database Security

- The connection comes from `DATABASE_URL` or `BEHIVE_DB_URL` (or the `HIVE_PG_*` variables)
- `docker-compose.yml` contains default passwords for PostgreSQL and Neo4j. They are public
  in this repository: set `POSTGRES_PASSWORD` and `NEO4J_PASSWORD` in `.env` before the
  first start. The defaults stay in the file because changing them would lock existing
  volumes out; a password changed later must also be changed inside the database (the
  volume keeps the old one). Qdrant runs without authentication
- The database ports are published on `127.0.0.1` only (see above); the containers reach
  each other over the Compose network

### Secrets Management

**Never commit:**
- `.env` files (gitignored)
- API keys or tokens
- Database passwords
- Private keys or certificates

Use environment variables or a secrets manager (AWS Secrets Manager, Vault, etc.) in production.

### Docker Security

The Dockerfile:
- Uses multi-stage build (minimal attack surface)
- Runs as non-root user (`behive:behive`)
- Includes health checks
- No unnecessary packages

### Input Validation

- All API inputs validated via Pydantic models
- SQL queries use parameterized statements for request values
- Mission ids are generated by the server, never taken from the request

## Security Checklist for Deployers

- [ ] Set `BEHIVE_API_KEY` before BeHive is reachable from anything but the local machine
- [ ] Use reverse proxy with TLS (Caddy recommended)
- [ ] Set strong `POSTGRES_PASSWORD` and `NEO4J_PASSWORD` (the Compose defaults are public)
- [ ] Set `BEHIVE_CORS_ORIGINS` only to your own domain(s); leave it empty otherwise
- [ ] Set `FORWARDED_ALLOW_IPS` to your reverse proxy's address if it is not `127.0.0.1`
- [ ] Keep BeHive updated to latest version
- [ ] Monitor rate limit 429 responses for abuse
- [ ] Keep `BEHIVE_BIND` and the database ports on `127.0.0.1` unless you mean to open them
- [ ] Back up your database regularly
- [ ] Review Docker network settings (don't expose internal services)
