from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import AsyncIterable, AsyncIterator, List, Optional, Tuple
from uuid import uuid4

from starlette.concurrency import iterate_in_threadpool

from src.core.settings import Settings
from src.core.utils.files import STREAM_BLOCK_BYTES
from src.dal.local.db import connect
from src.dal.local.storage_adapter import BlobContent, discard_drive_file, open_blob
from src.dal.remote.drive_layout import DriveLocation, object_location
from src.dal.remote.google_drive import GoogleDriveClient
from src.domain.models.object_models import ObjectItem, SpooledObject


class ObjectStorageAdapter:
    """Key-addressed storage: the caller picks the key, PUT overwrites. The
    bytes are in Google Drive when ``drive`` is set."""

    def __init__(self, settings: Settings, drive: Optional[GoogleDriveClient] = None):
        self.settings = settings
        self.storage_root = settings.storage_root
        self.data_root = settings.data_root
        self.db_path = self.data_root / "fsm.db"
        self.drive = drive

    def ensure_runtime_directories(self) -> None:
        self.storage_root.mkdir(parents=True, exist_ok=True)
        (self.storage_root / "objects").mkdir(parents=True, exist_ok=True)
        (self.storage_root / "tmp").mkdir(parents=True, exist_ok=True)

    def _connect(self):
        return connect(self.db_path)

    def _relative_path_for(self, app: str, key: str) -> Path:
        digest = hashlib.sha256(f"{app}:{key}".encode("utf-8")).hexdigest()
        suffix = Path(key).suffix.lower()
        return Path("objects") / app / digest[:2] / digest[2:4] / f"{digest}{suffix}"

    def _row_to_item(self, row) -> ObjectItem:
        return ObjectItem(
            app=row["app"],
            key=row["key"],
            content_type=row["content_type"],
            size_bytes=row["size_bytes"],
            checksum_sha256=row["content_hash"],
            relative_path=row["relative_path"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def spool(self, chunks: AsyncIterable[bytes]) -> SpooledObject:
        """Writes `chunks` to a temp file block by block, so that the object
        never sits in RAM. The temp file is removed on any failure, including
        a limit breach or a client disconnect."""
        temp_dir = self.storage_root / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        sha256 = hashlib.sha256()
        size_bytes = 0
        with NamedTemporaryFile("wb", delete=False, dir=str(temp_dir)) as destination:
            temp_path = Path(destination.name)
            try:
                async for chunk in chunks:
                    size_bytes += len(chunk)
                    if not self.settings.unlimited_uploads and size_bytes > self.settings.max_upload_bytes:
                        raise ValueError(
                            f"Upload exceeds configured limit of {self.settings.max_upload_bytes} bytes"
                        )
                    sha256.update(chunk)
                    destination.write(chunk)
            except BaseException:
                destination.close()
                temp_path.unlink(missing_ok=True)
                raise
        return SpooledObject(path=temp_path, size_bytes=size_bytes, checksum_sha256=sha256.hexdigest())

    def put_object(self, app: str, key: str, content_type: str, spooled: SpooledObject) -> ObjectItem:
        now = datetime.now(timezone.utc).isoformat()
        checksum = spooled.checksum_sha256
        size_bytes = spooled.size_bytes
        temp_path = spooled.path
        relative_path = self._relative_path_for(app, key)
        absolute_path = self.storage_root / relative_path

        # The Drive upload runs before the write transaction, so a slow upload
        # never holds the SQLite write lock.
        drive_file_id = None
        if self.drive is not None:
            try:
                drive_file_id = self.drive.upload(temp_path, object_location(app, key, checksum), content_type)
            finally:
                temp_path.unlink(missing_ok=True)
        else:
            absolute_path.parent.mkdir(parents=True, exist_ok=True)

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT relative_path, drive_file_id FROM objects WHERE app = ? AND key = ?", (app, key)
            ).fetchone()

            if drive_file_id is None:
                temp_path.replace(absolute_path)

            if existing is not None:
                connection.execute(
                    "UPDATE objects SET relative_path = ?, size_bytes = ?, content_type = ?,"
                    " content_hash = ?, updated_at = ?, drive_file_id = ? WHERE app = ? AND key = ?",
                    (str(relative_path), size_bytes, content_type, checksum, now, drive_file_id, app, key),
                )
            else:
                connection.execute(
                    "INSERT INTO objects (app, key, relative_path, size_bytes, content_type,"
                    " content_hash, created_at, updated_at, drive_file_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (app, key, str(relative_path), size_bytes, content_type, checksum, now, now, drive_file_id),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            temp_path.unlink(missing_ok=True)
            discard_drive_file(self.drive, drive_file_id)
            raise
        finally:
            connection.close()

        if existing is not None:
            if existing["drive_file_id"]:
                discard_drive_file(self.drive, existing["drive_file_id"])
            elif drive_file_id is not None or existing["relative_path"] != str(relative_path):
                (self.storage_root / existing["relative_path"]).unlink(missing_ok=True)

        return ObjectItem(
            app=app,
            key=key,
            content_type=content_type,
            size_bytes=size_bytes,
            checksum_sha256=checksum,
            relative_path=str(relative_path),
            created_at=now,
            updated_at=now,
        )

    def head_object(self, app: str, key: str) -> Optional[ObjectItem]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM objects WHERE app = ? AND key = ?", (app, key)
            ).fetchone()
        finally:
            connection.close()
        return self._row_to_item(row) if row else None

    def get_object(self, app: str, key: str) -> Optional[ObjectItem]:
        return self.head_object(app, key)

    def open_object(self, item: ObjectItem) -> BlobContent:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT drive_file_id FROM objects WHERE app = ? AND key = ?", (item.app, item.key)
            ).fetchone()
        finally:
            connection.close()
        return open_blob(self.drive, self.storage_root, item.relative_path, row["drive_file_id"] if row else None)

    def delete_object(self, app: str, key: str) -> bool:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT relative_path, drive_file_id FROM objects WHERE app = ? AND key = ?", (app, key)
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            connection.execute("DELETE FROM objects WHERE app = ? AND key = ?", (app, key))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        if row["drive_file_id"]:
            discard_drive_file(self.drive, row["drive_file_id"])
        else:
            (self.storage_root / row["relative_path"]).unlink(missing_ok=True)
        return True

    def drive_locations(self) -> List[Tuple[str, DriveLocation]]:
        """The Drive file ID and the layout location of every Drive object."""
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT app, key, content_hash, drive_file_id FROM objects"
                " WHERE drive_file_id IS NOT NULL ORDER BY app, key"
            ).fetchall()
        finally:
            connection.close()
        return [
            (row["drive_file_id"], object_location(row["app"], row["key"], row["content_hash"])) for row in rows
        ]

    def delete_objects(self, app: str, keys: List[str]) -> List[str]:
        return [key for key in keys if self.delete_object(app, key)]

    async def copy_object(self, app: str, source_key: str, dest_key: str) -> Optional[ObjectItem]:
        source = self.head_object(app, source_key)
        if source is None:
            return None
        content = self.open_object(source)
        chunks = self._file_chunks(content) if isinstance(content, Path) else iterate_in_threadpool(content)
        spooled = await self.spool(chunks)
        return self.put_object(app, dest_key, source.content_type, spooled)

    @staticmethod
    async def _file_chunks(path: Path) -> AsyncIterator[bytes]:
        with path.open("rb") as source:
            while chunk := source.read(STREAM_BLOCK_BYTES):
                yield chunk

    def list_objects(self, app: str, prefix: str = "") -> List[ObjectItem]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM objects WHERE app = ? AND key LIKE ? ESCAPE '\\' ORDER BY key ASC",
                (app, self._like_prefix(prefix)),
            ).fetchall()
        finally:
            connection.close()
        return [self._row_to_item(row) for row in rows]

    @staticmethod
    def _like_prefix(prefix: str) -> str:
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"{escaped}%"
