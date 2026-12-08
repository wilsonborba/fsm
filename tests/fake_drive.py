"""A fake Google Drive for the tests (httpx mock transport). No request leaves
this process. It keeps folders, files, app properties and resumable upload
sessions with chunks."""

from __future__ import annotations

import json
import re
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import httpx

FOLDER = "application/vnd.google-apps.folder"
_NAME = re.compile(r"name = '((?:[^'\\]|\\.)*)'")
_PARENT = re.compile(r"'((?:[^'\\]|\\.)*)' in parents")


def _unquote(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


class FakeDrive:
    def __init__(self) -> None:
        # File content by ID; the folders are in ``folders``.
        self.files: Dict[str, bytes] = {}
        self.names: Dict[str, str] = {}
        self.parents: Dict[str, List[str]] = {}
        self.properties: Dict[str, Dict[str, str]] = {}
        self.folders: Dict[str, str] = {}
        self.sessions: Dict[str, dict] = {}
        self.token_requests = 0
        self.patches = 0
        self.fail_uploads = False
        self.fail_downloads = False
        self.unauthorized_once = False
        # The next chunk PUTs that stall: Drive keeps half of the chunk, and
        # the client sees a write timeout.
        self.stalled_puts = 0
        self.chunk_puts = 0
        # The waits of the client between upload attempts (no real sleep).
        self.sleeps: List[float] = []
        self.counter = 0

    def _id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def path(self, item_id: str) -> str:
        """The folder path and name of a file or folder, like ``root/a/b.png``."""
        parts = []
        current: Optional[str] = item_id
        while current and current != "root":
            parts.append(self.names[current])
            parents = self.parents.get(current) or ["root"]
            current = parents[0]
        return "/".join(reversed(parts))

    def file_paths(self) -> Dict[str, str]:
        return {self.path(file_id): file_id for file_id in self.files}

    def put_in_root(self, file_id: str, name: str) -> None:
        """Puts a file directly in the FSM root folder without properties, as
        FSM v0.4 stored it."""
        root = next(folder for folder in self.folders if self.parents[folder] == ["root"])
        self.parents[file_id] = [root]
        self.names[file_id] = name
        self.properties[file_id] = {}

    def remove_folder(self, folder_id: str) -> None:
        del self.folders[folder_id]

    def _query(self, q: str) -> List[dict]:
        name = _NAME.search(q)
        parent = _unquote(_PARENT.search(q).group(1))
        wants_folder = "mimeType = " in q
        wants_file = "mimeType != " in q
        found = []
        for item_id in list(self.folders) + list(self.files):
            is_folder = item_id in self.folders
            if (wants_folder and not is_folder) or (wants_file and is_folder):
                continue
            if name and self.names[item_id] != _unquote(name.group(1)):
                continue
            if parent not in (self.parents.get(item_id) or []):
                continue
            found.append({"id": item_id, "name": self.names[item_id], "mimeType": FOLDER if is_folder else "x"})
        return found

    def _chunk(self, request: httpx.Request, session_id: str) -> httpx.Response:
        session = self.sessions[session_id]
        content = request.read()
        assert int(request.headers["content-length"]) == len(content)
        total = session["size"]
        content_range = request.headers["content-range"]
        if content_range == f"bytes */{total}":
            assert content == b""
        else:
            self.chunk_puts += 1
            start, end = map(int, content_range.split(" ")[1].split("/")[0].split("-"))
            assert start == len(session["received"]), "a chunk must start at the first missing byte"
            assert end - start + 1 == len(content)
            if self.stalled_puts:
                self.stalled_puts -= 1
                session["received"] += content[: len(content) // 2]
                raise httpx.WriteTimeout("stalled", request=request)
            if self.fail_uploads:
                return httpx.Response(503, json={})
            session["received"] += content
        if len(session["received"]) < total:
            received = len(session["received"])
            headers = {"Range": f"bytes=0-{received - 1}"} if received else {}
            return httpx.Response(308, headers=headers)
        del self.sessions[session_id]
        file_id = session.get("file_id") or self._id("file")
        self.files[file_id] = bytes(session["received"])
        if "file_id" not in session:
            metadata = session["metadata"]
            self.names[file_id] = metadata["name"]
            self.parents[file_id] = metadata["parents"]
            self.properties[file_id] = dict(metadata.get("appProperties") or {})
        return httpx.Response(200, json={"id": file_id})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        query = parse_qs(url.query)
        if url.netloc == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["refresh_token"]
            assert form["refresh_token"] == ["refresh-token"]
            self.token_requests += 1
            return httpx.Response(200, json={"access_token": f"token-{self.token_requests}", "expires_in": 3600})
        if "upload_id" in query:
            assert request.method == "PUT"
            return self._chunk(request, query["upload_id"][0])
        if self.unauthorized_once:
            self.unauthorized_once = False
            return httpx.Response(401, json={})
        assert request.headers["authorization"].startswith("Bearer token-")
        if url.path == "/drive/v3/files" and request.method == "GET":
            return httpx.Response(200, json={"files": self._query(query["q"][0])})
        if url.path == "/drive/v3/files" and request.method == "POST":
            body = json.loads(request.content)
            assert body["mimeType"] == FOLDER
            folder_id = self._id("folder")
            self.folders[folder_id] = body["name"]
            self.names[folder_id] = body["name"]
            self.parents[folder_id] = body.get("parents", ["root"])
            return httpx.Response(200, json={"id": folder_id})
        if url.path.startswith("/upload/drive/v3/files") and request.method in ("POST", "PATCH"):
            assert query["uploadType"] == ["resumable"]
            body = json.loads(request.content)
            session = {"metadata": body, "size": int(request.headers["x-upload-content-length"]), "received": bytearray()}
            if request.method == "PATCH":
                file_id = url.path.rsplit("/", 1)[1]
                if file_id not in self.files:
                    return httpx.Response(404, json={})
                session["file_id"] = file_id
            elif any(parent not in self.folders for parent in body["parents"]):
                return httpx.Response(404, json={})
            session_id = self._id("session")
            self.sessions[session_id] = session
            return httpx.Response(
                200, headers={"Location": f"https://www.googleapis.com/upload/drive/v3/files?upload_id={session_id}"}
            )
        if url.path.startswith("/drive/v3/files/"):
            file_id = url.path.rsplit("/", 1)[1]
            if request.method == "GET":
                if self.fail_downloads:
                    return httpx.Response(500, json={})
                if file_id not in self.files:
                    return httpx.Response(404, json={})
                if query.get("alt") == ["media"]:
                    return httpx.Response(200, content=self.files[file_id])
                metadata = {"name": self.names[file_id], "parents": self.parents[file_id]}
                if self.properties.get(file_id):
                    metadata["appProperties"] = self.properties[file_id]
                return httpx.Response(200, json=metadata)
            if request.method == "PATCH":
                if file_id not in self.files:
                    return httpx.Response(404, json={})
                self.patches += 1
                body = json.loads(request.content)
                if "addParents" in query:
                    removed = query.get("removeParents", [""])[0].split(",")
                    kept = [parent for parent in self.parents[file_id] if parent not in removed]
                    self.parents[file_id] = kept + [query["addParents"][0]]
                if "name" in body:
                    self.names[file_id] = body["name"]
                for key, value in body.get("appProperties", {}).items():
                    if value is None:
                        self.properties[file_id].pop(key, None)
                    else:
                        self.properties[file_id][key] = value
                return httpx.Response(200, json={"id": file_id})
            if request.method == "DELETE":
                return httpx.Response(204 if self.files.pop(file_id, None) is not None else 404)
        raise AssertionError(f"unexpected Drive request {request.method} {request.url}")
