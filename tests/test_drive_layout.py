"""fsm#13: Drive folders per app and album, one Drive file for identical
bytes, the index copy, chunked uploads and the layout command."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from src.dal.remote import google_drive
from src.dal.remote.drive_layout import media_location
from src.dal.remote.google_drive import DriveError, GoogleDriveClient
from src.presentation.cli import drive_layout

from tests.test_gdrive_storage import AUTH, OTHER, _upload, drive_setup  # noqa: F401  (fixture)


def _key(response) -> str:
    assert response.status_code == 200, response.text
    return response.json()["item"]["key"]


def test_identical_bytes_keep_one_file_in_the_folder_of_the_oldest_item(drive_setup):  # noqa: F811
    client, drive, _, _ = drive_setup
    first = _key(_upload(client, b"shared", app="default", album="Photos"))
    second = _key(_upload(client, b"shared", app="other", album="Scans", name="scan.png"))
    third = _key(_upload(client, b"shared", app="other", album="Later", name="later.png"))
    (file_id,) = drive.files
    assert drive.path(file_id) == f"fsm-test/default/photos/{first}.png"

    # A newer item goes away: the file stays where it is.
    assert client.delete(f"/other/media/{third}", headers=OTHER).status_code == 200
    assert drive.patches == 0
    assert drive.path(file_id) == f"fsm-test/default/photos/{first}.png"

    # The oldest item goes away: the file moves to the next oldest item.
    assert client.delete(f"/default/media/{first}", headers=AUTH).status_code == 200
    assert list(drive.files) == [file_id]
    assert drive.path(file_id) == f"fsm-test/other/scans/{second}.png"
    assert drive.properties[file_id] == {
        "fsm_sha256": drive.properties[file_id]["fsm_sha256"],
        "fsm_app": "other",
        "fsm_album": "scans",
        "fsm_key": second,
    }
    assert client.get(f"/other/media/{second}", headers=OTHER).content == b"shared"

    assert client.delete(f"/other/media/{second}", headers=OTHER).status_code == 200
    assert drive.files == {}


def test_a_failed_move_keeps_the_index_and_the_bytes(drive_setup, monkeypatch):  # noqa: F811
    client, drive, app, _ = drive_setup
    first = _key(_upload(client, b"shared"))
    second = _key(_upload(client, b"shared", app="other"))

    def broken(*args, **kwargs):
        raise DriveError("Google Drive move failed with HTTP 500")

    monkeypatch.setattr(app.state.storage_adapter.drive, "place", broken)
    assert client.delete(f"/default/media/{first}", headers=AUTH).status_code == 200
    assert client.get(f"/other/media/{second}", headers=OTHER).content == b"shared"


def test_s3_objects_go_to_the_bucket_folder(drive_setup):  # noqa: F811
    _, drive, app, _ = drive_setup
    adapter = app.state.object_storage_adapter

    async def chunks(data: bytes):
        yield data

    async def scenario():
        adapter.put_object("default", "workspace-1/docs/a.txt", "text/plain", await adapter.spool(chunks(b"one")))
        await adapter.copy_object("default", "workspace-1/docs/a.txt", "b.txt")

    asyncio.run(scenario())
    paths = drive.file_paths()
    assert sorted(paths) == ["fsm-test/s3/default/b.txt", "fsm-test/s3/default/workspace-1/docs/a.txt"]
    properties = drive.properties[paths["fsm-test/s3/default/workspace-1/docs/a.txt"]]
    assert properties["fsm_bucket"] == "default"
    assert properties["fsm_key"] == "workspace-1/docs/a.txt"


def test_a_stalled_chunk_continues_from_the_first_missing_byte(drive_setup, monkeypatch):  # noqa: F811
    client, drive, _, _ = drive_setup
    monkeypatch.setattr(google_drive, "CHUNK_BYTES", 4)
    content = b"0123456789abcdef-tail"
    drive.stalled_puts = 2
    key = _key(_upload(client, content))
    assert list(drive.files.values()) == [content]
    assert client.get(f"/default/media/{key}", headers=AUTH).content == content
    # Each stall costs one wait; the bytes that Drive kept are not sent again:
    # two stalled chunks keep 2 bytes each, then 17 bytes in 5 chunks.
    assert drive.sleeps == [2, 2]
    assert drive.chunk_puts == 2 + 5


def test_an_upload_gives_up_after_the_last_attempt(drive_setup):  # noqa: F811
    client, drive, _, _ = drive_setup
    drive.fail_uploads = True
    failed = _upload(client, b"lost")
    assert failed.status_code == 502
    assert drive.sleeps == [2, 4, 8, 16]
    assert drive.files == {}


def test_a_folder_deleted_in_drive_is_made_again(drive_setup):  # noqa: F811
    client, drive, _, _ = drive_setup
    _key(_upload(client, b"first"))
    album = next(folder for folder, name in drive.folders.items() if name == "album")
    drive.remove_folder(album)
    key = _key(_upload(client, b"second"))
    assert f"fsm-test/default/album/{key}.png" in drive.file_paths()


def test_a_new_client_uses_the_root_folder_and_not_a_subfolder_with_its_name(drive_setup, tmp_path):  # noqa: F811
    client, drive, app, _ = drive_setup
    # An album with the name of the root folder.
    _key(_upload(client, b"one", album="fsm-test"))
    fresh = GoogleDriveClient(app.state.settings.gdrive, http=app.state.storage_adapter.drive._http)
    source = tmp_path / "source.bin"
    source.write_bytes(b"two")
    file_id = fresh.upload(source, media_location("default", "x", "k", ".bin", "h"), "application/octet-stream")
    assert [folder for folder in drive.folders if drive.parents[folder] == ["root"]] == [fresh.folder_id()]
    assert drive.path(file_id) == "fsm-test/default/x/k.bin"


def test_the_index_copy_is_saved_only_after_a_change(drive_setup, tmp_path):  # noqa: F811
    client, drive, app, _ = drive_setup
    backup = app.state.index_backup
    key = _key(_upload(client, b"indexed"))
    assert backup.save() is True
    index_id = drive.file_paths()["fsm-test/_index/fsm.db"]
    copy = tmp_path / "copy.db"
    copy.write_bytes(drive.files[index_id])
    connection = sqlite3.connect(copy)
    assert connection.execute("SELECT key FROM media_items").fetchall() == [(key,)]
    connection.close()

    assert backup.save() is False
    _key(_upload(client, b"more"))
    assert backup.save() is True
    # The same Drive file gets the new content.
    assert drive.file_paths()["fsm-test/_index/fsm.db"] == index_id
    copy.write_bytes(drive.files[index_id])
    connection = sqlite3.connect(copy)
    assert connection.execute("SELECT COUNT(*) FROM media_items").fetchone() == (2,)
    connection.close()


def test_the_layout_command_moves_old_flat_files_once(drive_setup):  # noqa: F811
    client, drive, app, _ = drive_setup
    first = _key(_upload(client, b"one", album="Albums"))
    second = _key(_upload(client, b"one", app="other", album="Other"))
    third = _key(_upload(client, b"two", name="doc.pdf"))
    # The FSM v0.4 state: flat files named by hash, no properties.
    for file_id in list(drive.files):
        drive.put_in_root(file_id, f"hash-{file_id}.bin")
    stray = drive._id("file")
    drive.files[stray] = b"orphan"
    drive.put_in_root(stray, "orphan.bin")
    gone = _key(_upload(client, b"gone", album="Gone"))
    drive.files.pop(next(i for i, c in drive.files.items() if c == b"gone"))

    real = app.state.storage_adapter.drive
    entries = app.state.storage_adapter.drive_locations() + app.state.object_storage_adapter.drive_locations()
    before = {file_id: drive.path(file_id) for file_id in drive.files}

    assert drive_layout.apply_layout(real, entries, dry_run=True)[:2] == (2, 0)
    assert {file_id: drive.path(file_id) for file_id in drive.files} == before
    assert drive.patches == 0

    moved, in_place, missing = drive_layout.apply_layout(real, entries, dry_run=False)
    assert (moved, in_place, len(missing)) == (2, 0, 1)
    paths = drive.file_paths()
    assert drive.files[paths[f"fsm-test/default/albums/{first}.png"]] == b"one"
    assert f"fsm-test/default/album/{third}.pdf" in paths
    assert not any(path.startswith("fsm-test/other/") for path in paths)
    assert drive_layout.unindexed_root_files(real, {file_id for file_id, _ in entries}) == ["orphan.bin"]

    assert drive_layout.apply_layout(real, entries, dry_run=False)[:2] == (0, 2)
    for key, headers, app_slug in ((first, AUTH, "default"), (second, OTHER, "other"), (third, AUTH, "default")):
        assert client.get(f"/{app_slug}/media/{key}", headers=headers).status_code == 200
    assert gone


def test_the_app_slug_s3_is_reserved(tmp_path, monkeypatch):
    monkeypatch.setenv("FSM_APP_KEYS", json.dumps({"s3": "key"}))
    from src.core.settings import load_settings

    with pytest.raises(ValueError, match="reserved app slug s3"):
        load_settings()
