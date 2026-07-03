import asyncio
import os
import re
import time
import uuid
import logging
from contextvars import ContextVar
from pathlib import Path
from fastmcp import FastMCP
from notebooklm import NotebookLMClient
from notebooklm.exceptions import ChatResponseParseError
import notebooklm._chat as _chat_module

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("notebooklm-mcp")

AUTH_PATH = os.getenv("AUTH_STORAGE_PATH", os.path.expanduser("~/.notebooklm/storage_state.json"))

# Per-coroutine state: status code from last failed chat parse (None if success
# or no recognized error pattern). Set by _patched_parse, read by ask_notebook.
_last_parse_status: ContextVar[int | None] = ContextVar("_last_parse_status", default=None)

# Pattern from server-rejected response: [["wrb.fr",null,null,null,null,[N]]]
# where N is a bare RPC status code (e.g. 3 = INVALID_ARGUMENT, observed when
# prompt exceeds Google's input size limit). Lib _raise_if_rate_limited expects
# longer payload shape [N, None, [[UserDisplayableError, ...]]] and silently
# falls through on bare codes, causing empty-answer with no diagnostic.
_BARE_STATUS_PATTERN = re.compile(r'\["wrb\.fr",null,null,null,null,\[(\d+)\]\]')


def _extract_bare_status(response_text: str) -> int | None:
    m = _BARE_STATUS_PATTERN.search(response_text)
    return int(m.group(1)) if m else None


def _serialize_references(references) -> list[dict]:
    """Flatten a chat AskResult's references into JSON-friendly citation dicts.

    Each grounded answer carries the source passages it was built from; exposing
    them lets callers trace every [n] marker back to a source_id and the exact
    cited text, which is essential when reviewing documents for grounding.
    """
    out = []
    for r in references or []:
        out.append({
            "citation_number": getattr(r, "citation_number", None),
            "source_id": getattr(r, "source_id", None),
            "cited_text": getattr(r, "cited_text", None),
            "score": getattr(r, "score", None),
        })
    return out


# ==================== Capture patch (upstream bug investigation) ====================
# Monkey-patch _parse_ask_response_with_references to (1) dump raw response_text
# when parser fails (empty answer) for failing-sample collection, and (2) extract
# bare RPC status code into a ContextVar so ask_notebook can short-circuit retry
# on deterministic server-rejected requests (e.g. prompt too long → status 3).
if os.getenv("CAPTURE_DUMPS", "1") == "1":
    _DUMP_DIR = Path(os.getenv("CAPTURE_DUMP_DIR", "/app/dumps"))
    _DUMP_DIR.mkdir(parents=True, exist_ok=True)
    _original_parse = _chat_module.ChatAPI._parse_ask_response_with_references

    def _patched_parse(self, response_text):
        answer, refs, conv_id = _original_parse(self, response_text)
        success = bool(answer and answer.strip())
        prefix = "ok" if success else "fail"
        fname = _DUMP_DIR / f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}.txt"
        try:
            fname.write_text(response_text)
            logger.warning(
                "[CAPTURE] dumped %s len=%d answer_len=%d -> %s",
                prefix, len(response_text), len(answer or ""), fname.name,
            )
        except Exception as e:
            logger.error("[CAPTURE] dump failed: %s", e)
        # Surface bare status code for ask_notebook short-circuit logic.
        if success:
            _last_parse_status.set(None)
        else:
            status = _extract_bare_status(response_text)
            _last_parse_status.set(status)
            if status is not None:
                logger.warning(
                    "[CAPTURE] server-rejected response, bare status_code=%d "
                    "(deterministic — skipping retry)", status,
                )
        return answer, refs, conv_id

    _chat_module.ChatAPI._parse_ask_response_with_references = _patched_parse
    logger.warning("[CAPTURE] monkey-patch active; dumps -> %s", _DUMP_DIR)

mcp = FastMCP("NotebookLM")


# Process-wide shared client. Creating a client costs ~500ms (reads storage,
# sets up the HTTP kernel), so every tool call reusing one fresh client per
# request wasted that setup and prevented the library's per-client concurrency
# control (max_concurrent_rpcs semaphore) from applying across calls. We create
# and enter the client once, then hand the same instance to every tool.
_shared_ctx = None          # the _FromStorageContext (kept open for process life)
_shared_client = None       # the entered NotebookLMClient
_client_lock = asyncio.Lock()


class _SharedClientHandle:
    """Async-context wrapper so tools keep using `async with await get_client()`
    unchanged, while __aexit__ is a no-op — the shared client is NOT closed
    when a tool's `async with` block ends; it lives for the server's lifetime.
    """

    def __init__(self, client: NotebookLMClient):
        self._client = client

    async def __aenter__(self) -> NotebookLMClient:
        return self._client

    async def __aexit__(self, *exc) -> bool:
        return False


async def get_client() -> _SharedClientHandle:
    """Return a handle to the process-wide shared NotebookLMClient.

    The client is created and entered lazily on first use (guarded by a lock so
    concurrent first calls don't race), then reused. If the client ever dies,
    the container healthcheck + `restart: unless-stopped` recreates the process.
    """
    global _shared_ctx, _shared_client
    if _shared_client is None:
        async with _client_lock:
            if _shared_client is None:
                ctx = NotebookLMClient.from_storage(path=AUTH_PATH)
                client = await ctx.__aenter__()
                _shared_ctx, _shared_client = ctx, client
                logger.info("[CLIENT] shared NotebookLMClient initialized")
    return _SharedClientHandle(_shared_client)


# ==================== Notebook Management ====================

@mcp.tool
async def list_notebooks() -> list[dict]:
    """List all NotebookLM notebooks with their IDs and titles."""
    async with await get_client() as client:
        notebooks = await client.notebooks.list()
        return [{"id": nb.id, "title": nb.title} for nb in notebooks]


@mcp.tool
async def create_notebook(title: str) -> dict:
    """Create a new NotebookLM notebook.

    Args:
        title: Title for the new notebook
    """
    async with await get_client() as client:
        nb = await client.notebooks.create(title)
        return {"id": nb.id, "title": nb.title}


@mcp.tool
async def rename_notebook(notebook_id: str, new_title: str) -> dict:
    """Rename an existing notebook.

    Args:
        notebook_id: ID of the notebook to rename
        new_title: New title for the notebook
    """
    async with await get_client() as client:
        nb = await client.notebooks.rename(notebook_id, new_title)
        return {"id": nb.id, "title": nb.title}


@mcp.tool
async def delete_notebook(notebook_id: str) -> dict:
    """Delete a notebook permanently.

    Args:
        notebook_id: ID of the notebook to delete
    """
    async with await get_client() as client:
        # notebooklm-py >=0.7.0: delete() is idempotent and returns None.
        await client.notebooks.delete(notebook_id)
        return {"success": True, "notebook_id": notebook_id}


@mcp.tool
async def get_notebook_summary(notebook_id: str) -> str:
    """Get an AI-generated summary of a notebook's contents.

    Args:
        notebook_id: ID of the notebook
    """
    async with await get_client() as client:
        return await client.notebooks.get_summary(notebook_id)


# ==================== Source Management ====================

@mcp.tool
async def list_sources(notebook_id: str) -> list[dict]:
    """List all sources in a notebook with their type and processing status.

    Args:
        notebook_id: ID of the notebook

    Returns:
        List of {id, title, kind, status, is_ready}. `kind` is the source type
        (pdf, markdown, web_page, ...); `status` is READY/PROCESSING/ERROR/...;
        `is_ready` is True once NotebookLM has finished indexing the source.
    """
    async with await get_client() as client:
        sources = await client.sources.list(notebook_id)
        return [
            {
                "id": s.id,
                "title": s.title,
                "kind": getattr(getattr(s, "kind", None), "value", None) or str(getattr(s, "kind", "")),
                "status": getattr(getattr(s, "status", None), "name", None) or str(getattr(s, "status", "")),
                "is_ready": getattr(s, "is_ready", None),
            }
            for s in sources
        ]


@mcp.tool
async def add_source_url(notebook_id: str, url: str) -> dict:
    """Add a web URL or YouTube link as a source to a notebook.

    Args:
        notebook_id: ID of the notebook
        url: Web URL or YouTube URL to add
    """
    async with await get_client() as client:
        source = await client.sources.add_url(notebook_id, url)
        return {"id": source.id, "title": source.title}


@mcp.tool
async def add_source_text(notebook_id: str, title: str, content: str) -> dict:
    """Add text/markdown content as a source to a notebook.

    Args:
        notebook_id: ID of the notebook
        title: Title for the source
        content: Text or markdown content
    """
    async with await get_client() as client:
        source = await client.sources.add_text(notebook_id, title, content)
        return {"id": source.id, "title": source.title}


@mcp.tool
async def add_source_file(
    notebook_id: str,
    file_path: str,
    wait: bool = True,
    wait_timeout: float = 120.0,
) -> dict:
    """Add a local file as a source to a notebook (PDF, TXT, MD, DOCX, EPUB).

    Args:
        notebook_id: ID of the notebook
        file_path: Absolute path to the file INSIDE the container. The compose
            file mounts the host directory ~/notebooklm-uploads at /uploads —
            put your file there and pass a path like /uploads/foo.pdf. To use a
            different host directory, add another volume in docker-compose.yml.
        wait: If True, wait for the source to finish processing before returning.
        wait_timeout: Maximum seconds to wait when wait=True (default 120).
    """
    async with await get_client() as client:
        source = await client.sources.add_file(
            notebook_id, file_path, wait=wait, wait_timeout=wait_timeout
        )
        return {"id": source.id, "title": source.title}


@mcp.tool
async def wait_for_source_ready(
    notebook_id: str,
    source_id: str,
    timeout: float = 120.0,
) -> dict:
    """Wait until a source has finished processing in NotebookLM.

    Args:
        notebook_id: ID of the notebook
        source_id: ID of the source returned by add_source_*
        timeout: Maximum seconds to wait (default 120)
    """
    async with await get_client() as client:
        source = await client.sources.wait_until_ready(
            notebook_id, source_id, timeout=timeout
        )
        return {"id": source.id, "title": source.title}


@mcp.tool
async def delete_source(notebook_id: str, source_id: str) -> dict:
    """Delete a source from a notebook.

    Args:
        notebook_id: ID of the notebook
        source_id: ID of the source to delete
    """
    async with await get_client() as client:
        # notebooklm-py >=0.7.0: delete() is idempotent and returns None.
        await client.sources.delete(notebook_id, source_id)
        return {"success": True, "source_id": source_id}


# Minimum indexed char_count (per SourceType) to consider a source fully
# ingested. Rich documents should extract substantial text; short-form or
# media sources get lower/zero thresholds. Keys are SourceType string values
# (notebooklm._types.sources.SourceType). Unknown kinds fall back to 100.
_MIN_CHARS_BY_KIND = {
    "pdf": 500,
    "docx": 500,
    "epub": 500,
    "google_docs": 200,
    "google_slides": 200,
    "google_spreadsheet": 200,
    "web_page": 200,
    "youtube": 100,
    "csv": 50,
    "pasted_text": 50,
    "markdown": 50,
    "image": 0,
    "media": 0,
    "google_drive_audio": 0,
    "google_drive_video": 0,
}
_DEFAULT_MIN_CHARS = 100


async def _verify_source(
    client, notebook_id: str, source_id: str, expected_min_chars: int | None
) -> dict:
    """Core ingestion check for one source, using an already-open client.

    Shared by verify_source_ingestion (single) and verify_all_sources (batch)
    so both apply identical thresholds and verdict logic.
    """
    try:
        ft = await client.sources.get_fulltext(notebook_id, source_id)
    except Exception as e:
        logger.warning("[VERIFY] get_fulltext failed for %s: %s", source_id, e)
        return {
            "source_id": source_id,
            "title": None,
            "kind": None,
            "char_count": 0,
            "threshold": expected_min_chars,
            "has_guide": False,
            "summary_preview": "",
            "keywords": [],
            "verdict": "unknown",
            "error": str(e),
        }

    kind = getattr(ft.kind, "value", None) or str(ft.kind)
    threshold = (
        expected_min_chars
        if expected_min_chars is not None
        else _MIN_CHARS_BY_KIND.get(kind, _DEFAULT_MIN_CHARS)
    )
    char_count = ft.char_count or len(ft.content or "")

    # AI Source Guide is generated asynchronously and may not exist yet.
    summary = ""
    keywords: list[str] = []
    has_guide = False
    try:
        guide = await client.sources.get_guide(notebook_id, source_id)
        summary = (guide.summary or "").strip()
        keywords = list(guide.keywords or ())
        has_guide = bool(summary)
    except Exception as e:
        logger.info("[VERIFY] get_guide unavailable for %s: %s", source_id, e)

    if char_count == 0:
        verdict = "empty"
    elif char_count < threshold:
        verdict = "truncated"
    elif not has_guide:
        verdict = "empty_guide"
    else:
        verdict = "ok"

    return {
        "source_id": source_id,
        "title": ft.title,
        "kind": kind,
        "char_count": char_count,
        "threshold": threshold,
        "has_guide": has_guide,
        "summary_preview": summary[:200],
        "keywords": keywords,
        "verdict": verdict,
    }


@mcp.tool
async def verify_source_ingestion(
    notebook_id: str,
    source_id: str,
    expected_min_chars: int | None = None,
) -> dict:
    """Verify a source was fully ingested by NotebookLM.

    Checks the indexed full-text length and whether an AI Source Guide
    (summary + keywords) was generated. Use this to catch sources that were
    added but only partially extracted — e.g. multi-column PDFs where columns
    are dropped — before relying on them in ask_notebook.

    Args:
        notebook_id: ID of the notebook
        source_id: ID of the source (from add_source_* / list_sources)
        expected_min_chars: Minimum indexed char_count to consider the source
            fully ingested. If omitted, a per-file-type default is used
            (PDF/DOCX/EPUB=500; docs/slides/web=200; csv/text/markdown=50).

    Returns:
        dict with source_id, title, kind, char_count, threshold, has_guide,
        summary_preview, keywords, and verdict ("ok" | "truncated" | "empty" |
        "empty_guide" | "unknown").
    """
    async with await get_client() as client:
        return await _verify_source(client, notebook_id, source_id, expected_min_chars)


@mcp.tool
async def verify_all_sources(
    notebook_id: str,
    expected_min_chars: int | None = None,
) -> dict:
    """Verify ingestion of EVERY source in a notebook in one call.

    Runs the same check as verify_source_ingestion across all sources and
    returns a per-source result plus a summary count by verdict. Use after
    adding a batch of documents to a phase-review notebook to confirm nothing
    was truncated or dropped before asking questions.

    Args:
        notebook_id: ID of the notebook
        expected_min_chars: Optional override applied to every source. If
            omitted, per-file-type defaults are used (see verify_source_ingestion).

    Returns:
        dict with total, summary (count per verdict), and results (list of
        per-source dicts as returned by verify_source_ingestion).
    """
    async with await get_client() as client:
        sources = await client.sources.list(notebook_id)
        results = []
        for s in sources:
            r = await _verify_source(client, notebook_id, s.id, expected_min_chars)
            r["title"] = r.get("title") or s.title
            results.append(r)
        summary: dict[str, int] = {}
        for r in results:
            summary[r["verdict"]] = summary.get(r["verdict"], 0) + 1
        return {"total": len(results), "summary": summary, "results": results}


@mcp.tool
async def add_and_verify(
    notebook_id: str,
    file_path: str,
    expected_min_chars: int | None = None,
    wait_timeout: float = 120.0,
) -> dict:
    """Add a local file as a source, wait for processing, then verify ingestion.

    Combines add_source_file (wait=True) + verify_source_ingestion into one
    call so you can confirm a document landed fully in a single step. See
    add_source_file for how to make host files visible at /uploads.

    Args:
        notebook_id: ID of the notebook
        file_path: Absolute path INSIDE the container (e.g. /uploads/01-TRS.md)
        expected_min_chars: Optional min char_count override (see
            verify_source_ingestion for per-file-type defaults)
        wait_timeout: Maximum seconds to wait for processing (default 120)

    Returns:
        The verify_source_ingestion result dict for the newly added source.
    """
    async with await get_client() as client:
        source = await client.sources.add_file(
            notebook_id, file_path, wait=True, wait_timeout=wait_timeout
        )
        result = await _verify_source(client, notebook_id, source.id, expected_min_chars)
        result["title"] = result.get("title") or source.title
        return result


@mcp.tool
async def get_source_fulltext(
    notebook_id: str,
    source_id: str,
    max_chars: int = 5000,
    output_format: str = "text",
) -> dict:
    """Read the full text NotebookLM indexed for a source.

    Returns the actual indexed content so you can compare it against the
    original document and confirm nothing was lost during extraction. The
    content is truncated to max_chars to avoid flooding the caller's context;
    char_count reports the true total length.

    Args:
        notebook_id: ID of the notebook
        source_id: ID of the source
        max_chars: Maximum characters of content to return (default 5000).
            Pass 0 for no truncation (use with care — sources can be large).
        output_format: "text" (flattened plaintext) or "markdown" (preserves
            headings/tables/links; requires the notebooklm-py[markdown] extra).

    Returns:
        dict with source_id, title, kind, char_count, truncated (bool), and
        content (possibly truncated to max_chars).
    """
    async with await get_client() as client:
        ft = await client.sources.get_fulltext(
            notebook_id, source_id, output_format=output_format
        )
        content = ft.content or ""
        char_count = ft.char_count or len(content)
        truncated = bool(max_chars and len(content) > max_chars)
        if truncated:
            content = content[:max_chars]
        return {
            "source_id": source_id,
            "title": ft.title,
            "kind": getattr(ft.kind, "value", None) or str(ft.kind),
            "char_count": char_count,
            "truncated": truncated,
            "content": content,
        }


# ==================== Chat & Research ====================

@mcp.tool
async def ask_notebook(
    notebook_id: str,
    question: str,
    source_ids: list[str] | None = None,
    conversation_id: str | None = None,
    max_retries: int = 3,
) -> dict:
    """Ask a question grounded in the notebook's sources. Returns answer with citations.

    Persists the Q&A turn into the notebook's server-side conversation so it
    is later retrievable via get_conversation_history. If conversation_id is
    not given, the notebook's current server-managed conversation_id is
    fetched and used (required for persistence — passing None makes the lib
    generate a client UUID that the server discards).

    Empty-answer handling distinguishes two failure modes:

    1. **Deterministic server rejection** — Google returns a bare RPC status
       code (e.g. `[3]` INVALID_ARGUMENT, observed when prompt exceeds Google's
       input size limit). Returns immediately with `status_code` + `hint`; does
       NOT retry because retry won't change the outcome.

    2. **Transient parser miss** — empty answer with no recognizable status
       code (Google response stream lacked expected text chunks). Auto-retries
       up to `max_retries` with exponential backoff 2s → 5s → 10s, reusing the
       same conversation_id to preserve server-side context.

    Response always includes `attempts` for transparency. On terminal failure,
    `error` + `hint` fields guide callers (shorten prompt, wait & retry, or
    fall back to NotebookLM web UI).

    Args:
        notebook_id: ID of the notebook
        question: Question to ask
        source_ids: Optional list of specific source IDs to query against
        conversation_id: Optional. If None, uses the notebook's most recent
            server-managed conversation_id so the turn persists into history.
        max_retries: Maximum attempts on transient empty answer (default 3).
    """
    backoff = [2, 5, 10]
    async with await get_client() as client:
        conv_id = conversation_id or await client.chat.get_conversation_id(notebook_id)
        last_result = None
        for attempt in range(max_retries):
            try:
                last_result = await client.chat.ask(
                    notebook_id, question, source_ids=source_ids, conversation_id=conv_id
                )
            except ChatResponseParseError as e:
                # notebooklm-py >=0.7.0 raises here (instead of returning an empty
                # answer as <=0.4.0 did) when the response has no parseable chunks
                # — e.g. the prompt exceeded Google's input size limit, or the
                # server returned an empty body. Retrying the same request won't
                # help, so surface a graceful, actionable result instead of
                # letting the raw parser error bubble up as a tool error.
                logger.warning(
                    "ask_notebook parse error (attempt %d) for notebook %s: %s",
                    attempt + 1, notebook_id, e,
                )
                return {
                    "answer": "",
                    "conversation_id": conv_id,
                    "turn_number": 0,
                    "attempts": attempt + 1,
                    "error": "chat_response_parse_error",
                    "hint": (
                        "NotebookLM returned no parseable answer. This usually means "
                        "the prompt exceeded Google's input size limit or the server "
                        "returned an empty response. Shorten the prompt, split it into "
                        "smaller asks, or paste into the NotebookLM web UI for very "
                        "large queries."
                    ),
                }
            if last_result.answer and last_result.answer.strip():
                return {
                    "answer": last_result.answer,
                    "conversation_id": last_result.conversation_id,
                    "turn_number": last_result.turn_number,
                    "attempts": attempt + 1,
                    "citations": _serialize_references(getattr(last_result, "references", None)),
                }
            # Empty answer — distinguish deterministic server rejection vs transient parser miss.
            status = _last_parse_status.get()
            if status is not None:
                logger.warning(
                    "ask_notebook deterministic fail (status=%d) for notebook %s — skipping retry",
                    status, notebook_id,
                )
                return {
                    "answer": "",
                    "conversation_id": last_result.conversation_id,
                    "turn_number": 0,
                    "attempts": attempt + 1,
                    "error": f"server_rejected_status_{status}",
                    "status_code": status,
                    "hint": (
                        f"Server rejected the request with bare RPC status code {status} "
                        "(likely INVALID_ARGUMENT — prompt exceeded Google's input size limit, "
                        "or contained content that triggered a server-side filter). Retry "
                        "won't help. Shorten the prompt, split into multiple smaller asks, "
                        "or paste into NotebookLM web UI for very large queries."
                    ),
                }
            logger.warning(
                "ask_notebook transient empty answer attempt %d/%d for notebook %s",
                attempt + 1, max_retries, notebook_id,
            )
            if attempt < max_retries - 1:
                await asyncio.sleep(backoff[min(attempt, len(backoff) - 1)])
        return {
            "answer": "",
            "conversation_id": last_result.conversation_id if last_result else None,
            "turn_number": 0,
            "attempts": max_retries,
            "error": "empty_answer_after_retries",
            "hint": (
                "Lib parser failed to extract answer from Google response stream after "
                f"{max_retries} attempts (transient — no server status code surfaced). "
                "Wait ~30s and retry, or paste prompt into NotebookLM web UI as fallback."
            ),
        }


@mcp.tool
async def get_conversation_history(
    notebook_id: str,
    conversation_id: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Get Q&A history for a notebook conversation, oldest-first.

    NotebookLM stores ONE active conversation per notebook server-side; new
    asks append turns to that conversation rather than creating new ones.
    Default returns the most recent conversation. Pass conversation_id to
    read a specific past conversation if you saved its ID earlier.

    Args:
        notebook_id: ID of the notebook
        conversation_id: Optional. If None, uses the most recent conversation.
        limit: Maximum number of Q&A turns to retrieve (default 100)

    Returns:
        List of {"question", "answer"} pairs, oldest-first. Empty list if no
        conversations exist.
    """
    async with await get_client() as client:
        history = await client.chat.get_history(
            notebook_id, limit=limit, conversation_id=conversation_id
        )
        return [{"question": q, "answer": a} for q, a in history]


@mcp.tool
async def web_research(notebook_id: str, query: str, mode: str = "fast") -> dict:
    """Use NotebookLM's web research agent to search and synthesize information.

    Args:
        notebook_id: ID of the notebook to add research results to
        query: Research query
        mode: Research mode - "fast" for quick results, "deep" for thorough research
    """
    async with await get_client() as client:
        result = await client.research.start(notebook_id, query, source="web", mode=mode)
        return result


# ==================== Content Generation ====================

@mcp.tool
async def generate_audio_overview(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate an audio podcast overview of the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for the audio (e.g. "make it fun", "focus on chapter 3")
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_audio(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_video_overview(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate a video overview of the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for the video
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_video(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_slide_deck(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate a slide deck from the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for the slides
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_slide_deck(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_mind_map(
    notebook_id: str,
    instructions: str | None = None,
) -> dict:
    """Generate a mind map from the notebook's content. Returns structured JSON.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for the mind map
    """
    async with await get_client() as client:
        return await client.artifacts.generate_mind_map(
            notebook_id, instructions=instructions
        )


@mcp.tool
async def generate_infographic(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate an infographic from the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for the infographic
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_infographic(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_quiz(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate a quiz from the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions (e.g. "focus on chapter 2", "make it hard")
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_quiz(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_flashcards(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate flashcards from the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for the flashcards
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_flashcards(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_report(
    notebook_id: str,
    title: str | None = None,
    description: str | None = None,
    language: str = "en",
) -> dict:
    """Generate a report (briefing doc, study guide, or blog post) from the notebook.

    Args:
        notebook_id: ID of the notebook
        title: Optional title for the report
        description: Optional description/instructions for the report
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_report(
            notebook_id, title=title, description=description, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


@mcp.tool
async def generate_data_table(
    notebook_id: str,
    instructions: str | None = None,
    language: str = "en",
) -> dict:
    """Generate a structured data table from the notebook's content.

    Args:
        notebook_id: ID of the notebook
        instructions: Optional instructions for what data to extract
        language: Language code (default: "en")
    """
    async with await get_client() as client:
        status = await client.artifacts.generate_data_table(
            notebook_id, instructions=instructions, language=language
        )
        await client.artifacts.wait_for_completion(notebook_id, status.task_id)
        return {"status": "completed", "task_id": status.task_id}


# ==================== Sharing ====================

@mcp.tool
async def share_notebook(notebook_id: str, public: bool = True) -> dict:
    """Share a notebook by creating a public or private link.

    Args:
        notebook_id: ID of the notebook
        public: If True, create a public link. If False, make private.
    """
    async with await get_client() as client:
        status = await client.sharing.set_public(notebook_id, public)
        return {"public": public, "status": str(status)}


# ==================== Health Check ====================

@mcp.custom_route("/health", methods=["GET"])
async def health_check(request):
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok", "service": "notebooklm-mcp"})


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "10007"))
    mcp.run(transport="streamable-http", host=host, port=port)
