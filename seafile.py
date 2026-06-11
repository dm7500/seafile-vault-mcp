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


class _RecursiveListingUnsupported(Exception):
    """Raised when the server rejects recursive directory listing."""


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


def _parse_dirent_list(data: Any, *, context: str) -> list[Dirent]:
    if not isinstance(data, list):
        raise SeafileError(f"Unexpected directory listing response for {context}")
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


def _handle_response(response: httpx.Response, *, context: str) -> Any:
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


def _extract_download_url(response: httpx.Response) -> str:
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

    _handle_response(response, context="Get download link")
    raise SeafileError("Could not resolve Seafile download URL")


def _is_already_exists_response(response: httpx.Response) -> bool:
    if response.status_code in (200, 201):
        return True
    if response.status_code == 400:
        text = response.text.lower()
        return "exist" in text or "already" in text
    return False


def _join_parent_name(parent_dir: str, name: str) -> str:
    parent_dir = normalize_path(parent_dir)
    if parent_dir == "/":
        return f"/{name}"
    return f"{parent_dir}/{name}"


def _parse_recursive_file_entries(data: Any, root_path: str) -> list[tuple[str, Dirent]]:
    if not isinstance(data, list):
        raise SeafileError("Unexpected recursive directory listing response")

    root_path = normalize_path(root_path)
    files: list[tuple[str, Dirent]] = []
    for item in data:
        if item.get("type") != "file":
            continue
        name = item.get("name", "")
        parent_dir = item.get("parent_dir")
        if parent_dir is not None:
            full_path = _join_parent_name(str(parent_dir), name)
        else:
            full_path = _join_parent_name(root_path, name)
        dirent = Dirent(
            name=name,
            type="file",
            size=int(item.get("size", 0) or 0),
            modified_time=int(item.get("mtime", 0) or 0),
        )
        files.append((full_path, dirent))
    return files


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
        self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        self._recursive_listing_supported: bool | None = None
        self._recursive_fallback_logged = False

    def _api_url(self, endpoint: str) -> str:
        return f"{self.base_url}{endpoint}"

    async def close(self) -> None:
        await self._client.aclose()

    async def verify_access(self) -> None:
        """Confirm the token can access the configured repository."""
        url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        response = await self._client.get(url, headers=self._headers, params={"p": "/"})
        _handle_response(response, context="Verify repository access")

    async def list_directory(self, path: str = "/") -> list[Dirent]:
        path = normalize_path(path)
        url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        response = await self._client.get(url, headers=self._headers, params={"p": path})
        data = _handle_response(response, context=f"List directory {path}")
        return _parse_dirent_list(data, context=path)

    async def read_file_bytes(self, path: str) -> bytes:
        path = normalize_path(path)
        url = self._api_url(f"/api2/repos/{self.repo_id}/file/")
        response = await self._client.get(url, headers=self._headers, params={"p": path})
        download_url = _extract_download_url(response)
        content_response = await self._client.get(download_url)
        if content_response.status_code >= 400:
            raise SeafileError(f"Download failed for {path}: HTTP {content_response.status_code}")
        return content_response.content

    async def write_file(self, path: str, content: str, *, overwrite: bool = True) -> None:
        path = normalize_path(path)
        parent_dir, filename = split_parent_and_name(path)
        data = content.encode("utf-8")

        upload_link_url = self._api_url(f"/api2/repos/{self.repo_id}/upload-link/")
        link_response = await self._client.get(
            upload_link_url, headers=self._headers, params={"p": parent_dir}
        )
        upload_url = _extract_download_url(link_response)

        files = {"file": (filename, data, "application/octet-stream")}
        form = {
            "parent_dir": parent_dir,
            "replace": "1" if overwrite else "0",
        }
        upload_response = await self._client.post(upload_url, files=files, data=form)
        if upload_response.status_code >= 400:
            raise SeafileUploadError(f"Upload failed for {path}: HTTP {upload_response.status_code}")

    async def _mkdir_single(self, path: str) -> None:
        url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        response = await self._client.post(
            url,
            headers=self._headers,
            params={"p": path},
            data={"operation": "mkdir"},
        )
        if _is_already_exists_response(response):
            return
        _handle_response(response, context=f"Create directory {path}")

    async def _ensure_directory_exists(self, path: str) -> None:
        parent = os.path.dirname(path) or "/"
        name = os.path.basename(path)
        try:
            entries = await self.list_directory(parent)
            if any(entry.name == name and entry.type == "dir" for entry in entries):
                return
        except SeafileNotFoundError:
            pass
        await self._mkdir_single(path)

    async def create_directory(self, path: str) -> None:
        path = normalize_path(path)
        if path == "/":
            raise SeafileError("Cannot create root directory")

        parts = [part for part in path.split("/") if part]
        current = ""
        for part in parts:
            current = f"{current}/{part}"
            await self._ensure_directory_exists(current)

    async def delete_path(self, path: str) -> None:
        path = normalize_path(path)
        if path == "/":
            raise SeafileError("Cannot delete root directory")

        file_url = self._api_url(f"/api2/repos/{self.repo_id}/file/")
        file_response = await self._client.delete(file_url, headers=self._headers, params={"p": path})
        if file_response.status_code in (200, 204):
            return

        dir_url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        dir_response = await self._client.delete(dir_url, headers=self._headers, params={"p": path})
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

    async def _list_files_recursive(self, path: str) -> list[tuple[str, Dirent]]:
        path = normalize_path(path)
        url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        response = await self._client.get(
            url, headers=self._headers, params={"p": path, "recursive": "1"}
        )
        if response.status_code >= 400:
            raise _RecursiveListingUnsupported()
        data = _handle_response(response, context=f"Recursive list {path}")
        return _parse_recursive_file_entries(data, path)

    async def _walk_files_per_directory(
        self, path: str = "/"
    ) -> AsyncIterator[tuple[str, Dirent]]:
        path = normalize_path(path)
        entries = await self.list_directory(path)
        for entry in entries:
            full_path = path if path == "/" else f"{path}/{entry.name}"
            if entry.type == "dir":
                async for child in self._walk_files_per_directory(full_path):
                    yield child
            else:
                yield full_path, entry

    async def walk_files(self, path: str = "/") -> AsyncIterator[tuple[str, Dirent]]:
        """Yield (full_path, dirent) for every file in the library."""
        path = normalize_path(path)
        if self._recursive_listing_supported is not False:
            try:
                for item in await self._list_files_recursive(path):
                    yield item
                self._recursive_listing_supported = True
                return
            except _RecursiveListingUnsupported:
                self._recursive_listing_supported = False
                if not self._recursive_fallback_logged:
                    logger.warning(
                        "Seafile server does not support recursive directory listing; "
                        "falling back to per-directory walk"
                    )
                    self._recursive_fallback_logged = True

        async for item in self._walk_files_per_directory(path):
            yield item


class SyncSeafileClient:
    """Synchronous Seafile client for background indexing threads."""

    def __init__(self, base_url: str, token: str, repo_id: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.repo_id = repo_id
        self._headers = {
            "Authorization": f"Token {token}",
            "Accept": "application/json; charset=utf-8; indent=4",
        }
        self._timeout = timeout
        self._client = httpx.Client(timeout=self._timeout, follow_redirects=True)
        self._recursive_listing_supported: bool | None = None
        self._recursive_fallback_logged = False

    def _api_url(self, endpoint: str) -> str:
        return f"{self.base_url}{endpoint}"

    def close(self) -> None:
        self._client.close()

    def list_directory(self, path: str = "/") -> list[Dirent]:
        path = normalize_path(path)
        url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        response = self._client.get(url, headers=self._headers, params={"p": path})
        data = _handle_response(response, context=f"List directory {path}")
        return _parse_dirent_list(data, context=path)

    def read_file_bytes(self, path: str) -> bytes:
        path = normalize_path(path)
        url = self._api_url(f"/api2/repos/{self.repo_id}/file/")
        response = self._client.get(url, headers=self._headers, params={"p": path})
        download_url = _extract_download_url(response)
        content_response = self._client.get(download_url)
        if content_response.status_code >= 400:
            raise SeafileError(f"Download failed for {path}: HTTP {content_response.status_code}")
        return content_response.content

    def _list_files_recursive(self, path: str) -> list[tuple[str, Dirent]]:
        path = normalize_path(path)
        url = self._api_url(f"/api2/repos/{self.repo_id}/dir/")
        response = self._client.get(
            url, headers=self._headers, params={"p": path, "recursive": "1"}
        )
        if response.status_code >= 400:
            raise _RecursiveListingUnsupported()
        data = _handle_response(response, context=f"Recursive list {path}")
        return _parse_recursive_file_entries(data, path)

    def _walk_files_per_directory(self, path: str = "/") -> list[tuple[str, Dirent]]:
        path = normalize_path(path)
        results: list[tuple[str, Dirent]] = []
        entries = self.list_directory(path)
        for entry in entries:
            full_path = path if path == "/" else f"{path}/{entry.name}"
            if entry.type == "dir":
                results.extend(self._walk_files_per_directory(full_path))
            else:
                results.append((full_path, entry))
        return results

    def walk_files(self, path: str = "/") -> list[tuple[str, Dirent]]:
        path = normalize_path(path)
        if self._recursive_listing_supported is not False:
            try:
                files = self._list_files_recursive(path)
                self._recursive_listing_supported = True
                return files
            except _RecursiveListingUnsupported:
                self._recursive_listing_supported = False
                if not self._recursive_fallback_logged:
                    logger.warning(
                        "Seafile server does not support recursive directory listing; "
                        "falling back to per-directory walk"
                    )
                    self._recursive_fallback_logged = True

        return self._walk_files_per_directory(path)
