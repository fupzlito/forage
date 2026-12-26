"""MCP (Model Context Protocol) & OpenAI API Tools Handler for Forage.

Implements:
1. MCP Protocol over HTTP POST (/mcp) and SSE (/mcp/sse, /mcp/messages).
2. OpenAI-compatible tools endpoints (/v1/tools, /v1/tools/call).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import __version__
from .auth import key_is_valid, load_api_keys
from .browser import BrowserPool
from .config import ForageConfig
from .extract import DEFAULT_LINKS, MAX_LINKS, clamp_output, extract_url
from .searxng import search_searxng
from .youtube import search_youtube

logger = logging.getLogger("forage.mcp")

mcp_router = APIRouter()
_bearer_scheme = HTTPBearer(auto_error=False)


async def _extract_one(
    config: ForageConfig,
    browser_pool: BrowserPool,
    url: str,
    *,
    position: int = 1,
    force_render: bool = False,
    wait_for: Optional[str] = None,
    output_format: str = "markdown",
    only_main_content: bool = True,
    timeout: Optional[int] = None,
    engine: Optional[str] = None,
    max_chars: Optional[int] = None,
    max_links: int = DEFAULT_LINKS,
) -> Dict[str, Any]:
    """Fetch + clamp a single URL's extraction result in one place.

    Shared by every extract call site (tool call, streaming tool events, OpenAI
    chat stream) so the gather -> clamp -> error-handling pipeline cannot drift.
    Error classification is left to the caller, since each front-end wraps the
    result differently (plain dict vs. SSE chunk vs. error_type tagging)."""
    if type(max_links) is not int or not 0 <= max_links <= MAX_LINKS:
        raise ValueError(f"max_links must be an integer between 0 and {MAX_LINKS}")
    result = await extract_url(
        config,
        browser_pool,
        url,
        position=position,
        force_render=force_render,
        wait_for=wait_for,
        output_format=output_format,
        only_main_content=only_main_content,
        timeout=timeout,
        engine=engine,
    )
    # clamp_output is pure (no mutation), so cached dicts stay untouched.
    return clamp_output(result, max_chars, max_links)

def _parse_urls(raw: Any) -> List[str]:
    """Normalize a urls/url argument into a list of stripped URL strings.

    A comma-separated string is split into individual URLs; a list is
    element-wise stripped. Empty entries are dropped.
    """
    if isinstance(raw, str):
        return [u.strip() for u in raw.split(",") if u.strip()]
    if isinstance(raw, list):
        return [str(u).strip() for u in raw if str(u).strip()]
    return []


# Streamable HTTP is stateless. Only legacy SSE clients own a response queue.
_MCP_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
_sse_sessions: Dict[str, asyncio.Queue] = {}


def _check_mcp_headers(request: Request) -> None:
    # Server-to-server clients normally omit Origin. Browser origins must be
    # explicitly trusted, independently of the client-supplied Host header.
    origins = request.headers.getlist("origin")
    allowed = {v.strip() for v in os.getenv("FORAGE_MCP_ALLOWED_ORIGINS", "").split(",") if v.strip()}
    if origins and (len(origins) != 1 or origins[0] == "null" or origins[0] not in allowed):
        raise HTTPException(403, "Untrusted MCP origin")
    versions = request.headers.getlist("mcp-protocol-version")
    if versions and (len(versions) != 1 or versions[0] not in _MCP_VERSIONS):
        raise HTTPException(400, "Unsupported MCP protocol version")


def _get_config_and_pool(request: Request):
    """Retrieve config and browser_pool from app.state or fallback to main module globals."""
    cfg = getattr(request.app.state, "config", None)
    pool = getattr(request.app.state, "browser_pool", None)
    if cfg is None or pool is None:
        from .main import browser_pool as main_pool, config as main_config
        cfg = cfg or main_config
        pool = pool or main_pool
    return cfg, pool


def require_mcp_auth(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
) -> None:
    """Validate Bearer / API-key auth on MCP and OpenAI endpoints when auth.enabled is true."""
    cfg, _ = _get_config_and_pool(request)
    if not cfg.auth.enabled:
        return
    api_keys = load_api_keys()
    token = credentials.credentials if credentials else None
    if not token:
        token = request.headers.get("x-api-key") or request.headers.get("api-key")
    if not token:
        token = (
            request.query_params.get("api_key")
            or request.query_params.get("token")
            or request.query_params.get("key")
            or request.query_params.get("auth")
        )
    if not key_is_valid(token, api_keys):
        raise HTTPException(status_code=401, detail="Unauthorized")


def get_tool_definitions(config: ForageConfig) -> List[Dict[str, Any]]:
    """Return JSON schemas for MCP and OpenAI API tools."""
    from datetime import datetime, timezone
    from .prompts import (
        DEFAULT_CITATION_GUIDELINES,
        DEFAULT_EXTRACT_PARAMS,
        DEFAULT_EXTRACT_TOOL_DESCRIPTION,
        DEFAULT_SEARCH_PARAMS,
        DEFAULT_SEARCH_TOOL_DESCRIPTION,
        DEFAULT_YOUTUBE_PARAMS,
        DEFAULT_YOUTUBE_TOOL_DESCRIPTION,
        render_prompt,
    )

    search_name = config.tools.search_name
    extract_name = config.tools.extract_name
    youtube_name = getattr(config.tools, "youtube_name", "youtube_search")
    from .searxng import get_live_available_engines
    live_available = get_live_available_engines(config)
    default_engines_str = ", ".join(config.search.engines)
    available_engines_str = ", ".join(live_available)
    now_dt = datetime.now().astimezone()
    year = str(now_dt.year)

    req_label = "REQUIRED" if getattr(config.extract, "require_max_chars", False) else "Optional"
    context = {
        "year": year,
        "search_name": search_name,
        "extract_name": extract_name,
        "youtube_name": youtube_name,
        "search_tool": search_name,
        "extract_tool": extract_name,
        "youtube_tool": youtube_name,
        "default_engines": default_engines_str,
        "available_engines": available_engines_str,
        "default_limit": config.search.default_limit,
        "max_content_chars": config.extract.max_content_chars,
        "min_chars": 500,
        "max_chars_requirement": req_label,
        "citation_guidelines": config.prompts.citation_guidelines or DEFAULT_CITATION_GUIDELINES,
    }

    # Render reusable citation guidelines with context if template variables are inside it
    citation_template = config.prompts.citation_guidelines if config.prompts.citation_guidelines else DEFAULT_CITATION_GUIDELINES
    rendered_citations = render_prompt(citation_template, context)
    context["citation_guidelines"] = rendered_citations

    search_template = config.prompts.search_tool_description if config.prompts.search_tool_description else DEFAULT_SEARCH_TOOL_DESCRIPTION
    extract_template = config.prompts.extract_tool_description if config.prompts.extract_tool_description else DEFAULT_EXTRACT_TOOL_DESCRIPTION

    search_desc = render_prompt(search_template, context)
    extract_desc = render_prompt(extract_template, context)

    search_params = {**DEFAULT_SEARCH_PARAMS, **(config.prompts.search_params or {})}
    extract_params = {**DEFAULT_EXTRACT_PARAMS, **(config.prompts.extract_params or {})}

    search_schema = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": render_prompt(
                    search_params.get("query", "Search query terms. Keep queries focused on essential keywords."),
                    context,
                ),
            },
            "limit": {
                "type": "integer",
                "description": render_prompt(
                    search_params.get("limit", f"Number of search results to return (1 to 50, default {config.search.default_limit})."),
                    context,
                ),
                "default": config.search.default_limit,
                "minimum": 1,
                "maximum": config.search.max_limit,
            },
            "engines": {
                "type": "array",
                "items": {"type": "string"},
                "description": render_prompt(
                    search_params.get("engines", f"Optional list of specific engines to query. Default engines: [{default_engines_str}]. Available: [{available_engines_str}]."),
                    context,
                ),
            },
            "language": {
                "type": "string",
                "description": render_prompt(
                    search_params.get("language", "Optional language code for search results (e.g. 'en-US', 'pt-BR', 'es', 'de')."),
                    context,
                ),
            },
        },
        "required": ["query"],
    }

    extract_schema = {
        "type": "object",
        "properties": {
            "urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": render_prompt(
                    extract_params.get("urls", "List of HTTP/HTTPS URLs to fetch and extract content from (1 to 20 URLs)."),
                    context,
                ),
            },
            "force_render": {
                "type": "boolean",
                "description": render_prompt(
                    extract_params.get("force_render", "Force full headless browser rendering (Chromium) for JavaScript SPAs or dynamic sites."),
                    context,
                ),
                "default": False,
            },
            "only_main_content": {
                "type": "boolean",
                "description": render_prompt(
                    extract_params.get("only_main_content", "If true (default), strips headers, footers, ads, and navigation for clean article text."),
                    context,
                ),
                "default": True,
            },
            "wait_for": {
                "type": "string",
                "description": render_prompt(
                    extract_params.get("wait_for", "Optional CSS selector or delay in seconds to wait for before extracting page DOM (browser mode only)."),
                    context,
                ),
            },
            "engine": {
                "type": "string",
                "enum": ["trafilatura", "readability"],
                "description": render_prompt(
                    extract_params.get("engine", "Extraction engine: 'trafilatura' (default) or 'readability' (Mozilla Readability.js + markdownify)."),
                    context,
                ),
                "default": "trafilatura",
            },
            "timeout": {
                "type": "integer",
                "description": render_prompt(
                    extract_params.get("timeout", "Maximum extraction timeout per URL in seconds (1 to 120)."),
                    context,
                ),
                "default": 30,
                "minimum": 1,
                "maximum": 120,
            },
            "max_chars": {
                "type": "integer",
                "description": render_prompt(
                    extract_params.get(
                        "max_chars",
                        f"{req_label} maximum characters to return per URL (500 to {config.extract.max_content_chars}). Truncates long pages to save context.",
                    ),
                    context,
                ),
                "minimum": 500,
                "maximum": config.extract.max_content_chars,
            },
            "max_links": {
                "type": "integer",
                "description": render_prompt(extract_params["max_links"], context),
                "minimum": 0,
                "maximum": MAX_LINKS,
                "default": DEFAULT_LINKS,
            },
            "formats": {
                "type": "array",
                "items": {"type": "string"},
                "description": render_prompt(
                    extract_params.get("formats", "Desired output format: ['markdown'] (default) or ['html']."),
                    context,
                ),
            },
        },
        "required": ["urls", "max_chars"] if getattr(config.extract, "require_max_chars", False) else ["urls"],
    }

    tools_list = [
        {
            "name": search_name,
            "description": search_desc,
            "inputSchema": search_schema,
            "parameters": search_schema,  # OpenAI compatibility
        },
        {
            "name": extract_name,
            "description": extract_desc,
            "inputSchema": extract_schema,
            "parameters": extract_schema,  # OpenAI compatibility
        },
    ]

    if config.youtube.enabled:
        youtube_template = config.prompts.youtube_tool_description if config.prompts.youtube_tool_description else DEFAULT_YOUTUBE_TOOL_DESCRIPTION
        youtube_desc = render_prompt(youtube_template, context)
        youtube_params = {**DEFAULT_YOUTUBE_PARAMS, **(config.prompts.youtube_params or {})}

        youtube_schema = {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": render_prompt(
                        youtube_params.get("query", "Search keywords or topic (e.g. 'quantum mechanics', 'blind playthrough'). Optional if channel is specified."),
                        context,
                    ),
                },
                "channel": {
                    "type": "string",
                    "description": render_prompt(
                        youtube_params.get("channel", "YouTube channel handle (e.g. '@aboutoliver'), channel URL, or channel ID ('UCC-0KKfcSG4BGpMeyUXhu0Q')."),
                        context,
                    ),
                },
                "sort_by": {
                    "type": "string",
                    "enum": ["date", "popular", "relevance", "rating"],
                    "description": render_prompt(
                        youtube_params.get("sort_by", "Sort order: 'date' (newest uploads), 'popular' (highest views), 'rating', or 'relevance'."),
                        context,
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": render_prompt(
                        youtube_params.get("limit", f"Number of video results to return (1 to 50, default {config.youtube.default_limit})."),
                        context,
                    ),
                    "default": config.youtube.default_limit,
                    "minimum": 1,
                    "maximum": config.youtube.max_limit,
                },
            },
        }
        tools_list.append({
            "name": youtube_name,
            "description": youtube_desc,
            "inputSchema": youtube_schema,
            "parameters": youtube_schema,
        })

    return tools_list


async def execute_tool_call(
    name: str,
    arguments: Dict[str, Any],
    config: ForageConfig,
    browser_pool: BrowserPool,
) -> Dict[str, Any]:
    """Execute a tool call by name and return a structured response dictionary."""
    search_name = config.tools.search_name
    extract_name = config.tools.extract_name
    youtube_name = getattr(config.tools, "youtube_name", "youtube_search")

    if name == search_name or name == "web_search":
        query = (arguments.get("query") or "").strip()
        if not query:
            return {"error": "Missing required parameter 'query'"}
        raw_limit = arguments.get("limit")
        default_lim = config.search.default_limit
        max_lim = config.search.max_limit
        if raw_limit is not None:
            try:
                limit = max(1, min(int(raw_limit), max_lim))
            except (ValueError, TypeError):
                limit = default_lim
        else:
            limit = default_lim
        language = arguments.get("language")
        engines = arguments.get("engines")
        if isinstance(engines, str):
            engines = [e.strip() for e in engines.split(",") if e.strip()]

        res = await asyncio.to_thread(search_searxng, config, query=query, limit=limit, language=language, engines=engines)
        if not res.get("success"):
            return {"error": res.get("error", "Search failed")}

        results = res.get("results", [])
        warning = res.get("warning")
        engines_ok = res.get("returned_engines") or res.get("successful_engines")

        header_parts = [f'SEARCH RESULTS for "{query}" | {res.get("searched_at", res.get("timestamp", ""))}']
        if engines_ok:
            if isinstance(engines_ok, list):
                header_parts.append(f"Engines: {', '.join(engines_ok)}")
            else:
                header_parts.append(f"Engines: {engines_ok}")

        include_fav = config.search.include_favicon if getattr(config.search, "include_favicon", None) is not None else getattr(config.tools, "include_favicon", False)

        formatted_lines = [" | ".join(header_parts), "---"]
        for r in results:
            block_parts = [
                f"[{r['position']}] {r['domain']}",
                f"URL: {r['url']}",
                f"TITLE: {r['title']}",
            ]
            if r.get("channel"):
                chan_str = r['channel']
                if r.get("live_status"):
                    chan_str += f" {r['live_status']}"
                block_parts.append(f"CHANNEL: {chan_str}")
            elif r.get("author"):
                block_parts.append(f"AUTHOR: {r['author']}")
            if r.get("duration"):
                block_parts.append(f"DURATION: {r['duration']}")
            if r.get("views") is not None:
                block_parts.append(f"VIEWS: {r['views']}")
            if r.get("published_date"):
                block_parts.append(f"DATE: {r['published_date']}")
            if r.get("engine"):
                block_parts.append(f"ENGINE: {r['engine']}")
            block_parts.extend([
                f"SNIPPET: {r['snippet']}",
                f"CITE AS: {r['citation']}",
            ])
            if include_fav and r.get("favicon"):
                block_parts.append(f"FAVICON: {r['favicon']}")
            formatted_lines.append("\n".join(block_parts))

        output_text = "\n\n".join(formatted_lines)
        if warning:
            output_text = f"⚠️ {warning}\n\n" + output_text

        return {
            "searched_at": res.get("searched_at"),
            "requested_engines": res.get("requested_engines"),
            "returned_engines": res.get("returned_engines"),
            "unresponsive_engines": res.get("unresponsive_engines"),
            "results": results,
            "warning": warning,
            "all_engines": res.get("all_engines"),
            "formatted_text": output_text,
        }

    elif name == extract_name or name == "web_extract":
        urls = _parse_urls(arguments.get("urls") or arguments.get("url"))

        if not urls:
            return {"error": "Missing required parameter 'urls'"}

        urls = urls[:20]
        force_render = bool(arguments.get("force_render", False))
        only_main_content = bool(arguments.get("only_main_content", True))
        wait_for = arguments.get("wait_for")
        timeout = arguments.get("timeout")
        engine = arguments.get("engine")
        # Validate timeout (1-120s), engine (trafilatura|readability), wait_for (<=200 chars)
        if timeout is not None:
            try:
                timeout = max(1, min(int(timeout), 120))
            except (ValueError, TypeError):
                timeout = None
        if engine is not None and engine not in ("trafilatura", "readability"):
            engine = None
        if wait_for is not None:
            wait_for = str(wait_for)[:200]
        max_chars = arguments.get("max_chars")
        formats = arguments.get("formats")
        fmt = "markdown"
        if formats and ("html" in formats or "raw_html" in formats):
            fmt = "html"

        if getattr(config.extract, "require_max_chars", False) and max_chars is None:
            return {
                "error": (
                    f"Missing required parameter 'max_chars'. You must specify a character limit per URL "
                    f"(between 500 and {config.extract.max_content_chars:,})."
                )
            }

        if max_chars is not None:
            try:
                max_chars = max(500, min(int(max_chars), config.extract.max_content_chars))
            except (ValueError, TypeError):
                if getattr(config.extract, "require_max_chars", False):
                    return {"error": "Invalid 'max_chars' parameter. Must be an integer."}
                max_chars = None

        async def _one(u: str, pos: int) -> Dict[str, Any]:
            try:
                return await _extract_one(
                    config,
                    browser_pool,
                    u,
                    position=pos,
                    force_render=force_render,
                    wait_for=wait_for,
                    output_format=fmt,
                    only_main_content=only_main_content,
                    timeout=timeout,
                    engine=engine,
                    max_chars=max_chars,
                    max_links=arguments.get("max_links", DEFAULT_LINKS),
                )
            except Exception as exc:  # noqa: BLE001
                error_msg = str(exc)
                error_type = "network"
                lower = error_msg.lower()
                if "anti-bot" in lower or "challenge" in lower or "cloudflare" in lower:
                    error_type = "blocked"
                elif "timeout" in lower or "timed out" in lower:
                    error_type = "timeout"
                elif "no content" in lower or "empty" in lower:
                    error_type = "empty"
                return {"url": u, "error": error_msg, "error_type": error_type}

        extracted = await asyncio.gather(*(_one(u, idx + 1) for idx, u in enumerate(urls)))
        sources = [
            {
                "url": r.get("url"),
                "title": r.get("title", ""),
                "citation": r.get("citation", f"[Source]({r.get('url')})"),
            }
            for r in extracted if "error" not in r
        ]

        formatted_blocks = []
        ok_count = sum(1 for r in extracted if "error" not in r)
        from datetime import datetime as _dt
        _now = _dt.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
        formatted_blocks.append(f"EXTRACTED {ok_count} of {len(urls)} URLs | {_now}\n---")

        include_fav = config.extract.include_favicon if getattr(config.extract, "include_favicon", None) is not None else getattr(config.tools, "include_favicon", False)

        for idx, r in enumerate(extracted):
            if "error" in r:
                formatted_blocks.append(
                    f"[{idx+1}] {r['url']}\n"
                    f"ERROR: {r['error']}"
                )
            else:
                t = r.get("title", "")
                dom = r.get("domain", "")
                u = r.get("url", "")
                c = r.get("content", "")
                m = r.get("method", "unknown")
                cit = r.get("citation", f"[{dom}]({u})")
                block = (
                    f"[{idx+1}] {dom} | {m}\n"
                    f"URL: {u}\n"
                    f"TITLE: {t}\n"
                    f"CITE AS: {cit}"
                )
                if r.get('links'):
                    block += "\nLINKS (fetch the specific article URL, not this page):"
                    for _lk in r['links']:
                        _lt = str(_lk.get('text', '')).strip()
                        block += f"\n- [{_lt}]({_lk.get('url', '')})"
                if include_fav and r.get('favicon'):
                    block += f"\nFAVICON: {r['favicon']}"
                block += f"\n\n{c}"
                formatted_blocks.append(block)

        if ok_count == 0:
            err_summary = f"ERROR: All {len(urls)} URLs failed to extract."
            return {
                "error": "All URLs failed to extract",
                "results": list(extracted),
                "formatted_text": f"{err_summary}\n\n" + "\n\n---\n\n".join(formatted_blocks[1:]),
            }
        return {
            "results": list(extracted),
            "sources": sources,
            "formatted_text": "\n\n---\n\n".join(formatted_blocks),
        }

    elif name == youtube_name or name == "youtube_search":
        if not config.youtube.enabled:
            return {"error": "youtube_search requires an API key"}

        query = arguments.get("query")
        channel = arguments.get("channel")
        if not query and not channel:
            return {"error": "Missing required parameter: 'query' or 'channel'"}
        sort_by = arguments.get("sort_by")
        raw_limit = arguments.get("limit")
        default_lim = config.youtube.default_limit
        max_lim = config.youtube.max_limit
        if raw_limit is not None:
            try:
                limit = max(1, min(int(raw_limit), max_lim))
            except (ValueError, TypeError):
                limit = default_lim
        else:
            limit = default_lim

        res = await asyncio.to_thread(
            search_youtube,
            config=config,
            query=query,
            channel=channel,
            sort_by=sort_by,
            limit=limit,
        )
        if not res.get("success"):
            return {"error": res.get("error", "YouTube search failed")}

        results = res.get("results", [])
        warning = res.get("warning")

        target_label = f'"{query}"' if query else ""
        if channel:
            target_label = f"Channel {channel} {target_label}".strip()

        header_parts = [f'YOUTUBE SEARCH RESULTS for {target_label} | {res.get("searched_at", "")}']
        formatted_lines = [" | ".join(header_parts), "---"]
        for r in results:
            block_parts = [
                f"[{r['position']}] {r['domain']}",
                f"URL: {r['url']}",
                f"TITLE: {r['title']}",
            ]
            if r.get("channel"):
                chan_str = r['channel']
                if r.get("live_status"):
                    chan_str += f" {r['live_status']}"
                block_parts.append(f"CHANNEL: {chan_str}")
            if r.get("duration"):
                block_parts.append(f"DURATION: {r['duration']}")
            if r.get("views") is not None:
                block_parts.append(f"VIEWS: {r['views']}")
            if r.get("published_date"):
                block_parts.append(f"DATE: {r['published_date']}")
            block_parts.extend([
                f"SNIPPET: {r['snippet']}",
                f"CITE AS: {r['citation']}",
            ])
            formatted_lines.append("\n".join(block_parts))

        output_text = "\n\n".join(formatted_lines)
        if warning:
            output_text = f"⚠️ {warning}\n\n" + output_text

        return {
            "searched_at": res.get("searched_at"),
            "results": results,
            "warning": warning,
            "formatted_text": output_text,
        }

    else:
        available = [search_name, extract_name]
        if config.youtube.enabled:
            available.append(youtube_name)
        avail_str = "', '".join(available)
        return {"error": f"Unknown tool: '{name}'. Available tools: '{avail_str}'."}


def _rpc_error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


async def process_mcp_rpc(
    payload: Dict[str, Any],
    config: ForageConfig,
    browser_pool: BrowserPool,
) -> Optional[Dict[str, Any]]:
    """Process an MCP JSON-RPC request and return the JSON-RPC response dict (or None for notifications)."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request")
    msg_id = payload.get("id")
    method = payload.get("method")
    if "method" not in payload and "id" in payload and ("result" in payload or "error" in payload):
        return None  # Client response, no reply expected.
    if not isinstance(method, str) or not method:
        return _rpc_error(None, -32600, "Invalid Request")
    if "id" not in payload:
        return None  # A notification must never trigger tool execution or a reply.
    if type(msg_id) not in (int, str):
        return _rpc_error(None, -32600, "Invalid request ID")
    params = payload.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(msg_id, -32602, "Invalid params")

    if method == "initialize":
        version = params.get("protocolVersion")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version if version in _MCP_VERSIONS else _MCP_VERSIONS[-1],
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "forage",
                    "version": __version__,
                },
            },
        }

    elif method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    elif method == "tools/list":
        tools_def = await asyncio.to_thread(get_tool_definitions, config)
        mcp_tools = [
            {
                "name": t["name"],
                "description": t["description"],
                "inputSchema": t["inputSchema"],
            }
            for t in tools_def
        ]
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": mcp_tools},
        }

    elif method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _rpc_error(msg_id, -32602, "Missing or invalid tool name")
        arguments = params.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (ValueError, TypeError):
                return _rpc_error(msg_id, -32602, "Invalid tool arguments")
        if not isinstance(arguments, dict):
            return _rpc_error(msg_id, -32602, "Invalid tool arguments")
        res = await execute_tool_call(tool_name, arguments, config, browser_pool)

        if "error" in res:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error executing tool '{tool_name}': {res['error']}"}],
                    "isError": True,
                },
            }

        formatted_text = res.get("formatted_text", json.dumps(res, indent=2))
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": formatted_text,
                    }
                ],
                "isError": False,
            },
        }

    return _rpc_error(msg_id, -32601, f"Method '{method}' not found")


# --- API Routes ---

@mcp_router.post("/mcp", dependencies=[Depends(_check_mcp_headers)])
@mcp_router.post("/mcp/sse", dependencies=[Depends(_check_mcp_headers)])
@mcp_router.post("/mcp/messages", dependencies=[Depends(_check_mcp_headers)])
async def mcp_post(
    request: Request,
    _auth: None = Depends(require_mcp_auth),
) -> Response:
    """Reply inline unless a legacy SSE session explicitly owns the result."""
    config, browser_pool = _get_config_and_pool(request)
    sid = request.query_params.get("session_id")
    queue = _sse_sessions.get(sid) if sid else None
    if sid is not None and queue is None:
        raise HTTPException(404, "Unknown SSE session")
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)

    batch = isinstance(body, list)
    if batch and (not body or request.headers.get("mcp-protocol-version") in ("2025-06-18", "2025-11-25")):
        return JSONResponse(_rpc_error(None, -32600, "Invalid Request"), status_code=400)
    replies = []
    for item in (body if batch else [body]):
        reply = await process_mcp_rpc(item, config, browser_pool)
        if reply is not None:
            replies.append(reply)
    if not replies:
        return Response(status_code=202)
    if queue is not None:
        if _sse_sessions.get(sid) is not queue:
            raise HTTPException(404, "SSE session closed")
        if queue.qsize() + len(replies) > queue.maxsize:
            raise HTTPException(503, "SSE client backlog full")
        for reply in replies:
            queue.put_nowait(reply)
        return Response(status_code=202)
    return JSONResponse(replies if batch else replies[0])


@mcp_router.get("/mcp", dependencies=[Depends(_check_mcp_headers)])
@mcp_router.get("/mcp/sse", dependencies=[Depends(_check_mcp_headers)])
async def mcp_sse(
    request: Request,
    _auth: None = Depends(require_mcp_auth),
) -> Any:
    """Keep the unversioned GET /mcp alias for existing HTTP+SSE clients."""
    if request.url.path.endswith("/mcp") and (
        "mcp-protocol-version" in request.headers or "text/event-stream" not in request.headers.get("accept", "")
    ):
        raise HTTPException(405, "Use POST for Streamable HTTP", headers={"Allow": "POST"})
    session_id = str(uuid.uuid4())
    queue = asyncio.Queue(maxsize=64)

    async def event_generator():
        _sse_sessions[session_id] = queue
        try:
            # Keep the proxy root path and legacy query authentication.
            endpoint = request.url.replace(
                path=request.scope.get("root_path", "").rstrip("/") + "/mcp/messages"
            ).include_query_params(session_id=session_id)
            yield f"event: endpoint\ndata: {endpoint.path}?{endpoint.query}\n\n"
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=20)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: message\ndata: {json.dumps(data)}\n\n"
        finally:
            _sse_sessions.pop(session_id, None)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@mcp_router.get("/v1/tools")
async def v1_tools_list(
    request: Request,
    _auth: None = Depends(require_mcp_auth),
) -> dict:
    """OpenAI API compatible tool definitions."""
    config, _ = _get_config_and_pool(request)
    tools_def = await asyncio.to_thread(get_tool_definitions, config)
    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["inputSchema"],
            },
        }
        for t in tools_def
    ]
    return {"tools": openai_tools}


@mcp_router.post("/v1/tools/call")
async def v1_tools_call(
    request: Request,
    _auth: None = Depends(require_mcp_auth),
) -> Any:
    """Execute a single OpenAI-compatible function tool call with streaming support."""
    config, browser_pool = _get_config_and_pool(request)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    fn = body.get("function", {})
    if not isinstance(fn, dict):
        fn = {}
    name = body.get("name") or fn.get("name")
    arguments = body.get("arguments") or fn.get("arguments")

    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except Exception:
            arguments = {}
    elif not isinstance(arguments, dict):
        arguments = {}

    if not name:
        raise HTTPException(status_code=400, detail="Missing tool name")

    is_stream = bool(body.get("stream", False)) or bool(
        request.headers.get("accept", "") and "text/event-stream" in request.headers.get("accept", "").lower()
    )

    if is_stream:
        async def _stream_tool_events():
            extract_name = config.tools.extract_name
            if name == extract_name or name == "web_extract":
                urls = _parse_urls(arguments.get("urls", []))
                urls = urls[:20]
                if not urls:
                    err_payload = json.dumps({"error": "Missing required parameter 'urls'"})
                    yield f"data: {err_payload}\n\n"
                    yield "data: [DONE]\n\n"
                    return
                max_chars = arguments.get("max_chars")
                if max_chars is not None:
                    try:
                        max_chars = max(500, min(int(max_chars), config.extract.max_content_chars))
                    except (ValueError, TypeError):
                        max_chars = None
                formats = arguments.get("formats")
                fmt = "html" if (formats and ("html" in formats or "raw_html" in formats)) else "markdown"
                force_render = bool(arguments.get("force_render", False))
                wait_for = arguments.get("wait_for")
                if wait_for is not None:
                    wait_for = str(wait_for)[:200]
                only_main_content = bool(arguments.get("only_main_content", True))
                timeout = arguments.get("timeout")
                if timeout is not None:
                    try:
                        timeout = max(1, min(int(timeout), 120))
                    except (ValueError, TypeError):
                        timeout = None
                engine = arguments.get("engine")
                if engine is not None and engine not in ("trafilatura", "readability"):
                    engine = None

                async def _one(u: str, pos: int) -> Dict[str, Any]:
                    try:
                        return await _extract_one(
                            config,
                            browser_pool,
                            u,
                            position=pos,
                            force_render=force_render,
                            wait_for=wait_for,
                            output_format=fmt,
                            only_main_content=only_main_content,
                            timeout=timeout,
                            engine=engine,
                            max_chars=max_chars,
                            max_links=arguments.get("max_links", DEFAULT_LINKS),
                        )
                    except Exception as exc:  # noqa: BLE001
                        return {"url": u, "error": str(exc)}

                tasks = [asyncio.create_task(_one(u, idx + 1)) for idx, u in enumerate(urls)]
                try:
                    for coro in asyncio.as_completed(tasks):
                        res = await coro
                        yield f"data: {json.dumps(res, ensure_ascii=False)}\n\n"
                finally:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                yield "data: [DONE]\n\n"
            else:
                res = await execute_tool_call(name, arguments, config, browser_pool)
                yield f"data: {json.dumps(res, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            _stream_tool_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    result = await execute_tool_call(name, arguments, config, browser_pool)
    if "error" in result:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": result["error"], "result": result},
        )
    return JSONResponse(content={"success": True, "result": result})


@mcp_router.get("/v1/models")
@mcp_router.get("/models")
async def get_v1_models(
    request: Request,
    _auth: None = Depends(require_mcp_auth),
) -> JSONResponse:
    """OpenAI API compatible models listing endpoint."""
    config, _ = _get_config_and_pool(request)
    search_name = config.tools.search_name
    extract_name = config.tools.extract_name
    youtube_name = getattr(config.tools, "youtube_name", "youtube_search")

    models_data = [
        {
            "id": search_name,
            "object": "model",
            "created": 1700000000,
            "owned_by": "forage",
            "permission": [],
            "root": search_name,
            "parent": None,
        },
        {
            "id": extract_name,
            "object": "model",
            "created": 1700000000,
            "owned_by": "forage",
            "permission": [],
            "root": extract_name,
            "parent": None,
        },
    ]

    if config.youtube.enabled:
        models_data.append({
            "id": youtube_name,
            "object": "model",
            "created": 1700000000,
            "owned_by": "forage",
            "permission": [],
            "root": youtube_name,
            "parent": None,
        })

    return JSONResponse(
        content={
            "object": "list",
            "data": models_data,
        }
    )


async def _stream_openai_chat_completions(
    tool_name: str,
    args: Dict[str, Any],
    model_requested: str,
    config: ForageConfig,
    browser_pool: BrowserPool,
):
    """Generator for streaming OpenAI chat.completion.chunk SSE responses."""
    import time
    msg_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    def _chunk(content: Optional[str] = None, role: Optional[str] = None, finish_reason: Optional[str] = None) -> str:
        delta = {}
        if role:
            delta["role"] = role
        if content:
            delta["content"] = content
        payload = {
            "id": msg_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_requested,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    # Initial role chunk
    yield _chunk(role="assistant")

    extract_name = config.tools.extract_name

    if tool_name == extract_name or tool_name == "web_extract":
        urls = _parse_urls(args.get("urls", []))
        urls = urls[:20]

        if not urls:
            yield _chunk(content="Error: Missing required parameter 'urls'")
            yield _chunk(finish_reason="stop")
            yield "data: [DONE]\n\n"
            return

        force_render = bool(args.get("force_render", False))
        wait_for = args.get("wait_for")
        if wait_for is not None:
            wait_for = str(wait_for)[:200]
        only_main_content = bool(args.get("only_main_content", True))
        timeout = args.get("timeout")
        if timeout is not None:
            try:
                timeout = max(1, min(int(timeout), 120))
            except (ValueError, TypeError):
                timeout = None
        engine = args.get("engine")
        if engine is not None and engine not in ("trafilatura", "readability"):
            engine = None
        max_chars = args.get("max_chars")
        formats = args.get("formats")
        fmt = "html" if (formats and ("html" in formats or "raw_html" in formats)) else "markdown"

        if max_chars is not None:
            try:
                max_chars = max(500, min(int(max_chars), config.extract.max_content_chars))
            except (ValueError, TypeError):
                max_chars = None

        from datetime import datetime as _dt
        _now = _dt.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
        yield _chunk(content=f"EXTRACTING {len(urls)} URLs | {_now}\n\n---\n\n")

        include_fav = config.extract.include_favicon if getattr(config.extract, "include_favicon", None) is not None else getattr(config.tools, "include_favicon", False)

        async def _one_stream(u: str, pos: int) -> tuple[int, Dict[str, Any]]:
            try:
                return pos, await _extract_one(
                    config,
                    browser_pool,
                    u,
                    position=pos,
                    force_render=force_render,
                    wait_for=wait_for,
                    output_format=fmt,
                    only_main_content=only_main_content,
                    timeout=timeout,
                    engine=engine,
                    max_chars=max_chars,
                    max_links=args.get("max_links", DEFAULT_LINKS),
                )
            except Exception as exc:  # noqa: BLE001
                return pos, {"url": u, "error": str(exc)}

        tasks = [asyncio.create_task(_one_stream(u, idx + 1)) for idx, u in enumerate(urls)]
        try:
            for coro in asyncio.as_completed(tasks):
                pos, r = await coro
                if "error" in r:
                    block = f"[{pos}] {r['url']}\nERROR: {r['error']}\n\n---\n\n"
                else:
                    t = r.get("title", "")
                    dom = r.get("domain", "")
                    u = r.get("url", "")
                    c = r.get("content", "")
                    m = r.get("method", "unknown")
                    cit = r.get("citation", f"[{dom}]({u})")
                    block = (
                        f"[{pos}] {dom} | {m}\n"
                        f"URL: {u}\n"
                        f"TITLE: {t}\n"
                        f"CITE AS: {cit}"
                    )
                    if r.get('links'):
                        block += "\nLINKS (fetch the specific article URL, not this page):"
                        for _lk in r['links']:
                            block += f"\n- [{str(_lk.get('text', '')).strip()}]({_lk.get('url', '')})"
                    if include_fav and r.get('favicon'):
                        block += f"\nFAVICON: {r['favicon']}"
                    block += f"\n\n{c}\n\n---\n\n"
                yield _chunk(content=block)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    else:
        # Search execution
        res = await execute_tool_call(tool_name, args, config, browser_pool)
        formatted_text = res.get("formatted_text", json.dumps(res, indent=2))
        yield _chunk(content=formatted_text)

    # Final stop chunk
    yield _chunk(finish_reason="stop")
    yield "data: [DONE]\n\n"


@mcp_router.post("/v1/chat/completions")
async def post_v1_chat_completions(
    request: Request,
    _auth: None = Depends(require_mcp_auth),
) -> Any:
    """OpenAI API compatible chat completion endpoint for tool invocation with streaming support."""
    config, browser_pool = _get_config_and_pool(request)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    messages = body.get("messages", [])
    model_requested = body.get("model", config.tools.search_name)
    is_stream = bool(body.get("stream", False)) or bool(
        request.headers.get("accept", "") and "text/event-stream" in request.headers.get("accept", "").lower()
    )

    query = ""
    for msg in reversed(messages):
        content = msg.get("content", "")
        if isinstance(content, str) and content.strip():
            query = content.strip()
            break

    search_name = config.tools.search_name
    extract_name = config.tools.extract_name
    youtube_name = getattr(config.tools, "youtube_name", "youtube_search")

    import re as _re
    urls = _re.findall(r'https?://[^\s>"]+', query)

    if model_requested == youtube_name:
        tool_name = youtube_name
        args: Dict[str, Any] = {"query": query}
        if body.get("limit"):
            args["limit"] = body.get("limit")
    elif model_requested == extract_name or (urls and model_requested != search_name):
        tool_name = extract_name
        args = {"urls": urls if urls else [query]}
        if body.get("max_chars"):
            args["max_chars"] = body.get("max_chars")
        if "max_links" in body:
            args["max_links"] = body["max_links"]
    else:
        tool_name = search_name
        args = {"query": query or "test"}
        if body.get("limit"):
            args["limit"] = body.get("limit")
        if body.get("language"):
            args["language"] = body.get("language")
        if body.get("engines"):
            args["engines"] = body.get("engines")

    if is_stream:
        return StreamingResponse(
            _stream_openai_chat_completions(tool_name, args, model_requested, config, browser_pool),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    result = await execute_tool_call(tool_name, args, config, browser_pool)
    formatted_text = result.get("formatted_text", json.dumps(result, indent=2))

    return JSONResponse(
        content={
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_requested,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": formatted_text,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }
    )

