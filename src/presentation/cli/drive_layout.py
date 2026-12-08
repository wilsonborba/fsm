"""Puts every Drive file of the index at its layout location (fsm#13).

Media go to ``<app>/<album>/<key><ext>`` and S3 objects to
``s3/<bucket>/<key path>``, with their app properties. The command changes only
the place, the name and the properties of Drive files. It never changes the
index rows, and it deletes nothing. It also saves the index copy in
``_index/fsm.db``. Run it again at any time: a file that is in place is not
changed.

Usage:
    python -m src.presentation.cli.drive_layout [--dry-run]

The output shows counts and the names of Drive files in the root folder that
the index does not use. It never shows a secret.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional, Sequence, Tuple

from src.core.settings import load_settings
from src.dal.local.object_storage_adapter import ObjectStorageAdapter
from src.dal.local.storage_adapter import MediaStorageAdapter
from src.dal.remote.drive_layout import DriveLocation
from src.dal.remote.google_drive import FOLDER_MIME_TYPE, DriveError, DriveFileMissing, GoogleDriveClient
from src.dal.remote.index_backup import IndexBackup


def apply_layout(
    drive: GoogleDriveClient, entries: List[Tuple[str, DriveLocation]], dry_run: bool
) -> Tuple[int, int, List[str]]:
    """Returns the count of moved files, the count of files in place and the
    Drive IDs of the missing files."""
    moved = in_place = 0
    missing = []
    for file_id, location in entries:
        try:
            changed = drive.place(file_id, location, apply=not dry_run)
        except DriveFileMissing:
            missing.append(file_id)
            continue
        if changed:
            moved += 1
        else:
            in_place += 1
    return moved, in_place, missing


def unindexed_root_files(drive: GoogleDriveClient, indexed: set) -> List[str]:
    """Names of the files directly in the root folder that the index does not use."""
    return sorted(
        entry["name"]
        for entry in drive.children(drive.folder_id())
        if entry["mimeType"] != FOLDER_MIME_TYPE and entry["id"] not in indexed
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Put the FSM Drive files in the folder layout.")
    parser.add_argument("--dry-run", action="store_true", help="Only count the files that would move.")
    args = parser.parse_args(argv)

    settings = load_settings()
    if settings.gdrive is None:
        print("layout failed: the Google Drive backend is not configured", file=sys.stderr)
        return 2
    drive = GoogleDriveClient(settings.gdrive)
    media = MediaStorageAdapter(settings, drive)
    media.ensure_runtime_directories()
    objects = ObjectStorageAdapter(settings, drive)
    entries = media.drive_locations() + objects.drive_locations()
    try:
        moved, in_place, missing = apply_layout(drive, entries, args.dry_run)
        stray = unindexed_root_files(drive, {file_id for file_id, _ in entries})
        saved = False
        if not args.dry_run:
            saved = IndexBackup(media.db_path, settings.storage_root / "tmp", drive).save()
    except DriveError as exc:
        print(f"layout failed: {exc}", file=sys.stderr)
        return 1
    verb = "to move" if args.dry_run else "moved"
    print(f"files={len(entries)} {verb}={moved} in_place={in_place} missing={len(missing)}")
    for file_id in missing:
        print(f"missing drive file: {file_id}")
    for name in stray:
        print(f"unindexed root file: {name}")
    if not args.dry_run:
        print(f"index copy {'saved' if saved else 'unchanged'}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
