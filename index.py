"""SQLite FTS5 full-text search index for the Seafile vault."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from typing import Callable, Literal

from seafile import Dirent, SyncSeafileClient

logger = logging.getLogger(__name__)

# Plain-text extensions indexed for full-text search.
TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".txt",
        ".sql",
        ".py",
        ".js",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".html",
        ".htm",
        ".xml",
        ".rst",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".bat",
        ".rb",
        ".go",
        ".rs",
        ".java",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".ts",
        ".tsx",
        ".jsx",
        ".css",
        ".scss",
        ".less",
        ".vue",
        ".tex",
        ".bib",
        ".org",
        ".wiki",
        ".adoc",
        ".asciidoc",
    }
)


MatchQuality = Literal["exact", "partial"]


@dataclass(frozen=True)
class SearchResult:
    path: str
    snippet: str
    modified_time: int
    match_quality: MatchQuality


def is_text_file(path: str) -> bool:
    _, ext = os.path.splitext(path.lower())
    return ext in TEXT_EXTENSIONS


def decode_text_content(data: bytes) -> str | None:
    """Return UTF-8 text content, or None if the payload looks binary."""
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _extract_tokens(query: str) -> list[str]:
    return re.findall(r"\w+", query, flags=re.UNICODE)


def build_fts_and_query(query: str) -> str:
    """Convert a user query into an FTS5 AND match (all tokens required)."""
    tokens = _extract_tokens(query)
    if not tokens:
        return '""'
    return " ".join(f'"{token}"' for token in tokens)


def build_fts_or_query(query: str) -> str:
    """Convert a user query into an FTS5 OR match (any token matches)."""
    tokens = _extract_tokens(query)
    if not tokens:
        return '""'
    return " OR ".join(f'"{token}"' for token in tokens)


def build_fts_query(query: str) -> str:
    """Alias for OR query (partial-match fallback)."""
    return build_fts_or_query(query)


class VaultIndex:
    """Persistent FTS5 index of vault file contents."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
                        path UNINDEXED,
                        content,
                        modified_time UNINDEXED
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def count(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT COUNT(*) AS c FROM vault_fts").fetchone()
                return int(row["c"]) if row else 0
            finally:
                conn.close()

    def get_modified_time(self, path: str) -> int | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT modified_time FROM vault_fts WHERE path = ?",
                    (path,),
                ).fetchone()
                return int(row["modified_time"]) if row else None
            finally:
                conn.close()

    def upsert(self, path: str, content: str, modified_time: int) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM vault_fts WHERE path = ?", (path,))
                conn.execute(
                    "INSERT INTO vault_fts(path, content, modified_time) VALUES (?, ?, ?)",
                    (path, content, modified_time),
                )
                conn.commit()
            finally:
                conn.close()

    def remove(self, path: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM vault_fts WHERE path = ?", (path,))
                conn.commit()
            finally:
                conn.close()

    def _execute_search(
        self,
        fts_query: str,
        path_filter: str | None,
        match_quality: MatchQuality,
    ) -> list[SearchResult]:
        sql = """
            SELECT
                path,
                snippet(vault_fts, 1, '>>>', '<<<', '...', 32) AS snippet,
                modified_time
            FROM vault_fts
            WHERE vault_fts MATCH ?
        """
        params: list[object] = [fts_query]

        if path_filter:
            normalized = path_filter if path_filter.startswith("/") else f"/{path_filter}"
            if not normalized.endswith("%"):
                normalized = normalized.rstrip("/") + "/%"
            sql += " AND path LIKE ?"
            params.append(normalized)

        sql += " ORDER BY rank LIMIT 50"

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
                return [
                    SearchResult(
                        path=row["path"],
                        snippet=row["snippet"],
                        modified_time=int(row["modified_time"]),
                        match_quality=match_quality,
                    )
                    for row in rows
                ]
            finally:
                conn.close()

    def search(self, query: str, path_filter: str | None = None) -> list[SearchResult]:
        exact_results = self._execute_search(
            build_fts_and_query(query), path_filter, "exact"
        )
        if exact_results:
            return exact_results
        return self._execute_search(build_fts_or_query(query), path_filter, "partial")

    def index_file(
        self,
        client: SyncSeafileClient,
        path: str,
        dirent: Dirent,
    ) -> bool:
        """Download and index a single text file. Returns True if indexed."""
        if not is_text_file(path):
            return False

        try:
            raw = client.read_file_bytes(path)
        except Exception as exc:
            logger.warning("Failed to read %s for indexing: %s", path, exc)
            return False

        content = decode_text_content(raw)
        if content is None:
            return False

        self.upsert(path, content, dirent.modified_time)
        return True

    def build_full_index(
        self,
        client: SyncSeafileClient,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> tuple[int, int]:
        """Walk the library and index all text files. Returns (indexed, skipped)."""
        files = client.walk_files("/")
        total = len(files)
        indexed = 0
        skipped = 0

        for i, (path, dirent) in enumerate(files, start=1):
            if progress_callback:
                progress_callback(i, total, path)
            if self.index_file(client, path, dirent):
                indexed += 1
            else:
                skipped += 1

        return indexed, skipped

    def sync_library(
        self,
        client: SyncSeafileClient,
        *,
        progress_callback: Callable[[str], None] | None = None,
    ) -> tuple[int, int, int]:
        """Incremental sync: re-index changed files and remove stale entries."""
        library_files = {path: dirent for path, dirent in client.walk_files("/")}
        indexed_paths = self.list_paths()

        updated = 0
        removed = 0

        for path, dirent in library_files.items():
            if not is_text_file(path):
                continue
            stored_mtime = self.get_modified_time(path)
            if stored_mtime is None or stored_mtime < dirent.modified_time:
                if progress_callback:
                    progress_callback(f"Re-indexing {path}")
                if self.index_file(client, path, dirent):
                    updated += 1

        for path in indexed_paths:
            if path not in library_files:
                if progress_callback:
                    progress_callback(f"Removing deleted file {path}")
                self.remove(path)
                removed += 1

        return updated, removed, len(library_files)

    def list_paths(self) -> set[str]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT path FROM vault_fts").fetchall()
                return {row["path"] for row in rows}
            finally:
                conn.close()

    def index_content(self, path: str, content: str, modified_time: int) -> None:
        """Index in-memory text content without downloading from Seafile."""
        if not is_text_file(path):
            self.remove(path)
            return
        self.upsert(path, content, modified_time)
