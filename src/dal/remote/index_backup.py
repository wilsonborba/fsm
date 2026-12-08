"""A copy of the SQLite index in Google Drive (``<root>/_index/fsm.db``).

The index is the only map from app, album and key to a Drive file. The copy
lets the owner restore it when the local disk is lost. A background thread
takes a consistent snapshot (SQLite backup API) every ``interval`` seconds and
uploads it only when its content changed. The service also saves a copy when
it stops.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional

from src.dal.remote.drive_layout import INDEX_CONTENT_TYPE, index_location
from src.dal.remote.google_drive import DriveError, GoogleDriveClient

logger = logging.getLogger(__name__)


class IndexBackup:
    def __init__(self, db_path: Path, temp_dir: Path, drive: GoogleDriveClient, interval: float = 60.0):
        self._db_path = db_path
        self._temp_dir = temp_dir
        self._drive = drive
        self._interval = interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._file_id: Optional[str] = None
        self._saved_digest: Optional[str] = None

    def save(self) -> bool:
        """Uploads a snapshot when its content differs from the last saved
        copy. Returns True when it uploaded."""
        with self._lock:
            self._temp_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("wb", delete=False, dir=str(self._temp_dir), suffix=".db") as handle:
                snapshot = Path(handle.name)
            try:
                source = sqlite3.connect(self._db_path, timeout=30)
                target = sqlite3.connect(snapshot)
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
                digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
                if digest == self._saved_digest:
                    return False
                location = index_location()
                if self._file_id is None:
                    self._file_id = self._drive.find(location)
                if self._file_id is None:
                    self._file_id = self._drive.upload(snapshot, location, INDEX_CONTENT_TYPE)
                else:
                    self._drive.replace(self._file_id, snapshot, INDEX_CONTENT_TYPE)
                self._saved_digest = digest
                return True
            finally:
                snapshot.unlink(missing_ok=True)

    def _save_quietly(self) -> None:
        try:
            self.save()
        except (DriveError, sqlite3.Error, OSError) as exc:
            # The next round tries again; the local index is not affected.
            self._file_id = None
            logger.warning("The index copy was not saved in Google Drive: %s", exc)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self._save_quietly()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="fsm-index-backup", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stops the thread and saves the last changes."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        self._save_quietly()
