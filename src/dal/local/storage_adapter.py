from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, Iterator, List, Optional, Tuple, Union
from uuid import uuid4

from fastapi import UploadFile

from src.core.settings import Settings
from src.core.utils.files import normalize_slug
from src.dal.local.db import connect, initialize_schema
from src.dal.remote.drive_layout import DriveLocation, media_location
from src.dal.remote.google_drive import DriveError, GoogleDriveClient
from src.domain.models.media_models import MediaItem

logger = logging.getLogger(__name__)

# A local file path, or the bytes of a Google Drive file.
BlobContent = Union[Path, Iterator[bytes]]

# The form of the keys that FSM gives (``uuid4().hex``). An import keeps an
# existing key only when it has this form.
MEDIA_KEY = re.compile(r"[0-9a-f]{32}")


class MediaKeyError(ValueError):
    """An existing media key that cannot be used: a bad form, or a key that
    the app already has."""


def open_blob(
    drive: Optional[GoogleDriveClient], storage_root: Path, relative_path: str, drive_file_id: Optional[str]
) -> BlobContent:
    """The content of one stored blob: from Drive when the index has its Drive
    file ID, otherwise from the local storage root."""
    if drive_file_id:
        if drive is None:
            raise DriveError("This file is in Google Drive, but the Drive backend is not configured")
        return drive.open_download(drive_file_id)
    return storage_root / relative_path


def discard_drive_file(drive: Optional[GoogleDriveClient], drive_file_id: Optional[str]) -> None:
    """Removes a Drive file that the index does not use. A failure leaves an
    unused file in the FSM folder; it never changes the result of the request."""
    if drive is None or not drive_file_id:
        return
    try:
        drive.delete(drive_file_id)
    except DriveError as exc:
        logger.warning("Unused Google Drive file was not deleted: %s", exc)


# The item whose folder holds a shared Drive file: the oldest item of the blob.
_OWNER_ORDER = " ORDER BY media_items.created_at ASC, media_items.app ASC, media_items.key ASC"


class MediaStorageAdapter:
    """Media index in SQLite. The bytes are in Google Drive when ``drive`` is
    set, otherwise under ``storage_root``."""

    def __init__(self, settings: Settings, drive: Optional[GoogleDriveClient] = None):
        self.settings = settings
        self.storage_root = settings.storage_root
        self.data_root = settings.data_root
        self.db_path = self.data_root / "fsm.db"
        self.drive = drive

    def ensure_runtime_directories(self) -> None:
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.settings.runtime_root.mkdir(parents=True, exist_ok=True)
        (self.storage_root / "tmp").mkdir(parents=True, exist_ok=True)
        initialize_schema(self.db_path)

    def _connect(self):
        return connect(self.db_path)

    def _blob_relative_path(self, blob_id: str, suffix: str) -> Path:
        return Path("blobs") / blob_id[:2] / blob_id[2:4] / f"{blob_id}{suffix}"

    def _media_item_from_row(self, row) -> MediaItem:
        return MediaItem(
            key=row["key"],
            app=row["app"],
            album=row["album"],
            filename=row["filename"],
            content_type=row["content_type"],
            size_bytes=row["size_bytes"],
            relative_path=row["relative_path"],
            checksum_sha256=row["content_hash"],
            created_at=row["created_at"],
        )

    _MEDIA_ITEM_SELECT = (
        "SELECT media_items.key, media_items.app, media_items.album, media_items.filename,"
        " media_items.created_at, media_items.blob_id, blobs.content_type, blobs.size_bytes,"
        " blobs.relative_path, blobs.content_hash, blobs.drive_file_id"
        " FROM media_items JOIN blobs ON blobs.blob_id = media_items.blob_id"
    )

    def save_upload(
        self,
        app_slug: str,
        album: str,
        upload_file: UploadFile,
        force_duplicate: bool = False,
        media_key: Optional[str] = None,
    ) -> MediaItem:
        """Stores one upload. ``media_key`` keeps an existing key (an import
        of a file that an app already references); otherwise FSM makes one."""
        normalized_app = normalize_slug(app_slug)
        normalized_album = normalize_slug(album)
        if media_key is not None:
            if not MEDIA_KEY.fullmatch(media_key):
                raise MediaKeyError("The media key must be 32 lowercase hexadecimal characters")
            if self.get_item(normalized_app, media_key) is not None:
                raise MediaKeyError("The app already has this media key")
        now = datetime.now(timezone.utc)
        original_filename = upload_file.filename or "upload"
        suffix = Path(original_filename).suffix.lower()
        if not suffix:
            guessed_extension = mimetypes.guess_extension(upload_file.content_type or "") or ""
            suffix = guessed_extension.lower()

        content_type = upload_file.content_type or "application/octet-stream"
        media_key = media_key or uuid4().hex

        temp_dir = self.storage_root / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        sha256 = hashlib.sha256()
        total_size = 0
        upload_file.file.seek(0)
        with NamedTemporaryFile("wb", delete=False, dir=str(temp_dir)) as destination:
            temp_path = Path(destination.name)
            while True:
                chunk = upload_file.file.read(1024 * 1024)
                if not chunk:
                    break
                total_size += len(chunk)
                if not self.settings.unlimited_uploads and total_size > self.settings.max_upload_bytes:
                    destination.close()
                    temp_path.unlink(missing_ok=True)
                    raise ValueError(
                        f"Upload exceeds configured limit of {self.settings.max_upload_bytes} bytes"
                    )
                sha256.update(chunk)
                destination.write(chunk)

        content_hash = sha256.hexdigest()
        # A forced copy gets its own physical identity (content hash plus a
        # unique suffix) so it never shares refcount/lifecycle with an
        # existing blob of identical content, per explicit "force duplicate".
        blob_id = f"{content_hash}-{media_key}" if force_duplicate else content_hash
        relative_path = str(self._blob_relative_path(blob_id, suffix))
        upload = _PendingBlob(
            app=normalized_app,
            key=media_key,
            album=normalized_album,
            filename=original_filename,
            blob_id=blob_id,
            relative_path=relative_path,
            content_hash=content_hash,
            content_type=content_type,
            size_bytes=total_size,
            created_at=now.isoformat(),
            force_duplicate=force_duplicate,
            temp_path=temp_path,
        )
        try:
            # The Drive upload runs before the write transaction, so a slow
            # upload never holds the SQLite write lock. Content that the index
            # already has is not uploaded again.
            drive_file_id = None
            if self.drive is not None and (force_duplicate or not self._has_blob(content_hash)):
                drive_file_id = self._upload_to_drive(upload)
            item = self._index_upload(upload, drive_file_id)
            if item is None:
                # The identical blob was deleted after the check above.
                item = self._index_upload(upload, self._upload_to_drive(upload))
        finally:
            temp_path.unlink(missing_ok=True)
        return item

    def _has_blob(self, content_hash: str) -> bool:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT 1 FROM blobs WHERE content_hash = ? LIMIT 1", (content_hash,)
            ).fetchone()
        finally:
            connection.close()
        return row is not None

    def _upload_to_drive(self, upload: "_PendingBlob") -> str:
        location = media_location(
            upload.app, upload.album, upload.key, Path(upload.relative_path).suffix, upload.content_hash
        )
        return self.drive.upload(upload.temp_path, location, upload.content_type)

    @staticmethod
    def _owner_location(connection, blob_id: str) -> Optional[DriveLocation]:
        row = connection.execute(
            "SELECT media_items.app, media_items.album, media_items.key, blobs.relative_path,"
            " blobs.content_hash FROM media_items JOIN blobs ON blobs.blob_id = media_items.blob_id"
            f" WHERE media_items.blob_id = ?{_OWNER_ORDER} LIMIT 1",
            (blob_id,),
        ).fetchone()
        if row is None:
            return None
        return media_location(
            row["app"], row["album"], row["key"], Path(row["relative_path"]).suffix, row["content_hash"]
        )

    def drive_locations(self) -> List[Tuple[str, DriveLocation]]:
        """The Drive file ID and the layout location of every Drive blob."""
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT blob_id, drive_file_id FROM blobs WHERE drive_file_id IS NOT NULL ORDER BY blob_id"
            ).fetchall()
            pairs = [(row["drive_file_id"], self._owner_location(connection, row["blob_id"])) for row in rows]
        finally:
            connection.close()
        return [(file_id, location) for file_id, location in pairs if location is not None]

    def _index_upload(self, upload: "_PendingBlob", drive_file_id: Optional[str]) -> Optional[MediaItem]:
        """Writes the index rows. Returns None only when Drive is the backend,
        no identical blob exists any more and this upload has no Drive file."""
        unused_drive_file = None
        blob_id = upload.blob_id
        relative_path = upload.relative_path
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")

            existing_blob = None
            if not upload.force_duplicate:
                existing_blob = connection.execute(
                    "SELECT blob_id, relative_path FROM blobs WHERE content_hash = ?"
                    " ORDER BY created_at ASC LIMIT 1",
                    (upload.content_hash,),
                ).fetchone()

            if existing_blob is not None:
                blob_id = existing_blob["blob_id"]
                relative_path = existing_blob["relative_path"]
                # A concurrent identical upload stored the blob first.
                unused_drive_file = drive_file_id
                connection.execute(
                    "UPDATE blobs SET refcount = refcount + 1 WHERE blob_id = ?",
                    (blob_id,),
                )
            else:
                if self.drive is None:
                    absolute_path = self.storage_root / relative_path
                    absolute_path.parent.mkdir(parents=True, exist_ok=True)
                    upload.temp_path.replace(absolute_path)
                elif drive_file_id is None:
                    connection.rollback()
                    return None
                connection.execute(
                    "INSERT INTO blobs (blob_id, content_hash, relative_path, size_bytes,"
                    " content_type, refcount, created_at, drive_file_id) VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                    (
                        blob_id,
                        upload.content_hash,
                        relative_path,
                        upload.size_bytes,
                        upload.content_type,
                        upload.created_at,
                        drive_file_id,
                    ),
                )

            connection.execute(
                "INSERT INTO media_items (app, key, album, filename, blob_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (upload.app, upload.key, upload.album, upload.filename, blob_id, upload.created_at),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            discard_drive_file(self.drive, drive_file_id)
            raise
        finally:
            connection.close()

        discard_drive_file(self.drive, unused_drive_file)
        return MediaItem(
            key=upload.key,
            app=upload.app,
            album=upload.album,
            filename=upload.filename,
            content_type=upload.content_type,
            size_bytes=upload.size_bytes,
            relative_path=relative_path,
            checksum_sha256=upload.content_hash,
            created_at=upload.created_at,
        )

    def open_item(self, app_slug: str, media_key: str) -> Optional[Tuple[MediaItem, BlobContent]]:
        connection = self._connect()
        try:
            row = connection.execute(
                f"{self._MEDIA_ITEM_SELECT} WHERE media_items.app = ? AND media_items.key = ?",
                (normalize_slug(app_slug), media_key),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        item = self._media_item_from_row(row)
        return item, open_blob(self.drive, self.storage_root, item.relative_path, row["drive_file_id"])

    def get_item(self, app_slug: str, media_key: str) -> Optional[MediaItem]:
        connection = self._connect()
        try:
            row = connection.execute(
                f"{self._MEDIA_ITEM_SELECT} WHERE media_items.app = ? AND media_items.key = ?",
                (normalize_slug(app_slug), media_key),
            ).fetchone()
        finally:
            connection.close()
        return self._media_item_from_row(row) if row else None

    def list_items(self, app_slug: str, album: str) -> List[MediaItem]:
        normalized_album = normalize_slug(album)
        connection = self._connect()
        try:
            rows = connection.execute(
                f"{self._MEDIA_ITEM_SELECT} WHERE media_items.app = ? AND media_items.album = ?"
                " ORDER BY media_items.created_at DESC",
                (normalize_slug(app_slug), normalized_album),
            ).fetchall()
        finally:
            connection.close()
        return [self._media_item_from_row(row) for row in rows]

    def delete_item(self, app_slug: str, media_key: str) -> Optional[MediaItem]:
        normalized_app = normalize_slug(app_slug)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"{self._MEDIA_ITEM_SELECT} WHERE media_items.app = ? AND media_items.key = ?",
                (normalized_app, media_key),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None

            media_item = self._media_item_from_row(row)
            blob_id = row["blob_id"]
            owner_before = self._owner_location(connection, blob_id)
            connection.execute(
                "DELETE FROM media_items WHERE app = ? AND key = ?",
                (normalized_app, media_key),
            )
            blob_row = connection.execute(
                "UPDATE blobs SET refcount = refcount - 1 WHERE blob_id = ?"
                " RETURNING blob_id, refcount, drive_file_id",
                (blob_id,),
            ).fetchone()

            absolute_path = None
            drive_file_id = None
            # A shared Drive file in the folder of the deleted item moves to
            # the folder of the next oldest item.
            moved_file = None
            if blob_row is not None and blob_row["refcount"] <= 0:
                connection.execute("DELETE FROM blobs WHERE blob_id = ?", (blob_row["blob_id"],))
                drive_file_id = blob_row["drive_file_id"]
                if not drive_file_id:
                    absolute_path = self.storage_root / media_item.relative_path
            elif blob_row is not None and blob_row["drive_file_id"]:
                owner_after = self._owner_location(connection, blob_id)
                if owner_after is not None and owner_after != owner_before:
                    moved_file = (blob_row["drive_file_id"], owner_after)

            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        if absolute_path is not None:
            absolute_path.unlink(missing_ok=True)
            self._cleanup_empty_directories(absolute_path.parent)
        discard_drive_file(self.drive, drive_file_id)
        if moved_file is not None and self.drive is not None:
            try:
                self.drive.place(*moved_file)
            except DriveError as exc:
                # The index is correct; only the Drive folder is old. The
                # drive_layout command puts the file in place later.
                logger.warning("Shared Google Drive file was not moved: %s", exc)
        return media_item

    def compute_stats(self) -> Tuple[int, int, Optional[MediaItem], Dict[str, Dict[str, int]]]:
        connection = self._connect()
        try:
            total_row = connection.execute(
                f"SELECT COUNT(*) AS files, COALESCE(SUM(blobs.size_bytes), 0) AS bytes"
                f" FROM media_items JOIN blobs ON blobs.blob_id = media_items.blob_id"
            ).fetchone()
            by_app_rows = connection.execute(
                "SELECT media_items.app AS app, COUNT(*) AS files,"
                " COALESCE(SUM(blobs.size_bytes), 0) AS bytes"
                " FROM media_items JOIN blobs ON blobs.blob_id = media_items.blob_id"
                " GROUP BY media_items.app"
            ).fetchall()
            largest_row = connection.execute(
                f"{self._MEDIA_ITEM_SELECT} ORDER BY blobs.size_bytes DESC LIMIT 1"
            ).fetchone()
        finally:
            connection.close()

        total_files = total_row["files"]
        total_bytes = total_row["bytes"]
        by_app = {row["app"]: {"files": row["files"], "bytes": row["bytes"]} for row in by_app_rows}
        largest_item = self._media_item_from_row(largest_row) if largest_row else None
        return total_files, total_bytes, largest_item, by_app

    def _cleanup_empty_directories(self, start_path: Path) -> None:
        current_path = start_path
        while current_path != self.storage_root and current_path.exists():
            try:
                current_path.rmdir()
            except OSError:
                break
            current_path = current_path.parent


@dataclass(frozen=True)
class _PendingBlob:
    """One upload between the temporary file and the index rows."""

    app: str
    key: str
    album: str
    filename: str
    blob_id: str
    relative_path: str
    content_hash: str
    content_type: str
    size_bytes: int
    created_at: str
    force_duplicate: bool
    temp_path: Path
