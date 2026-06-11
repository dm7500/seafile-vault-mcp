"""Seafile REST API client for a single configured library."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, AsyncIterator
import httpx

logger = logging.getLogger(__name__)


class SeafileError(Exception):
    """Base error for Seafile API failures."""


class SeafileAuthError(SeafileError):
    """Authentication or permission failure."""


class SeafileNotFoundError(SeafileError):
    """Requested path does not exist."""


class SeafileUploadError(SeafileError):
    """File upload failed."""


@dataclass(frozen=True)
class Dirent:
    """A single directory entry returned by list_directory."""

    name: str
    type: str  # "file" or "dir"
    size: int
    modified_time: int  # Unix timestamp (seconds)


def normalize_path(path: str) -> str:
    """Normalize a Seafile library path to start with '/'."""
    path = (path or "/").strip()
    if not path.startswith("/"):
        path = f"/{path}"
    # Collapse duplicate slashes and remove trailing slash (except root).
    parts = [part for part in path.split("/") if part]
    if not parts:
        return "/"
    return "/" + "/".join(parts)


def split_parent_and_name(path: str) -> tuple[str, str]:
    """Split a file path into parent directory and filename."""
    path = normalize_path(path)
    if path == "/":
        raise SeafileError("Cannot split root path into parent and name")
    parent = os.path.dirname(path) or "/"
    name = os.path.basename(path)
    return parent, name


class SeafileClient:
    """Async client scoped to one Seafile library (repo)."""

    def __init__(self, base_url: str, token: str, repo_id: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.repo_id = repo_id
        self._headers = {
            "Authorization": f"Token {token}",
            "Accept": "application/json; charset=utf-8; indent=4",
        }
        self._timeout = timeout

    def _api_url(self, endpoint: str) -> str:
        return f"{self.base_url}{endpoint}"

    def _handle_response(self, response: httpx.Response, *, context: str) -> Any:
        if response.status_code in (401, 403):
            raise SeafileAuthError(f"{context}: authentication failed (HTTP {response.status_code})")
        if response.status_code == 404:
            raise SeafileNotFoundError(f"{context}: not found (HTTP 404)")
        if response.status_code >= 400:
            detail = response.text[:200] if response.text else ""
            raise SeafileError(f"{context}: HTTP {response.status_code} {detail}".strip())

        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            return response.json()
        return response.text

    async def verify_access(self) -> None:
        """Confirm the token can access the configured repository."""
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
            response = await client.get(url, headers=self._headers, params={"p": "/"})
            self._handle_response(response, context="Verify repository access")

    async def list_directory(self, path: str = "/") -> list[Dirent]:
        path = normalize_path(path)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
            response = await client.get(url, headers=self._headers, params={"p": path})
            data = self._handle_response(response, context=f"List directory {path}")

        if not isinstance(data, list):
            raise SeafileError(f"Unexpected directory listing response for {path}")

        entries: list[Dirent] = []
        for item in data:
            entries.append(
                Dirent(
                    name=item.get("name", ""),
                    type=item.get("type", "file"),
                    size=int(item.get("size", 0) or 0),
                    modified_time=int(item.get("mtime", 0) or 0),
                )
            )
        return entries

    async def read_file_bytes(self, path: str) -> bytes:
        path = normalize_path(path)
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True) as client:
            url = self._api_url(f"/api2/repos/{self.repo_id}/file/")
            response = await client.get(url, headers=self._headers, params={"p": path})
            download_url = self._extract_download_url(response)
            content_response = await client.get(download_url)
            if content_response.status_code >= 400:
                raise SeafileError(
                    f"Download failed for {path}: HTTP {content_response.status_code}"
                )
            return content_response.content

    def _extract_download_url(self, response: httpx.Response) -> str:
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if location:
                return location

        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            data = response.json()
            if isinstance(data, str):
                return data.strip('"')
            if isinstance(data, dict):
                for key in ("url", "download_url", "link"):
                    if key in data and data[key]:
                        return str(data[key])

        text = response.text.strip().strip('"')
        if text.startswith("http"):
            return text

        self._handle_response(response, context="Get download link")
        raise SeafileError("Could not resolve Seafile download URL")

    async def write_file(self, path: str, content: str, *, overwrite: bool = True) -> None:
        path = normalize_path(path)
        parent_dir, filename = split_parent_and_name(path)
        data = content.encode("utf-8")

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            upload_link_url = self._api_url(f"/api2/repos/{self.repo_id}/upload-link/")
            link_response = await client.get(
                upload_link_url, headers=self._headers, params={"p": parent_dir}
            )
            upload_url = self._extract_download_url(link_response)

            files = {"file": (filename, data, "application/octet-stream")}
            form = {
                "parent_dir": parent_dir,
                "replace": "1" if overwrite else "0",
            }
            upload_response = await client.post(upload_url, files=files, data=form)
            if upload_response.status_code >= 400:
                raise SeafileUploadError(
                    f"Upload failed for {path}: HTTP {upload_response.status_code}"
                )

    async def create_directory(self, path: str) -> None:
        path = normalize_path(path)
        if path == "/":
            raise SeafileError("Cannot create root directory")

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
            response = await client.post(
                url,
                headers=self._headers,
                params={"p": path},
                data={"operation": "mkdir", "create_parents": "true"},
            )
            if response.status_code in (200, 201):
                return
            self._handle_response(response, context=f"Create directory {path}")

    async def delete_path(self, path: str) -> None:
        path = normalize_path(path)
        if path == "/":
            raise SeafileError("Cannot delete root directory")

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            file_url = self._api_url(f"/api2/repos/{self.repo_id}/file/")
            file_response = await client.delete(
                file_url, headers=self._headers, params={"p": path}
            )
            if file_response.status_code in (200, 204):
                return

            dir_url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
            dir_response = await client.delete(
                dir_url, headers=self._headers, params={"p": path}
            )
            if dir_response.status_code in (200, 204):
                return

            if file_response.status_code == 404 and dir_response.status_code == 404:
                raise SeafileNotFoundError(f"Delete failed: {path} not found")
            if file_response.status_code in (401, 403) or dir_response.status_code in (401, 403):
                raise SeafileAuthError(f"Delete failed for {path}: permission denied")
            raise SeafileError(
                f"Delete failed for {path}: "
                f"file HTTP {file_response.status_code}, dir HTTP {dir_response.status_code}"
            )

    async def walk_files(self, path: str = "/") -> AsyncIterator[tuple[str, Dirent]]:
        """Recursively yield (full_path, dirent) for every file in the library."""
        path = normalize_path(path)
        entries = await self.list_directory(path)
        for entry in entries:
            full_path = path if path == "/" else f"{path}/{entry.name}"
            if entry.type == "dir":
                async for child in self.walk_files(full_path):
                    yield child
            else:
                yield full_path, entry


class SyncSeafileClient:
    """Synchronous Seafile client for background indexing threads."""

    def __init__(self, base_url: str, token: str, repo_id: str, timeout: float = 60.0) -> None:
        self._async = SeafileClient(base_url, token, repo_id, timeout=timeout)

    def list_directory(self, path: str = "/") -> list[Dirent]:
        import asyncio

        return asyncio.run(self._async.list_directory(path))

    def read_file_bytes(self, path: str) -> bytes:
        import asyncio

        return asyncio.run(self._async.read_file_bytes(path))

    def walk_files(self, path: str = "/") -> list[tuple[str, Dirent]]:
        import asyncio

        async def _collect() -> list[tuple[str, Dirent]]:
            results: list[tuple[str, Dirent]] = []
            async for item in self._async.walk_files(path):
                results.append(item)
            return results

        return asyncio.run(_collect())
