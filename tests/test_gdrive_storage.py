"""Google Drive storage with a fake Drive (httpx mock transport). No request
leaves this process."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from src.app import create_app

AUTH = {"Authorization": "Bearer secret-key"}


class FakeDrive:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.names: dict[str, str] = {}
        self.parents: dict[str, list] = {}
        self.folders: dict[str, str] = {}
        self.sessions: dict[str, dict] = {}
        self.token_requests = 0
        self.fail_uploads = False
        self.fail_downloads = False
        self.unauthorized_once = False
        self.counter = 0

    def _id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        query = parse_qs(url.query)
        if url.netloc == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["refresh_token"]
            assert form["refresh_token"] == ["refresh-token"]
            self.token_requests += 1
            return httpx.Response(200, json={"access_token": f"token-{self.token_requests}", "expires_in": 3600})
        if "upload_id" not in query:
            if self.unauthorized_once:
                self.unauthorized_once = False
                return httpx.Response(401, json={})
            assert request.headers["authorization"].startswith("Bearer token-")
        if url.path == "/drive/v3/files" and request.method == "GET":
            name = query["q"][0].split("'")[1]
            found = [{"id": folder_id} for folder_id, folder in self.folders.items() if folder == name]
            return httpx.Response(200, json={"files": found[:1]})
        if url.path == "/drive/v3/files" and request.method == "POST":
            body = json.loads(request.content)
            folder_id = self._id("folder")
            self.folders[folder_id] = body["name"]
            return httpx.Response(200, json={"id": folder_id})
        if url.path == "/upload/drive/v3/files" and request.method == "POST" and "upload_id" not in query:
            body = json.loads(request.content)
            session = self._id("session")
            self.sessions[session] = body
            return httpx.Response(
                200, headers={"Location": f"https://www.googleapis.com/upload/drive/v3/files?upload_id={session}"}
            )
        if url.path == "/upload/drive/v3/files" and request.method == "PUT":
            if self.fail_uploads:
                return httpx.Response(500, json={})
            metadata = self.sessions.pop(query["upload_id"][0])
            file_id = self._id("file")
            content = request.read()
            assert int(request.headers["content-length"]) == len(content)
            self.files[file_id] = content
            self.names[file_id] = metadata["name"]
            self.parents[file_id] = metadata["parents"]
            return httpx.Response(200, json={"id": file_id})
        if url.path.startswith("/drive/v3/files/") and request.method == "GET":
            file_id = url.path.rsplit("/", 1)[1]
            if self.fail_downloads:
                return httpx.Response(500, json={})
            if file_id not in self.files:
                return httpx.Response(404, json={})
            assert query["alt"] == ["media"]
            return httpx.Response(200, content=self.files[file_id])
        if url.path.startswith("/drive/v3/files/") and request.method == "DELETE":
            file_id = url.path.rsplit("/", 1)[1]
            return httpx.Response(204 if self.files.pop(file_id, None) is not None else 404)
        raise AssertionError(f"unexpected Drive request {request.method} {request.url}")


@pytest.fixture()
def drive_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("FSM_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("FSM_GDRIVE_CLIENT_ID", "client-id")
    monkeypatch.setenv("FSM_GDRIVE_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("FSM_GDRIVE_REFRESH_TOKEN", "refresh-token")
    monkeypatch.setenv("FSM_GDRIVE_FOLDER", "fsm-test")
    monkeypatch.setenv("FSM_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setenv("FSM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("FSM_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("FSM_APP_KEYS", json.dumps({"default": "secret-key"}))
    drive = FakeDrive()
    app = create_app(drive_http=httpx.Client(transport=httpx.MockTransport(drive.handler)))
    return TestClient(app), drive, app, tmp_path


def _local_files(tmp_path: Path) -> list:
    storage = tmp_path / "storage"
    return sorted(path for path in storage.rglob("*") if path.is_file()) if storage.exists() else []


def _upload(client, content: bytes, name: str = "photo.png", force: bool = False):
    return client.post(
        "/default/media",
        headers=AUTH,
        data={"album": "Album", "force": "true" if force else "false"},
        files={"file": (name, content, "image/png")},
    )


def test_drive_is_the_default_backend_and_keeps_no_file_on_disk(drive_setup):
    client, drive, app, tmp_path = drive_setup
    assert app.state.settings.storage_backend == "gdrive"
    assert "client-secret" not in repr(app.state.settings)

    first = _upload(client, b"image-bytes")
    assert first.status_code == 200
    item = first.json()["item"]
    assert list(drive.files.values()) == [b"image-bytes"]
    (file_id,) = drive.files
    assert drive.names[file_id] == Path(item["relative_path"]).name
    assert drive.parents[file_id] == [next(iter(drive.folders))]
    assert list(drive.folders.values()) == ["fsm-test"]
    assert _local_files(tmp_path) == []

    download = client.get(f"/default/media/{item['key']}", headers=AUTH)
    assert download.status_code == 200
    assert download.content == b"image-bytes"
    assert download.headers["content-type"] == "image/png"
    assert download.headers["etag"] == item["checksum_sha256"]
    assert download.headers["content-length"] == "11"
    assert download.headers["content-disposition"] == 'attachment; filename="photo.png"'

    # Identical content is not uploaded again; the blob is shared.
    second = _upload(client, b"image-bytes", name="copy.png")
    assert second.status_code == 200
    assert len(drive.files) == 1
    listed = client.get("/default/albums/album", headers=AUTH).json()["items"]
    assert len(listed) == 2

    # The Drive file stays while one item still uses it.
    assert client.delete(f"/default/media/{item['key']}", headers=AUTH).status_code == 200
    assert len(drive.files) == 1
    assert client.delete(f"/default/media/{second.json()['item']['key']}", headers=AUTH).status_code == 200
    assert drive.files == {}
    # One token serves every request until it expires.
    assert drive.token_requests == 1
    assert _local_files(tmp_path) == []


def test_forced_copy_gets_its_own_drive_file(drive_setup):
    client, drive, _, _ = drive_setup
    assert _upload(client, b"same").status_code == 200
    assert _upload(client, b"same", force=True).status_code == 200
    assert len(drive.files) == 2


def test_drive_failures_are_explicit_and_leave_nothing_behind(drive_setup):
    client, drive, _, tmp_path = drive_setup
    drive.fail_uploads = True
    failed = _upload(client, b"lost")
    assert failed.status_code == 502
    assert "File storage failed" in failed.json()["detail"]
    assert client.get("/default/albums/album", headers=AUTH).json()["items"] == []
    assert _local_files(tmp_path) == []

    drive.fail_uploads = False
    item = _upload(client, b"kept").json()["item"]
    drive.fail_downloads = True
    assert client.get(f"/default/media/{item['key']}", headers=AUTH).status_code == 502
    drive.fail_downloads = False
    drive.files.clear()
    missing = client.get(f"/default/media/{item['key']}", headers=AUTH)
    assert missing.status_code == 502
    assert "does not exist" in missing.json()["detail"]


def test_an_expired_token_is_refreshed_once(drive_setup):
    client, drive, _, _ = drive_setup
    item = _upload(client, b"data").json()["item"]
    drive.unauthorized_once = True
    assert client.get(f"/default/media/{item['key']}", headers=AUTH).content == b"data"
    assert drive.token_requests == 2


def test_a_failed_index_write_removes_the_uploaded_drive_file(drive_setup, monkeypatch):
    client, drive, _, _ = drive_setup
    import src.dal.local.storage_adapter as storage_adapter

    class FixedKey:
        hex = "fixed-key"

    monkeypatch.setattr(storage_adapter, "uuid4", lambda: FixedKey())
    assert _upload(client, b"first").status_code == 200
    # The same media key again: the index insert fails after the Drive upload.
    with pytest.raises(Exception, match="UNIQUE"):
        _upload(client, b"second")
    assert list(drive.files.values()) == [b"first"]


def test_a_concurrent_identical_upload_keeps_one_drive_file(drive_setup, monkeypatch):
    client, drive, app, _ = drive_setup
    assert _upload(client, b"same").status_code == 200
    # The dedup check misses the blob, as when another upload commits first.
    monkeypatch.setattr(app.state.storage_adapter, "_has_blob", lambda content_hash: False)
    assert _upload(client, b"same").status_code == 200
    assert list(drive.files.values()) == [b"same"]
    assert len(client.get("/default/albums/album", headers=AUTH).json()["items"]) == 2


def test_a_blob_deleted_after_the_check_is_uploaded(drive_setup, monkeypatch):
    client, drive, app, _ = drive_setup
    # The dedup check sees a blob that is gone before the index write.
    monkeypatch.setattr(app.state.storage_adapter, "_has_blob", lambda content_hash: True)
    item = _upload(client, b"fresh").json()["item"]
    assert list(drive.files.values()) == [b"fresh"]
    assert client.get(f"/default/media/{item['key']}", headers=AUTH).content == b"fresh"


def test_s3_objects_are_stored_in_drive(drive_setup):
    _, drive, app, tmp_path = drive_setup
    adapter = app.state.object_storage_adapter

    async def chunks(data: bytes):
        yield data

    async def scenario():
        first = adapter.put_object("default", "docs/a.txt", "text/plain", await adapter.spool(chunks(b"one")))
        assert list(drive.files.values()) == [b"one"]
        # Overwrite: the new bytes replace the old Drive file.
        adapter.put_object("default", "docs/a.txt", "text/plain", await adapter.spool(chunks(b"two")))
        assert list(drive.files.values()) == [b"two"]
        content = adapter.open_object(adapter.head_object("default", "docs/a.txt"))
        assert b"".join(content) == b"two"
        copy = await adapter.copy_object("default", "docs/a.txt", "docs/b.txt")
        assert copy.size_bytes == 3
        assert sorted(drive.files.values()) == [b"two", b"two"]
        assert adapter.delete_objects("default", ["docs/a.txt", "docs/b.txt"]) == ["docs/a.txt", "docs/b.txt"]
        assert drive.files == {}
        return first

    asyncio.run(scenario())
    assert _local_files(tmp_path) == []


def test_gdrive_backend_requires_all_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("FSM_STORAGE_BACKEND", "gdrive")
    monkeypatch.setenv("FSM_GDRIVE_CLIENT_ID", "client-id")
    monkeypatch.setenv("FSM_GDRIVE_CLIENT_SECRET", "")
    monkeypatch.setenv("FSM_GDRIVE_REFRESH_TOKEN", "refresh-token")
    from src.core.settings import load_settings

    with pytest.raises(ValueError, match="needs FSM_GDRIVE_CLIENT_ID"):
        load_settings()


def test_drive_request_urls_are_not_logged(drive_setup, caplog):
    client, _, _, _ = drive_setup
    with caplog.at_level("DEBUG"):
        caplog.clear()
        assert _upload(client, b"quiet").status_code == 200
    assert not any("upload_id" in record.getMessage() for record in caplog.records)
    assert not any(record.name.startswith("httpx") for record in caplog.records)
