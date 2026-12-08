"""The place of each FSM file in Google Drive (fsm#13).

Under the FSM root folder:

- media: ``<app>/<album>/<key><ext>``
- S3 objects: ``s3/<bucket>/<key path>``
- the index copy: ``_index/fsm.db``

Each file also has app properties (``fsm_sha256``, ``fsm_app``, ``fsm_album``,
``fsm_key``; S3: ``fsm_bucket``, ``fsm_key``), so the owner of a file is known
without the index. Identical media bytes share one Drive file; it is in the
folder of the oldest item that uses it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

S3_FOLDER = "s3"
INDEX_FOLDER = "_index"
INDEX_NAME = "fsm.db"
INDEX_CONTENT_TYPE = "application/vnd.sqlite3"

# Drive limit for one app property: key plus value, in UTF-8 bytes.
_PROPERTY_BYTES = 124


@dataclass(frozen=True)
class DriveLocation:
    folders: Tuple[str, ...]
    name: str
    properties: Dict[str, str]


def _properties(**values: str) -> Dict[str, str]:
    """A value over the Drive limit is left out; the folder path still shows it."""
    properties = {}
    for name, value in values.items():
        key = f"fsm_{name}"
        if len(key.encode()) + len(value.encode()) <= _PROPERTY_BYTES:
            properties[key] = value
    return properties


def media_location(app: str, album: str, key: str, suffix: str, sha256: str) -> DriveLocation:
    return DriveLocation(
        folders=(app, album),
        name=f"{key}{suffix}",
        properties=_properties(sha256=sha256, app=app, album=album, key=key),
    )


def object_location(bucket: str, key: str, sha256: str) -> DriveLocation:
    """``key`` is a normalized object key: no empty, ``.`` or ``..`` segment."""
    *folders, name = key.split("/")
    return DriveLocation(
        folders=(S3_FOLDER, bucket, *folders),
        name=name,
        properties=_properties(sha256=sha256, bucket=bucket, key=key),
    )


def index_location() -> DriveLocation:
    return DriveLocation(folders=(INDEX_FOLDER,), name=INDEX_NAME, properties={})
