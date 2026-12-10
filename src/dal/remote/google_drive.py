"""Google Drive storage for FSM file bytes.

The OAuth scope is ``drive.file``: FSM sees only the files that it creates.
All files go under one root folder (``FSM_GDRIVE_FOLDER``), in the folders
that ``drive_layout`` gives. Secrets and tokens are never logged or put in
error messages.
"""

from __future__ import annotations

import threading
from contextlib import closing
import time
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple

import httpx

from src.core.settings import GoogleDriveSettings
from src.core.utils.files import STREAM_BLOCK_BYTES
from src.dal.remote.drive_layout import DriveLocation

TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"

# Drive needs upload chunks in multiples of 256 KiB; only the last chunk may
# be smaller.
CHUNK_BYTES = 32 * 256 * 1024
# A chunk that is not sent in this time is a stalled chunk. The upload then
# asks Drive for the received bytes and continues from there.
CHUNK_TIMEOUT = httpx.Timeout(30.0, read=120.0, write=60.0)
UPLOAD_ATTEMPTS = 5
_RETRY_STATUS = (408, 429, 500, 502, 503, 504)


class DriveError(Exception):
    """Google Drive did not complete an operation. The message has no secret."""


class DriveFileMissing(DriveError):
    """The Drive file of an index entry does not exist."""


def _quoted(value: str) -> str:
    """A string literal for a Drive search query."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _next_byte(range_header: Optional[str]) -> int:
    """The first byte that Drive does not have, from a ``Range: bytes=0-N``
    header. No header means that Drive has no byte."""
    if not range_header:
        return 0
    return int(range_header.rsplit("-", 1)[1]) + 1


class DownloadStream(Iterator[bytes]):
    """Owns the HTTP response even before the first byte is requested."""

    def __init__(self, response: httpx.Response):
        self._response = response
        self._chunks = iter(response.iter_bytes(STREAM_BLOCK_BYTES))
        self._closed = False

    def __iter__(self) -> "DownloadStream":
        return self

    def __next__(self) -> bytes:
        if self._closed:
            raise StopIteration
        try:
            return next(self._chunks)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._chunks.close()
        finally:
            self._response.close()


class GoogleDriveClient:
    def __init__(self, settings: GoogleDriveSettings, http: Optional[httpx.Client] = None):
        self._settings = settings
        self._http = http or httpx.Client(
            timeout=httpx.Timeout(30.0, read=300.0, write=300.0)
        )
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._folder_id: Optional[str] = None
        # Folder IDs by path under the root. The lock makes sure that two
        # requests do not make the same folder twice.
        self._folders: Dict[Tuple[str, ...], str] = {}
        self._folders_lock = threading.Lock()
        self._sleep = time.sleep

    def _access_token(self, refresh: bool = False) -> str:
        with self._lock:
            if not refresh and self._token and time.monotonic() < self._token_expires_at - 60:
                return self._token
            try:
                response = self._http.post(
                    TOKEN_URL,
                    data={
                        "client_id": self._settings.client_id,
                        "client_secret": self._settings.client_secret,
                        "refresh_token": self._settings.refresh_token,
                        "grant_type": "refresh_token",
                    },
                )
            except httpx.HTTPError as exc:
                raise DriveError(f"Google token request failed: {type(exc).__name__}") from None
            if response.status_code != 200:
                raise DriveError(f"Google token request failed with HTTP {response.status_code}")
            payload = response.json()
            self._token = payload["access_token"]
            self._token_expires_at = time.monotonic() + int(payload.get("expires_in", 3600))
            return self._token

    def _send(self, method: str, url: str, stream: bool = False, **kwargs) -> httpx.Response:
        """Sends one authorized request. A 401 refreshes the token and retries once."""
        headers = dict(kwargs.pop("headers", {}))
        for attempt in range(2):
            headers["Authorization"] = f"Bearer {self._access_token(refresh=attempt == 1)}"
            content = kwargs.get("content")
            try:
                request = self._http.build_request(method, url, headers=headers, **kwargs)
                response = self._http.send(request, stream=stream)
            except httpx.HTTPError as exc:
                raise DriveError(f"Google Drive request failed: {type(exc).__name__}") from None
            # A streamed body cannot be sent again, so only bodiless or byte
            # requests retry after a token refresh.
            if response.status_code != 401 or attempt == 1 or not (content is None or isinstance(content, bytes)):
                return response
            response.close()
        raise AssertionError("unreachable")

    def _find(self, name: str, parent: str, folder: bool) -> Optional[str]:
        kind = "=" if folder else "!="
        response = self._send(
            "GET",
            FILES_URL,
            params={
                "q": f"name = {_quoted(name)} and mimeType {kind} '{FOLDER_MIME_TYPE}'"
                f" and {_quoted(parent)} in parents and trashed = false",
                "spaces": "drive",
                "fields": "files(id)",
                "pageSize": "1",
            },
        )
        if response.status_code != 200:
            raise DriveError(f"Google Drive lookup failed with HTTP {response.status_code}")
        files = response.json().get("files", [])
        return files[0]["id"] if files else None

    def _make_folder(self, name: str, parent: Optional[str]) -> str:
        body = {"name": name, "mimeType": FOLDER_MIME_TYPE}
        if parent:
            body["parents"] = [parent]
        response = self._send("POST", FILES_URL, params={"fields": "id"}, json=body)
        if response.status_code != 200:
            raise DriveError(f"Google Drive folder creation failed with HTTP {response.status_code}")
        return response.json()["id"]

    def folder_id(self) -> str:
        """The FSM root folder, in the top level of My Drive."""
        with self._lock:
            if self._folder_id:
                return self._folder_id
        name = self._settings.folder_name
        folder_id = self._find(name, "root", folder=True) or self._make_folder(name, None)
        with self._lock:
            self._folder_id = folder_id
        return folder_id

    def folder(self, path: Tuple[str, ...]) -> str:
        """The folder at ``path`` under the root. A missing folder is made."""
        with self._folders_lock:
            parent = self.folder_id()
            for depth in range(1, len(path) + 1):
                cached = self._folders.get(path[:depth])
                if cached is None:
                    name = path[depth - 1]
                    cached = self._find(name, parent, folder=True) or self._make_folder(name, parent)
                    self._folders[path[:depth]] = cached
                parent = cached
            return parent

    def _forget_folders(self) -> None:
        with self._folders_lock:
            self._folders.clear()
        with self._lock:
            self._folder_id = None

    def find(self, location: DriveLocation) -> Optional[str]:
        """The ID of the file at ``location``, or None."""
        return self._find(location.name, self.folder(location.folders), folder=False)

    def upload(self, source: Path, location: DriveLocation, content_type: str) -> str:
        """Uploads ``source`` to a new file at ``location`` and returns its ID."""
        for attempt in range(2):
            metadata = {
                "name": location.name,
                "parents": [self.folder(location.folders)],
                "appProperties": location.properties,
            }
            try:
                return self._resumable("POST", UPLOAD_URL, metadata, source, content_type)
            except DriveFileMissing:
                # A cached folder was deleted in Drive: find or make it again.
                if attempt == 1:
                    raise
                self._forget_folders()
        raise AssertionError("unreachable")

    def replace(self, file_id: str, source: Path, content_type: str) -> None:
        """Replaces the content of an existing file."""
        self._resumable("PATCH", f"{UPLOAD_URL}/{file_id}", {}, source, content_type)

    def _resumable(self, method: str, url: str, metadata: dict, source: Path, content_type: str) -> str:
        size = source.stat().st_size
        response = self._send(
            method,
            url,
            params={"uploadType": "resumable", "fields": "id"},
            headers={
                "X-Upload-Content-Type": content_type,
                "X-Upload-Content-Length": str(size),
            },
            json=metadata,
        )
        if response.status_code == 404:
            raise DriveFileMissing("The Google Drive file or folder of this upload does not exist")
        if response.status_code != 200 or "location" not in response.headers:
            raise DriveError(f"Google Drive upload start failed with HTTP {response.status_code}")
        return self._send_chunks(response.headers["location"], source, size, content_type)

    def _send_chunks(self, session_url: str, source: Path, size: int, content_type: str) -> str:
        """Sends ``source`` in chunks. After a failed or stalled chunk, it asks
        Drive for the received bytes and continues from the first missing byte."""
        offset = 0
        failures = 0
        ask = False
        with source.open("rb") as file:
            while True:
                if ask:
                    body = b""
                    content_range = f"bytes */{size}"
                else:
                    file.seek(offset)
                    body = file.read(CHUNK_BYTES)
                    content_range = f"bytes {offset}-{offset + len(body) - 1}/{size}" if body else f"bytes */{size}"
                try:
                    response = self._http.put(
                        session_url,
                        content=body,
                        headers={"Content-Type": content_type, "Content-Range": content_range},
                        timeout=CHUNK_TIMEOUT,
                    )
                except httpx.HTTPError as exc:
                    problem = type(exc).__name__
                else:
                    if response.status_code in (200, 201):
                        return response.json()["id"]
                    if response.status_code == 308:
                        received = _next_byte(response.headers.get("range"))
                        advanced = received > offset
                        offset = received
                        if advanced or ask:
                            # Progress, or the answer to a status question.
                            failures = 0 if advanced else failures
                            ask = False
                            continue
                        problem = "no bytes received"
                    elif response.status_code in _RETRY_STATUS:
                        problem = f"HTTP {response.status_code}"
                    else:
                        raise DriveError(f"Google Drive upload failed with HTTP {response.status_code}")
                failures += 1
                if failures >= UPLOAD_ATTEMPTS:
                    raise DriveError(f"Google Drive upload failed: {problem}")
                self._sleep(min(2 ** failures, 30))
                ask = True

    def place(self, file_id: str, location: DriveLocation, apply: bool = True) -> bool:
        """Moves and renames the file to ``location`` and sets its properties.
        Returns False when the file is already there. With ``apply`` False it
        changes nothing, makes no folder, and only tells whether a change is
        needed."""
        response = self._send(
            "GET", f"{FILES_URL}/{file_id}", params={"fields": "name,parents,appProperties"}
        )
        if response.status_code == 404:
            raise DriveFileMissing("The Google Drive file of this item does not exist")
        if response.status_code != 200:
            raise DriveError(f"Google Drive lookup failed with HTTP {response.status_code}")
        current = response.json()
        target = self.folder(location.folders) if apply else self._existing_folder(location.folders)
        parents = current.get("parents", [])
        properties = current.get("appProperties", {})
        params = {"fields": "id"}
        body: dict = {}
        if parents != [target]:
            params["addParents"] = target
            old = [parent for parent in parents if parent != target]
            if old:
                params["removeParents"] = ",".join(old)
        if current.get("name") != location.name:
            body["name"] = location.name
        if properties != location.properties:
            # A property that the location does not have is removed (null).
            body["appProperties"] = {
                **{key: None for key in properties if key not in location.properties},
                **location.properties,
            }
        if len(params) == 1 and not body:
            return False
        if not apply:
            return True
        response = self._send("PATCH", f"{FILES_URL}/{file_id}", params=params, json=body)
        if response.status_code != 200:
            raise DriveError(f"Google Drive move failed with HTTP {response.status_code}")
        return True

    def _existing_folder(self, path: Tuple[str, ...]) -> Optional[str]:
        """The folder at ``path``, or None when it does not exist. Makes nothing."""
        parent = self.folder_id()
        for depth in range(1, len(path) + 1):
            found = self._folders.get(path[:depth]) or self._find(path[depth - 1], parent, folder=True)
            if found is None:
                return None
            parent = found
        return parent

    def children(self, folder_id: str) -> Iterator[dict]:
        """The files and folders directly in ``folder_id``: id, name, mimeType."""
        page_token = None
        while True:
            params = {
                "q": f"{_quoted(folder_id)} in parents and trashed = false",
                "spaces": "drive",
                "fields": "nextPageToken,files(id,name,mimeType)",
                "pageSize": "1000",
            }
            if page_token:
                params["pageToken"] = page_token
            response = self._send("GET", FILES_URL, params=params)
            if response.status_code != 200:
                raise DriveError(f"Google Drive listing failed with HTTP {response.status_code}")
            payload = response.json()
            yield from payload.get("files", [])
            page_token = payload.get("nextPageToken")
            if not page_token:
                return

    def open_download(self, file_id: str) -> Iterator[bytes]:
        """Starts the download before it returns, so a missing file or a Drive
        failure is an error before any response byte is sent."""
        response = self._send("GET", f"{FILES_URL}/{file_id}", stream=True, params={"alt": "media"})
        if response.status_code != 200:
            response.close()
            if response.status_code == 404:
                raise DriveFileMissing("The Google Drive file of this item does not exist")
            raise DriveError(f"Google Drive download failed with HTTP {response.status_code}")

        return DownloadStream(response)

    def read_to(self, file_id: str, destination: Path) -> None:
        with destination.open("wb") as target, closing(self.open_download(file_id)) as stream:
            for chunk in stream:
                target.write(chunk)

    def delete(self, file_id: str) -> None:
        response = self._send("DELETE", f"{FILES_URL}/{file_id}")
        if response.status_code not in (200, 204, 404):
            raise DriveError(f"Google Drive delete failed with HTTP {response.status_code}")
