## 0.5.1

- Explicitly close opened Drive download responses on completion, failed send or recipient disconnect, including before the first body byte. This prevents deferred generator cleanup from reentering the HTTP connection pool lock. Preserve existing storage, app ownership and byte-verification contracts.

# Changelog

## v0.5.0 - 2026-12-08

### Features

- Keep each Drive file in a folder per app and album (`<app>/<album>/<key><ext>`), and S3 objects in `s3/<bucket>/<key path>`. Each file has the app properties `fsm_sha256`, `fsm_app`, `fsm_album` and `fsm_key` (S3: `fsm_bucket` and `fsm_key`).
- Keep one Drive file for identical media bytes. The file is in the folder of the oldest item that uses it, and moves to the next oldest item when that item is deleted.
- Save a copy of the SQLite index in `_index/fsm.db` after changes (checked once a minute) and when the service stops.
- Upload to Drive in 8 MiB chunks. After a failed or stalled chunk, continue from the first byte that Drive does not have.
- Add `python -m src.presentation.cli.drive_layout` to move the files of earlier versions into the layout. It changes no index row and deletes nothing.

### Changes

- The import command is now `python -m src.presentation.cli.import_media`.
- The app slug `s3` is reserved for the Drive folder of the S3 buckets.

## v0.4.1 - 2026-12-08

### Features

- Import one local file under an existing media key (`python -m src.import_media`), so that a file moved from another FSM host keeps the key that the applications store. The import refuses a key of another form, a key that the application already has, and a file with another SHA-256.

## v0.4.0 - 2026-12-08

### Features

- Keep media and S3 file bytes in Google Drive (OAuth scope `drive.file`). The API for the consumer apps does not change. The SQLite index stays local and keeps the Drive file ID of each file.
- Use Google Drive by default when the three Drive credentials are set. `FSM_STORAGE_BACKEND=local` keeps the local disk backend.
- Return an explicit error when Drive fails: HTTP 502 on the media routes and 503 `ServiceUnavailable` on the S3 routes.

### Documentation

- Record the FSM namespace and credential of each file-owning application.

## v0.3.1 - 2026-10-31

### Bug Fixes

- Normalize repo layout for scripts and sqlite index

- Stream object transfers instead of loading full files into RAM

### Chores

- Ignore sqlite wal files and env backups

### merge

- Integrate fix/8-repo-layout into feature/main

- Integrate feature/main into development

- Integrate fix/9-s3-streaming into feature/main

- Integrate feature/main into development
