# notebooklm-mcp-server

> **Bring Google NotebookLM into Claude Code, Claude Desktop, Cursor, or any MCP client.**

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) server that exposes Google NotebookLM as a set of tools — let your AI assistant create notebooks, upload sources, ask grounded questions, generate audio/video overviews, mind maps, slide decks, and more.

Built and maintained by [cezial](#).

---

## Status

**Beta.** Used in production internally for design review workflows (`ask_notebook` + `add_source_file`). 28 MCP tools. Defensive retry on transient parser fails. See [Known issues](#known-issues).

## Features

28 MCP tools covering the full NotebookLM API surface:

| Category | Tools |
|---|---|
| **Notebook management** | `list_notebooks`, `create_notebook`, `rename_notebook`, `delete_notebook`, `get_notebook_summary` |
| **Sources** | `list_sources`, `add_source_url`, `add_source_text`, `add_source_file`, `add_and_verify`, `wait_for_source_ready`, `delete_source`, `verify_source_ingestion`, `verify_all_sources`, `get_source_fulltext` |
| **Chat** | `ask_notebook` (auto-retry + citations), `get_conversation_history` |
| **Research** | `web_research` |
| **AI artifacts** | `generate_audio_overview`, `generate_video_overview`, `generate_slide_deck`, `generate_mind_map`, `generate_infographic`, `generate_quiz`, `generate_flashcards`, `generate_report`, `generate_data_table` |
| **Sharing** | `share_notebook` |

## Quick start

### Prerequisites

- Docker + Docker Compose
- A Google account with NotebookLM access
- [`notebooklm-py`](https://github.com/teng-lin/notebooklm-py) CLI installed locally for one-time auth (or browser cookie import)

### 1. Authenticate

```bash
pip install "notebooklm-py[browser]"
notebooklm login
```

This opens a browser to log in to Google → stores session at `~/.notebooklm/storage_state.json`.

### 2. Run the server

```bash
git clone https://github.com/cezial/notebooklm-mcp-server.git
cd notebooklm-mcp-server
docker compose up -d --build
```

Health check:

```bash
curl http://localhost:10007/health
# {"status":"ok","service":"notebooklm-mcp"}
```

### 3. Register with your MCP client

**Claude Code (`~/.claude.json`):**

```json
{
  "mcpServers": {
    "notebooklm-mcp": {
      "type": "http",
      "url": "http://localhost:10007/mcp"
    }
  }
}
```

**Claude Desktop / Cursor**: see their MCP server registration docs — endpoint is `http://localhost:10007/mcp` with `streamable-http` transport.

### 4. Use it

```
> List my NotebookLM notebooks.
> Upload these 5 PDFs to notebook X and wait for them to be ready.
> Ask notebook X: "What are the 3 main themes across these sources?"
> Generate an audio overview for notebook X.
```

## Configuration

Environment variables (set in `docker-compose.yml` or `.env`):

| Var | Default | Purpose |
|---|---|---|
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `10007` | HTTP port |
| `LOG_LEVEL` | `INFO` | Python logging level |
| `AUTH_STORAGE_PATH` | `/auth/storage_state.json` | Path to NotebookLM Playwright storage state |
| `CAPTURE_DUMPS` | `1` | Set to `0` to disable debug response dumping |
| `CAPTURE_DUMP_DIR` | `/app/dumps` | Where to write captured response samples |

## Architecture

```
┌──────────────────────────────┐
│ MCP client (Claude Code, ...) │
└──────────────┬───────────────┘
               │ streamable-http
               ▼
┌──────────────────────────────┐
│ notebooklm-mcp-server         │
│ ┌──────────────────────────┐ │
│ │ FastMCP (28 @mcp.tool)   │ │
│ └─────────┬────────────────┘ │
│           ▼                   │
│ ┌──────────────────────────┐ │
│ │ notebooklm-py v0.7.2+    │ │
│ │ (reverse-engineered RPC) │ │
│ └─────────┬────────────────┘ │
└───────────┼─────────────────┘
            │ HTTPS + cookies
            ▼
    notebooklm.google.com
```

- **FastMCP** handles MCP protocol (streamable-http transport)
- **`notebooklm-py`** is the underlying client library (we ship pinned version, contribute fixes upstream)
- **Auth** via Playwright-extracted Google session cookies, mounted read-write so the library can persist refreshed session tokens back to `storage_state.json`

## Uploading local files

**Prefer `add_source_file` over `add_source_text` for documents.** `add_source_text`
requires the full document text to pass through the calling agent's context first,
which costs tokens and risks the agent silently truncating or summarizing large
files instead of sending them verbatim. `add_source_file` streams the file straight
from host → container → NotebookLM without going through the agent, so the content
arrives intact. Reserve `add_source_text` for short snippets you type inline.

`add_source_file` reads paths **inside the container**. The compose file mounts the
host directory `~/notebooklm-uploads` at `/uploads` (read-only), so:

1. Put your file on the host: `cp 01-TRS.md ~/notebooklm-uploads/`
2. Add it as a source with the container path: `add_source_file(notebook_id, "/uploads/01-TRS.md")`
3. Optionally confirm extraction with `verify_source_ingestion(notebook_id, source_id)` — it reports the indexed `char_count`, whether an AI Source Guide was generated, and a `verdict` (`ok` / `truncated` / `empty` / `empty_guide`). Useful to catch multi-column PDFs where a column was dropped during extraction.

To use a different host directory, edit the `/uploads` volume in `docker-compose.yml`.

## Known issues

### Empty answer on `ask_notebook` (~rare)

The upstream `notebooklm-py` parser can fail to extract an answer when Google's response stream lacks the expected text chunks. On the transient path it returns an empty answer; on a fully unparseable response (`v0.7.x`) it raises `ChatResponseParseError` (e.g. a prompt that exceeds Google's input size limit).

**Mitigation in this server:** `ask_notebook` auto-retries up to 3 times with exponential backoff (2s → 5s → 10s) on transient empty answers, and catches `ChatResponseParseError` to return a structured `error` + `hint` (shorten/split the prompt) instead of a raw tool error. Each retry reuses the same conversation_id so context is preserved.

**Upstream tracking:** raw response captures are written to `dumps/` (disable via `CAPTURE_DUMPS=0`).

### Single-account only

Current version uses a single `storage_state.json`. `notebooklm-py` v0.4.0+ supports multi-account profiles — multi-account exposure in this MCP server is on the roadmap.

## Development

Run locally without Docker:

```bash
uv sync
uv run python server.py
```

Run tests (TODO — test suite incoming):

```bash
uv run pytest
```

## Contributing

Issues + PRs welcome. See [`CONTRIBUTING.md`](CONTRIBUTING.md).

If you find a parser bug, please attach a `dumps/fail_*.txt` sample (or describe the question that triggered it) — we forward upstream.

## Safety notes

- Auth cookies are mounted **read-only** into the container
- Server binds to `127.0.0.1` by default (not exposed to network)
- `dumps/` may contain real Q&A content — gitignored by default; never commit

## Contact

Questions, bugs, partnerships → `contact@cezial.ai` or open a GitHub issue.

## License

[MIT](LICENSE) © 2026 cezial

## Acknowledgments

- [teng-lin/notebooklm-py](https://github.com/teng-lin/notebooklm-py) — the underlying client library
- [FastMCP](https://github.com/jlowin/fastmcp) — MCP server framework
- [Anthropic MCP](https://modelcontextprotocol.io/) — the protocol
- Google NotebookLM — the product we wrap (unofficial, no affiliation)
