"""Imports one local file under an existing media key (fsm#12).

An app stores FSM keys in its own records. When the files of an old FSM host
move to this one, each file must keep its key, so that every stored reference
still finds it. The import uses the normal storage path: the Drive upload when
Drive is the backend, deduplication and the index.

Usage:
    python -m src.presentation.cli.import_media --app APP --album ALBUM --key KEY --file PATH
        [--filename NAME] [--content-type TYPE] [--sha256 HEX]

The output names the key, the size and the SHA-256. It never shows a secret.
"""

from __future__ import annotations

import argparse
import hashlib
import mimetypes
import sys
from pathlib import Path
from typing import Optional, Sequence

from fastapi import UploadFile
from starlette.datastructures import Headers

from src.core.settings import load_settings
from src.dal.local.storage_adapter import MediaKeyError, MediaStorageAdapter
from src.dal.remote.google_drive import DriveError, GoogleDriveClient
from src.domain.models.media_models import MediaItem


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def import_file(
    adapter: MediaStorageAdapter,
    *,
    app: str,
    album: str,
    key: str,
    path: Path,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    sha256: Optional[str] = None,
) -> MediaItem:
    """Stores ``path`` as ``key`` of ``app``. With ``sha256`` the file must have
    that checksum, else nothing is stored."""
    if not path.is_file():
        raise ValueError("The file does not exist")
    if sha256 is not None and _sha256(path) != sha256.lower():
        raise ValueError("The file does not have the expected SHA-256")
    name = filename or path.name
    media_type = content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
    with path.open("rb") as source:
        upload = UploadFile(file=source, filename=name, headers=Headers({"content-type": media_type}))
        return adapter.save_upload(app, album, upload, media_key=key)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Import one file under an existing FSM media key.")
    parser.add_argument("--app", required=True)
    parser.add_argument("--album", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--filename")
    parser.add_argument("--content-type")
    parser.add_argument("--sha256")
    args = parser.parse_args(argv)

    settings = load_settings()
    if args.app not in settings.app_keys:
        print("import failed: the app has no FSM credential", file=sys.stderr)
        return 2
    drive = GoogleDriveClient(settings.gdrive) if settings.gdrive else None
    adapter = MediaStorageAdapter(settings, drive)
    adapter.ensure_runtime_directories()
    try:
        item = import_file(
            adapter,
            app=args.app,
            album=args.album,
            key=args.key,
            path=args.file,
            filename=args.filename,
            content_type=args.content_type,
            sha256=args.sha256,
        )
    except (MediaKeyError, ValueError, DriveError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 1
    print(f"imported {item.app}/{item.key} album={item.album} size={item.size_bytes} sha256={item.checksum_sha256}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
