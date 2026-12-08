"""Google Drive storage for FSM file bytes.

The OAuth scope is ``drive.file``: FSM sees only the files that it creates.
All files go into one folder (``FSM_GDRIVE_FOLDER``). Secrets and tokens are
never logged or put in error messages.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Iterator, Optional

import httpx

from src.core.settings import GoogleDriveSettings
from src.core.utils.files import STREAM_BLOCK_BYTES

TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"


class DriveError(Exception):
    """Google Drive did not complete an operation. The message has no secret."""


class DriveFileMissing(DriveError):
    """The Drive file of an index entry does not exist."""


def _file_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as source:
        while chunk := source.read(STREAM_BLOCK_BYTES):
            yield chunk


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

    def folder_id(self) -> str:
        with self._lock:
            if self._folder_id:
                return self._folder_id
        name = self._settings.folder_name
        response = self._send(
            "GET",
            FILES_URL,
            params={
                "q": f"name = '{name}' and mimeType = '{FOLDER_MIME_TYPE}' and trashed = false",
                "spaces": "drive",
                "fields": "files(id)",
                "pageSize": "1",
            },
        )
        if response.status_code != 200:
            raise DriveError(f"Google Drive folder lookup failed with HTTP {response.status_code}")
        files = response.json().get("files", [])
        if files:
            folder_id = files[0]["id"]
        else:
            response = self._send(
                "POST",
                FILES_URL,
                params={"fields": "id"},
                json={"name": name, "mimeType": FOLDER_MIME_TYPE},
            )
            if response.status_code != 200:
                raise DriveError(f"Google Drive folder creation failed with HTTP {response.status_code}")
            folder_id = response.json()["id"]
        with self._lock:
            self._folder_id = folder_id
        return folder_id

    def upload(self, source: Path, name: str, content_type: str) -> str:
        """Uploads ``source`` with a resumable session and returns the file ID."""
        size = source.stat().st_size
        response = self._send(
            "POST",
            UPLOAD_URL,
            params={"uploadType": "resumable", "fields": "id"},
            headers={
                "X-Upload-Content-Type": content_type,
                "X-Upload-Content-Length": str(size),
            },
            json={"name": name, "parents": [self.folder_id()]},
        )
        if response.status_code != 200 or "location" not in response.headers:
            raise DriveError(f"Google Drive upload start failed with HTTP {response.status_code}")
        session_url = response.headers["location"]
        try:
            response = self._http.put(
                session_url,
                content=_file_chunks(source),
                headers={"Content-Type": content_type, "Content-Length": str(size)},
            )
        except httpx.HTTPError as exc:
            raise DriveError(f"Google Drive upload failed: {type(exc).__name__}") from None
        if response.status_code not in (200, 201):
            raise DriveError(f"Google Drive upload failed with HTTP {response.status_code}")
        return response.json()["id"]

    def open_download(self, file_id: str) -> Iterator[bytes]:
        """Starts the download before it returns, so a missing file or a Drive
        failure is an error before any response byte is sent."""
        response = self._send("GET", f"{FILES_URL}/{file_id}", stream=True, params={"alt": "media"})
        if response.status_code != 200:
            response.close()
            if response.status_code == 404:
                raise DriveFileMissing("The Google Drive file of this item does not exist")
            raise DriveError(f"Google Drive download failed with HTTP {response.status_code}")

        def chunks() -> Iterator[bytes]:
            try:
                yield from response.iter_bytes(STREAM_BLOCK_BYTES)
            finally:
                response.close()

        return chunks()

    def read_to(self, file_id: str, destination: Path) -> None:
        with destination.open("wb") as target:
            for chunk in self.open_download(file_id):
                target.write(chunk)

    def delete(self, file_id: str) -> None:
        response = self._send("DELETE", f"{FILES_URL}/{file_id}")
        if response.status_code not in (200, 204, 404):
            raise DriveError(f"Google Drive delete failed with HTTP {response.status_code}")
