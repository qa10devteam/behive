# Changelog

All notable changes to BeHive are documented here.

## [0.9.0] — 2026-12-27

### Security
- With an API key set (`BEHIVE_API_KEY`), every route of the API except `GET /health` and every call to the MCP server (`/mcp`, `initialize` and `tools/list` included) needs the key; before, only `POST /research` asked for it. The check is attached to both apps as a whole, so a route added later is covered by default. The generated schema pages `/docs`, `/redoc` and `/openapi.json` stay open. The answer without the key is the same `401 {"detail": "Invalid or missing API key"}`
- `BEHIVE_AUTH_TOKEN` (the name `.env.example` documented) is read when `BEHIVE_API_KEY` is empty. An empty or whitespace-only value counts as not set. The key is accepted as `Authorization: Bearer <key>` or `X-API-Key: <key>` and compared in constant time
- The MCP tool `research_topic` passes the configured key to the API (with a key set it could not start a mission before), and an API refusal is returned as an error result (`isError: true`)
- `behive serve` listens on `127.0.0.1` by default (was `0.0.0.0`). Started on another address without a key it prints a warning that names `BEHIVE_API_KEY`
- The API prints at start whether a key is required. `~/.behive_runtime.env` may use `export NAME=value`, and a blank key in the environment no longer hides the key in that file. `SECURITY.md` and `.env.example` say that `behive serve` does not read `./.env`; only Docker Compose does
- `research_topic` calls the API at the address and port of its own `behive serve`; before, it always used 127.0.0.1 and failed with `--host <one address>`
- A `behive serve` that is stopped or killed stops its MCP server too. Before, the MCP process could stay behind, keep port 8090 and keep answering with the old key and settings after a restart
- `docker-compose.yml` publishes every port on `127.0.0.1` (the API and MCP ports can be opened with `BEHIVE_BIND`; the PostgreSQL, Neo4j and Qdrant ports cannot) and passes `BEHIVE_API_KEY`, `BEHIVE_AUTH_TOKEN`, `BEHIVE_CORS_ORIGINS` and `FORWARDED_ALLOW_IPS` to the container; before, a key set in `.env` never reached the server
- CORS comes from one variable, `BEHIVE_CORS_ORIGINS`, for both servers and is empty by default: no origin is allowed (before: any origin, on the API with credentials). `*` works only when set explicitly and never with credentials
- The rate limit counts by the peer address and no longer reads `X-Forwarded-For` itself; the header is honoured only from proxies listed in `FORWARDED_ALLOW_IPS` (uvicorn, default `127.0.0.1`)

### Upgrade notes
- If you run with `BEHIVE_API_KEY`: reads now need the key as well. Add `Authorization: Bearer <key>` (or `X-API-Key`) to every REST call except `GET /health`, and to the configuration of every MCP client (`"headers"` of the server entry). A browser `EventSource` cannot send the header; read `/research/{id}/events` with `fetch`
- If other machines reach `behive serve` directly: start it with `--host 0.0.0.0` (or the address you need) and set `BEHIVE_API_KEY`. The Docker image still listens on every interface inside the container
- Docker Compose: the API, MCP and database ports are no longer reachable from other machines. Set `BEHIVE_BIND=0.0.0.0` (and `BEHIVE_API_KEY`) in `.env` to publish the API and MCP ports again; reach the databases through the Compose network or an SSH tunnel. The default database passwords are unchanged: set `POSTGRES_PASSWORD` and `NEO4J_PASSWORD` yourself
- If a browser front end on another origin calls BeHive: list its origin in `BEHIVE_CORS_ORIGINS`; the default no longer allows any origin
- If BeHive runs behind a reverse proxy that is not on `127.0.0.1` (for example a proxy on the host in front of the Compose container): add the proxy's address to `FORWARDED_ALLOW_IPS`, otherwise all its clients share one rate limit
- Without a key every route still answers without one, as before; what changes for such an installation is the listen address, the CORS default and the published Compose ports, as listed above

## [0.8.1] — 2026-12-11

### Added
- Claim context: source extraction may return, next to each verbatim claim, a short context object (`subject`, `document`, `jurisdiction`, `period`). Every field must itself be a short verbatim span of the same source excerpt (one line, 2-120 characters, no URL, not the claim) and is dropped otherwise. Context never decides whether a claim is accepted and is not evidence. It is stored in the new nullable column `hive_claims.claim_context` (jsonb) and reaches the report synthesis only as data; the report's source list shows it after each cited claim. Existing claims are not backfilled
- Missions accepted by `POST /research` (or the MCP `research_topic` tool) that were still waiting in status `queued` when the API stopped are scheduled again when it starts, oldest first, with their own depth and scale; no other mission is touched

### Changed
- The source-extraction model call has a named answer budget, `EXTRACTION_MAX_TOKENS = 2048` (was 1024), so answers that carry context are not cut off
- One invalid model answer (not JSON, or not an array of claim objects) for one document no longer stops the source-extraction pass: that document fails alone, keeps no claims and stays pending for the next pass, and the pass goes on (status `partial`). Three failed documents in a row, or a pass without any valid answer, still fail the pass as before

### Upgrade notes
- Apply `src/behive/migrations/20261130_claim_context.sql` (`ALTER TABLE hive_claims ADD COLUMN IF NOT EXISTS claim_context jsonb`) by hand; BeHive never runs DDL itself. Without the column BeHive works as before and logs one warning per process when it cannot store context. The file now ships in the wheel and the sdist (`behive/migrations/`)
- Run one API process per database (`behive serve --workers 1`, the default): the mission queue and the resume of queued missions work within one process
- If the database is unreachable when the API starts, queued missions stay `queued` until the next start

## [0.8.0] — 2026-11-19

### Added
- Primary legal sources: CELEX, ELI and Sejm-print identifiers are read from source URLs; acts are fetched through the EU Publications Office (CELLAR), the ELI API and the Sejm API instead of the EUR-Lex website (which answers bots with an empty HTTP 202 page). CELEX ids with a parenthesised suffix such as `52023XC0914(01)` are kept intact
- Pre-scout routes an EUR-Lex act with a CELEX id to CELLAR (`legal_act` / `cellar`) when EUR-Lex answers its HEAD request with the empty 202 page, and treats LEX (`sip.lex.pl`, login only) as a BYOK gap; no login is attempted
- Harvest fetches legal acts through those APIs even when the EUR-Lex or Sejm domain is on the reputation blacklist (only acts; every other URL of a blacklisted domain is still removed and the domain stays blacklisted); an empty legal fetch never counts against the domain
- Within one harvest run each act is stored once; further URLs of the same act are skipped as `duplicate_act`
- Sources whose stored title is a URL are rescored by the act's official title before the 5/15 relevance filter; a rescore never lowers a source's scores and never drops a source below the filter
- One INFO log line per skipped source with a fixed reason (`score_filter`, `domain_blacklist`, `prescout_skip`, `drone_skip`, `cache_skip`, `byok_gap`, `legal_fetch_empty`) and one `skip_summary` line per mission
- Optional reasoning effort per mission (`reasoning_effort`: `low`, `medium` or `high`) and optionally a different one for the report synthesis (`synthesis_effort`), in `POST /research` and the MCP `research_topic` tool; sent to the model bridge as `X-BeHive-Effort`; without the fields nothing changes

### Changed
- CI runs on GitHub-hosted runners with a PostgreSQL service container; the test suite routes every direct database connection through its safety guard (a connection to the production database name outside an isolated test network is refused) and terminates pipeline processes a test leaves running

### Removed
- Dead writes to the `hive3_mission_memory` and `hive3_calibration_log` tables (absent in deployed databases) and the broken "intelligence closure" call in the synthesis

## [0.7.0] — 2026-11-17

### Added
- Mission status is honest: `done` requires a report and at least one useful (non-`regex_fallback`) claim; API and MCP show the reason for `empty` and `error`
- Every model call in the process phase is capped by the phase deadline (`BEHIVE_PHASE_DEADLINE`); the process phase ends by itself before the deadline
- Test-suite safety: `tests/conftest.py` refuses to start without `BEHIVE_TEST_DB=1` and a non-production target
- Seeded mission fixtures (`seeded_mission`) so the main suite no longer depends on production data
- Blocking ruff checks (F821, F811, F601) in CI
- Model calls carry the headers `X-BeHive-Mission` and `X-BeHive-Phase` (a validated mission id and phase name, nothing else), so the model bridge can attribute every call and its tokens to a mission
- Mission status documentation (README, quickstart): statuses, phases, `/status` fields, HTTP 409 from `/report`, MCP output and every reason text

### Fixed
- Scout sequence `hive_sources_id_seq` is never dropped; it is created only when missing and never rewound
- DDL guard: `information_schema` is checked before `ALTER TABLE ... ADD COLUMN`
- Wikipedia requests carry the BeHive User-Agent on every request, including shared sessions
- `queen_feedback._db_connect` recursion (hung the test run)
- Dead `prescout` INSERT referencing removed modules
- API Scout takes `hive_content` ids from `hive_content_seq`, as harvest does (no more `hive_content_pkey` collisions)
- CI test step sets the consent env (`BEHIVE_TEST_DB=1`) required by the conftest guard

### Changed
- Process-phase model calls go through `llm.complete` only; SGLang is used only when a local server answers
- Removed dead `run_full_coverage.sh` (referenced nonexistent paths)
- The relevance gate and claim extraction run up to 4 model calls at once (`BEHIVE_GATE_CONCURRENCY`, `BEHIVE_A3_CONCURRENCY`: default 4, clamped to 1..4, previously 2), matching the model bridge's four slots
- The Singularity Room bridge sends only useful claims (not `regex_fallback`, longer than 20 characters) and only from missions with a product; a mission without a product sends nothing

## [0.6.0] — 2026-08-13

### Added
- **Entity Anchoring** — Queen task generation enforces 60%+ entity-specific queries (eliminates topic drift)
- **direct_url scout method** — fetch known API endpoints directly (KRS, VAT Biała Lista, company sites)
- **Context Providers subsystem** — pluggable context injection for domain-specific knowledge
- **AI Brand Visibility Checker** — free tool endpoint for brand SERP analysis
- **Federated Knowledge Network** — cross-instance knowledge sharing protocol
- **llms.txt** — AI discoverability metadata

### Fixed
- Graph engine single-instance PID lock prevents zombie process accumulation
- PostgreSQL schema compatibility (DuckDB syntax migration)

### Security
- All hardcoded database credentials removed from test files
- Production password rotated; credentials now read from environment variables only
- Git history scrubbed of leaked test credentials (BFG)

### Changed
- Synth module streamlined (491-line rewrite, faster report generation)
- API scout sources expanded (+152 entries, 70+ categories)

## [0.1.0] — 2026-07-28

### Added
- Initial public release
- V4 pipeline: dual-model extraction (Haiku bulk + Sonnet enrichment)
- Quality scoring system (5 dimensions, 0.55 gate, 0.82+ avg achieved)
- REST API with 27 endpoints + SSE streaming
- MCP server (Streamable HTTP, port 8090)
- Knowledge graph integration (Neo4j)
- 70+ API sources across 37 categories
- 8-layer stealth drone architecture
- Docker Compose self-hosted setup
- Agent integrations (Hermes, OpenClaw, Claude Desktop, Cursor, n8n)
- n8n community node (`n8n-nodes-behive` on npm)
- PyPI package (`pip install behive`)
- CLI with animated research visualization

### Benchmarks (v0.1.0)
| Topic | Claims | Quality | Duration |
|-------|--------|---------|----------|
| NVIDIA GPU market | 290 | 0.797 | 8 min |
| OpenAI GPT-5 | 574 | 0.789 | 12 min |
| EU AI Act | 267 | 0.759 | 6 min |
| Meta Llama 4 | 568 | 0.821 | 11 min |
