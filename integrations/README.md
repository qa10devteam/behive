# Agent Integrations

BeHive ships with ready-made skills for popular AI agent frameworks.

## Hermes Agent

Copy the skill to your Hermes installation:

```bash
cp -r integrations/hermes ~/.hermes/skills/research/behive-research
```

Or install from the running agent:
```
> Load skill behive-research
```

The skill enables deep research via MCP or REST API. Hermes will automatically use BeHive when you ask it to research a topic.

**MCP Setup** (recommended — zero-code integration):

Add to `~/.hermes/config.yaml`:
```yaml
mcp_servers:
  behive:
    url: http://localhost:8090/mcp
    transport: streamable-http
    # only when the BeHive server has an API key (BEHIVE_API_KEY):
    # headers:
    #   Authorization: "Bearer <key>"
```

## API key

A self-hosted BeHive listens on `127.0.0.1` and has no key by default. When the server is
started with `BEHIVE_API_KEY`, every request to the API (port 8091, except `GET /health`) and
every request to the MCP server (port 8090, `initialize` and `tools/list` included) must send
`Authorization: Bearer <key>` or `X-API-Key: <key>`; without it the answer is HTTP 401.

- MCP clients: add the header in the client's settings for the server, as in the examples on
  this page. A client that cannot set request headers cannot use a server that has a key.
- REST (curl in the skills): export `BEHIVE_API_KEY` where the agent runs and add
  `-H "Authorization: Bearer $BEHIVE_API_KEY"` to each call.

## OpenClaw

Install the skill:

```bash
cp -r integrations/openclaw ~/.openclaw/workspace/skills/behive-research
```

Or via ClawHub (when published):
```bash
clawhub install behive-research
```

Then ask your OpenClaw agent:
> "Research the AI chip market deeply"

The agent will call BeHive's API, poll for completion, and deliver the structured report.

## Claude Desktop (MCP)

Add to your Claude Desktop config (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "behive": {
      "url": "http://localhost:8090/mcp",
      "transport": "streamable-http"
    }
  }
}
```

If the server has an API key, the client must send `Authorization: Bearer <key>` with every
request (see [API key](#api-key)). Where the client has a header setting for a URL server it
looks like `"headers": { "Authorization": "Bearer <key>" }` in the `behive` entry; a client
without one needs a local bridge that can set request headers.

Restart Claude Desktop. BeHive tools appear automatically.

## Cursor / Windsurf / Any MCP Client

Add the MCP server URL `http://localhost:8090/mcp` (Streamable HTTP transport) in your editor's MCP settings. If the server has an API key, also set the request header `Authorization: Bearer <key>` there.

## n8n

Install the community node:
```bash
# In n8n Settings → Community Nodes → Install
n8n-nodes-behive
```

Or via npm:
```bash
cd ~/.n8n
npm install n8n-nodes-behive
```

Provides **BeHive** node (research, search, missions) and **BeHive Trigger** (poll for completed missions).
