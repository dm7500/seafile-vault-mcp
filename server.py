"""Seafile Vault MCP server — remote MCP access to a Seafile knowledge library."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount

from index import VaultIndex, decode_text_content
from seafile import (
    SeafileAuthError,
    SeafileClient,
    SeafileError,
    SeafileNotFoundError,
    SeafileUploadError,
    SyncSeafileClient,
    normalize_path,
    split_parent_and_name,
)

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 60


@dataclass
class AppContext:
    """Shared application state available to MCP tools."""

    seafile: SeafileClient
    index: VaultIndex
    sync_client: SyncSeafileClient
    stop_event: threading.Event
    poll_thread: threading.Thread | None = None


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable {name} is not set")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return int(raw)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require MCP_AUTH_TOKEN as a Bearer token on every request."""

    def __init__(self, app: Any, expected_token: str) -> None:
        super().__init__(app)
        self.expected_token = expected_token

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse({"error": "Missing or invalid Authorization header"}, status_code=401)
        token = auth_header.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token, self.expected_token):
            return JSONResponse({"error": "Invalid bearer token"}, status_code=401)
        return await call_next(request)


def _index_poll_loop(ctx: AppContext) -> None:
    """Background thread: poll Seafile for changed files and refresh the FTS index."""
    logger.info("Index poller started (interval=%ss)", POLL_INTERVAL_SECONDS)
    while not ctx.stop_event.wait(POLL_INTERVAL_SECONDS):
        try:
            updated, removed, total = ctx.index.sync_library(
                ctx.sync_client,
                progress_callback=lambda msg: logger.debug(msg),
            )
            if updated or removed:
                logger.info(
                    "Index sync complete: %d updated, %d removed (%d library files)",
                    updated,
                    removed,
                    total,
                )
        except Exception:
            logger.exception("Index sync failed")


def _startup_index(ctx: AppContext) -> None:
    """Build or load the search index on server startup."""
    existing = ctx.index.count()
    if existing == 0:
        logger.info("No existing index found — building full-text index from library")

        def progress(current: int, total: int, path: str) -> None:
            if current == 1 or current == total or current % 25 == 0:
                logger.info("Indexing progress: %d/%d — %s", current, total, path)

        indexed, skipped = ctx.index.build_full_index(ctx.sync_client, progress_callback=progress)
        logger.info("Full index build complete: %d indexed, %d skipped", indexed, skipped)
    else:
        logger.info("Loaded existing index (%d files) — running incremental sync", existing)
        updated, removed, total = ctx.index.sync_library(
            ctx.sync_client,
            progress_callback=lambda msg: logger.debug(msg),
        )
        logger.info(
            "Startup sync complete: %d updated, %d removed (%d library files)",
            updated,
            removed,
            total,
        )


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    """Initialize Seafile client, search index, and background poller."""
    seafile_url = _require_env("SEAFILE_URL")
    seafile_token = _require_env("SEAFILE_TOKEN")
    seafile_repo_id = _require_env("SEAFILE_REPO_ID")
    index_db_path = os.environ.get("INDEX_DB_PATH", "/data/index.db").strip() or "/data/index.db"

    seafile = SeafileClient(seafile_url, seafile_token, seafile_repo_id)
    sync_client = SyncSeafileClient(seafile_url, seafile_token, seafile_repo_id)
    index = VaultIndex(index_db_path)
    stop_event = threading.Event()

    logger.info("Verifying Seafile repository access (repo=%s)", seafile_repo_id)
    await seafile.verify_access()
    logger.info("Seafile connection verified")

    ctx = AppContext(
        seafile=seafile,
        index=index,
        sync_client=sync_client,
        stop_event=stop_event,
    )

    await asyncio.to_thread(_startup_index, ctx)

    poll_thread = threading.Thread(
        target=_index_poll_loop,
        args=(ctx,),
        name="index-poller",
        daemon=True,
    )
    ctx.poll_thread = poll_thread
    poll_thread.start()

    try:
        yield ctx
    finally:
        stop_event.set()
        if poll_thread.is_alive():
            poll_thread.join(timeout=5)
        await seafile.close()
        sync_client.close()
        logger.info("Seafile Vault MCP server shut down")


mcp = FastMCP(
    "seafile-vault-mcp",
    instructions=(
        "Read and write a personal knowledge vault stored in a Seafile library. "
        "Use search_vault for full-text search across indexed notes and documents."
    ),
    lifespan=app_lifespan,
    stateless_http=True,
    json_response=True,
)


def _get_ctx(ctx: Context) -> AppContext:
    return ctx.request_context.lifespan_context


@mcp.tool()
async def read_file(path: str, ctx: Context) -> str:
    """Read any file from the Seafile library by path.

    Returns raw text for text files. Binary files return metadata only.
    """
    app = _get_ctx(ctx)
    path = normalize_path(path)
    try:
        data = await app.seafile.read_file_bytes(path)
    except SeafileNotFoundError:
        return f"Error: file not found: {path}"
    except SeafileAuthError:
        return f"Error: permission denied reading {path}"
    except SeafileError as exc:
        return f"Error reading {path}: {exc}"

    text = decode_text_content(data)
    if text is not None:
        return text

    size = len(data)
    return (
        f"[Binary file: {path}]\n"
        f"Size: {size} bytes\n"
        f"Content cannot be displayed as text."
    )


@mcp.tool()
async def write_file(ctx: Context, path: str, content: str, overwrite: bool = True) -> str:
    """Write content to a file in the Seafile library.

    Creates the file if it does not exist. Uses Seafile's two-step upload flow.
    """
    app = _get_ctx(ctx)
    path = normalize_path(path)
    try:
        await app.seafile.write_file(path, content, overwrite=overwrite)
        modified_time = int(time.time())
        try:
            parent_dir, filename = split_parent_and_name(path)
            entries = await app.seafile.list_directory(parent_dir)
            match = next((entry for entry in entries if entry.name == filename), None)
            if match is not None:
                modified_time = match.modified_time
        except SeafileError:
            pass
        app.index.index_content(path, content, modified_time)
        return f"Successfully wrote {path}"
    except SeafileNotFoundError:
        return f"Error: parent directory not found for {path}"
    except SeafileAuthError:
        return f"Error: permission denied writing {path}"
    except SeafileUploadError as exc:
        return f"Error uploading {path}: {exc}"
    except SeafileError as exc:
        return f"Error writing {path}: {exc}"


@mcp.tool()
async def create_directory(path: str, ctx: Context) -> str:
    """Create a directory at the given path in the Seafile library."""
    app = _get_ctx(ctx)
    path = normalize_path(path)
    try:
        await app.seafile.create_directory(path)
        return f"Successfully created directory {path}"
    except SeafileAuthError:
        return f"Error: permission denied creating {path}"
    except SeafileError as exc:
        return f"Error creating directory {path}: {exc}"


@mcp.tool()
async def delete_file(path: str, ctx: Context) -> str:
    """Delete a file or empty directory at the given path."""
    app = _get_ctx(ctx)
    path = normalize_path(path)
    try:
        await app.seafile.delete_path(path)
        app.index.remove(path)
        return f"Successfully deleted {path}"
    except SeafileNotFoundError:
        return f"Error: path not found: {path}"
    except SeafileAuthError:
        return f"Error: permission denied deleting {path}"
    except SeafileError as exc:
        return f"Error deleting {path}: {exc}"


@mcp.tool()
async def list_directory(ctx: Context, path: str = "/") -> list[dict[str, Any]]:
    """List contents of a directory with name, type, size, and modified time."""
    app = _get_ctx(ctx)
    path = normalize_path(path)
    try:
        entries = await app.seafile.list_directory(path)
        return [
            {
                "name": entry.name,
                "type": entry.type,
                "size": entry.size,
                "modified_time": entry.modified_time,
                "path": path if path == "/" else f"{path}/{entry.name}",
            }
            for entry in entries
        ]
    except SeafileNotFoundError:
        return [{"error": f"Directory not found: {path}"}]
    except SeafileAuthError:
        return [{"error": f"Permission denied listing {path}"}]
    except SeafileError as exc:
        return [{"error": f"Error listing {path}: {exc}"}]


@mcp.tool()
async def search_vault(
    ctx: Context,
    query: str,
    path_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Full-text search across indexed vault contents using SQLite FTS5.

    Returns matching file paths with a short snippet around each match.
    Optionally scope results to a subdirectory with path_filter.
    """
    app = _get_ctx(ctx)
    try:
        results = app.index.search(query, path_filter=path_filter)
        return [
            {
                "path": result.path,
                "snippet": result.snippet,
                "modified_time": result.modified_time,
                "match_quality": result.match_quality,
            }
            for result in results
        ]
    except Exception as exc:
        return [{"error": f"Search failed: {exc}"}]


def _parse_allowed_origins() -> list[str]:
    raw = os.environ.get("MCP_ALLOWED_ORIGINS", "").strip()
    if not raw:
        return []
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def create_app() -> Starlette:
    """Build the Starlette ASGI application with auth and optional CORS middleware."""
    mcp_auth_token = _require_env("MCP_AUTH_TOKEN")

    @contextlib.asynccontextmanager
    async def starlette_lifespan(app: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    middleware: list[Middleware] = [
        Middleware(BearerAuthMiddleware, expected_token=mcp_auth_token),
    ]
    allowed_origins = _parse_allowed_origins()
    if allowed_origins:
        middleware.insert(
            0,
            Middleware(
                CORSMiddleware,
                allow_origins=allowed_origins,
                allow_methods=["GET", "POST", "DELETE"],
                allow_headers=["*"],
                expose_headers=["Mcp-Session-Id"],
            ),
        )

    return Starlette(
        routes=[Mount("/", app=mcp.streamable_http_app())],
        lifespan=starlette_lifespan,
        middleware=middleware,
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    host = os.environ.get("MCP_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = _env_int("MCP_PORT", 8000)

    logger.info("Starting Seafile Vault MCP server on %s:%d", host, port)
    logger.info("MCP endpoint: http://%s:%d/mcp", host, port)

    app = create_app()
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
