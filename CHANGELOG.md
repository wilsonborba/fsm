# Changelog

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
