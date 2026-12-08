from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple

from dotenv import load_dotenv

from src.core.utils.files import normalize_slug


@dataclass(frozen=True)
class S3Credential:
    secret_access_key: str
    app: str


@dataclass(frozen=True)
class GoogleDriveSettings:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    folder_name: str = "fsm"


STORAGE_BACKENDS = ("local", "gdrive")
RESERVED_APP = "s3"


@dataclass(frozen=True)
class Settings:
    project_name: str
    host: str
    port: int
    storage_root: Path
    data_root: Path
    runtime_root: Path
    app_keys: Dict[str, str]
    max_upload_bytes: int
    unlimited_uploads: bool
    allowed_mime_types: Tuple[str, ...]
    log_level: str
    s3_credentials: Dict[str, S3Credential]
    s3_region: str
    s3_max_expires_seconds: int
    # "gdrive" keeps every file in Google Drive; the SQLite index stays local.
    storage_backend: str = "local"
    gdrive: Optional[GoogleDriveSettings] = None


def _load_app_keys(raw_value: str) -> Dict[str, str]:
    if not raw_value:
        return {}

    parsed = json.loads(raw_value)
    if not isinstance(parsed, dict):
        raise ValueError("FSM_APP_KEYS must be a JSON object")

    app_keys: Dict[str, str] = {}
    for app_slug, api_key in parsed.items():
        if not isinstance(app_slug, str) or not isinstance(api_key, str):
            raise ValueError("FSM_APP_KEYS must map strings to strings")
        normalized_slug = app_slug.strip().lower()
        normalized_key = api_key.strip()
        if not normalized_slug or not normalized_key:
            raise ValueError("FSM_APP_KEYS cannot contain empty app slugs or keys")
        if normalized_slug == RESERVED_APP:
            # The Drive folder "s3" holds the S3 buckets (fsm#13).
            raise ValueError(f"FSM_APP_KEYS cannot use the reserved app slug {RESERVED_APP}")
        app_keys[normalized_slug] = normalized_key
    return app_keys


def _load_s3_credentials(raw_value: str) -> Dict[str, S3Credential]:
    if not raw_value:
        return {}

    parsed = json.loads(raw_value)
    if not isinstance(parsed, dict):
        raise ValueError("FSM_S3_CREDENTIALS must be a JSON object")

    credentials: Dict[str, S3Credential] = {}
    for access_key_id, entry in parsed.items():
        if not isinstance(access_key_id, str) or not isinstance(entry, dict):
            raise ValueError("FSM_S3_CREDENTIALS must map access key ids to objects")
        secret_access_key = entry.get("secret_access_key")
        app = entry.get("app")
        if not isinstance(secret_access_key, str) or not secret_access_key:
            raise ValueError("FSM_S3_CREDENTIALS entries require a non-empty secret_access_key")
        if not isinstance(app, str) or not app:
            raise ValueError("FSM_S3_CREDENTIALS entries require a non-empty app")
        credentials[access_key_id.strip()] = S3Credential(
            secret_access_key=secret_access_key.strip(),
            app=normalize_slug(app),
        )
    return credentials


def _load_storage() -> Tuple[str, Optional[GoogleDriveSettings]]:
    """Google Drive is the default backend when its three credentials are set."""
    values = [
        os.getenv(name, "").strip()
        for name in ("FSM_GDRIVE_CLIENT_ID", "FSM_GDRIVE_CLIENT_SECRET", "FSM_GDRIVE_REFRESH_TOKEN")
    ]
    configured = all(values)
    backend = os.getenv("FSM_STORAGE_BACKEND", "gdrive" if configured else "local").strip().lower()
    if backend not in STORAGE_BACKENDS:
        raise ValueError("FSM_STORAGE_BACKEND must be local or gdrive")
    if backend == "local":
        return backend, None
    if not configured:
        raise ValueError(
            "FSM_STORAGE_BACKEND=gdrive needs FSM_GDRIVE_CLIENT_ID, "
            "FSM_GDRIVE_CLIENT_SECRET and FSM_GDRIVE_REFRESH_TOKEN"
        )
    folder_name = normalize_slug(os.getenv("FSM_GDRIVE_FOLDER", "fsm"))
    return backend, GoogleDriveSettings(*values, folder_name=folder_name)


def load_settings() -> Settings:
    root_dir = Path(__file__).resolve().parents[2]
    load_dotenv(root_dir / ".env")

    storage_root = Path(os.getenv("FSM_STORAGE_ROOT", root_dir / "storage")).expanduser()
    data_root = Path(os.getenv("FSM_DATA_ROOT", root_dir / "src" / "dal" / "var")).expanduser()
    runtime_root = Path(os.getenv("FSM_RUNTIME_ROOT", root_dir / "runtime")).expanduser()
    allowed_mime_types_raw = os.getenv("FSM_ALLOWED_MIME_TYPES", "")
    storage_backend, gdrive = _load_storage()

    return Settings(
        project_name="FSM",
        host=os.getenv("FSM_HOST", "0.0.0.0"),
        port=int(os.getenv("FSM_PORT", "8484")),
        storage_root=storage_root,
        data_root=data_root,
        runtime_root=runtime_root,
        app_keys=_load_app_keys(os.getenv("FSM_APP_KEYS", "{}")),
        max_upload_bytes=int(os.getenv("FSM_MAX_UPLOAD_BYTES", str(100 * 1024 * 1024))),
        unlimited_uploads=os.getenv("FSM_UNLIMITED_UPLOADS", "false").strip().lower() == "true",
        allowed_mime_types=tuple(
            mime_type.strip()
            for mime_type in allowed_mime_types_raw.split(",")
            if mime_type.strip()
        ),
        log_level=os.getenv("FSM_LOG_LEVEL", "INFO"),
        s3_credentials=_load_s3_credentials(os.getenv("FSM_S3_CREDENTIALS", "{}")),
        s3_region=os.getenv("FSM_S3_REGION", "us-east-1"),
        s3_max_expires_seconds=int(os.getenv("FSM_S3_MAX_EXPIRES_SECONDS", str(7 * 24 * 3600))),
        storage_backend=storage_backend,
        gdrive=gdrive,
    )

