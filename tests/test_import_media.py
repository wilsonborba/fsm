"""fsm#12: import a local file under an existing media key."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from src.presentation.cli import import_media
from src.dal.local.storage_adapter import MediaKeyError

from tests.test_gdrive_storage import drive_setup  # noqa: F401  (fixture)

AUTH = {"Authorization": "Bearer secret-key"}
KEY = "876619c805064d9baa84ecfd9062973a"
OTHER_KEY = "fb338efdc2ba49cbbae130eb4c73e6e2"


def _file(tmp_path: Path, content: bytes = b"model-bytes", name: str = "model.tar.gz") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def test_import_keeps_the_key_and_serves_the_bytes(client, tmp_path):
    adapter = client.app.state.storage_adapter
    path = _file(tmp_path)

    item = import_media.import_file(
        adapter,
        app="default",
        album="model-releases",
        key=KEY,
        path=path,
        sha256=hashlib.sha256(b"model-bytes").hexdigest(),
    )

    assert item.key == KEY
    assert item.checksum_sha256 == hashlib.sha256(b"model-bytes").hexdigest()
    response = client.get(f"/default/media/{KEY}", headers=AUTH)
    assert response.status_code == 200
    assert response.content == b"model-bytes"
    album = client.get("/default/albums/model-releases", headers=AUTH).json()
    assert [entry["key"] for entry in album["items"]] == [KEY]


@pytest.mark.parametrize("bad", ["", "XYZ", KEY.upper(), KEY[:-1], KEY + "0", "../" + KEY[3:]])
def test_import_refuses_a_key_of_another_form(client, tmp_path, bad):
    adapter = client.app.state.storage_adapter
    with pytest.raises(MediaKeyError):
        import_media.import_file(adapter, app="default", album="a", key=bad, path=_file(tmp_path))
    assert adapter.list_items("default", "a") == []


def test_import_refuses_a_key_that_the_app_already_has(client, tmp_path):
    adapter = client.app.state.storage_adapter
    import_media.import_file(adapter, app="default", album="a", key=KEY, path=_file(tmp_path))

    with pytest.raises(MediaKeyError):
        import_media.import_file(
            adapter, app="default", album="b", key=KEY, path=_file(tmp_path, b"other", "other.bin")
        )
    assert client.get(f"/default/media/{KEY}", headers=AUTH).content == b"model-bytes"
    assert adapter.list_items("default", "b") == []


def test_another_app_can_have_the_same_key(client, tmp_path):
    adapter = client.app.state.storage_adapter
    import_media.import_file(adapter, app="default", album="a", key=KEY, path=_file(tmp_path))
    import_media.import_file(adapter, app="other", album="a", key=KEY, path=_file(tmp_path, b"x", "x.bin"))

    assert client.get(f"/other/media/{KEY}", headers={"Authorization": "Bearer other-key"}).content == b"x"


def test_import_refuses_a_file_with_another_checksum(client, tmp_path):
    adapter = client.app.state.storage_adapter
    with pytest.raises(ValueError):
        import_media.import_file(
            adapter, app="default", album="a", key=KEY, path=_file(tmp_path), sha256="0" * 64
        )
    assert adapter.get_item("default", KEY) is None


def test_import_on_drive_uploads_once_and_keeps_no_local_file(drive_setup):  # noqa: F811
    client, drive, app, tmp_path = drive_setup
    adapter = app.state.storage_adapter
    source = tmp_path / "source"
    source.mkdir()
    path = _file(source)

    import_media.import_file(adapter, app="default", album="model-releases", key=KEY, path=path)
    import_media.import_file(adapter, app="default", album="model-releases", key=OTHER_KEY, path=path)

    assert list(drive.files.values()) == [b"model-bytes"]
    storage = tmp_path / "storage"
    assert [p for p in storage.rglob("*") if p.is_file()] == []
    for key in (KEY, OTHER_KEY):
        response = client.get(f"/default/media/{key}", headers=AUTH)
        assert response.status_code == 200
        assert response.content == b"model-bytes"


def test_command_line_import(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FSM_STORAGE_BACKEND", "local")
    monkeypatch.setenv("FSM_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setenv("FSM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("FSM_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("FSM_APP_KEYS", json.dumps({"default": "secret-key"}))
    path = _file(tmp_path)
    args = ["--app", "default", "--album", "model-releases", "--key", KEY, "--file", str(path)]

    assert import_media.main(args) == 0
    out = capsys.readouterr().out
    assert f"default/{KEY}" in out
    assert "secret-key" not in out
    assert import_media.main(args) == 1
    assert import_media.main(["--app", "unknown", *args[2:]]) == 2
