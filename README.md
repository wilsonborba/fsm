# FSM

FSM is a private LAN-first media storage service built for low-resource self-hosted environments.
It exposes a small HTTP API for backend applications that need to upload, read, list and delete image media without depending on external object storage providers.

## Highlights

- Python + FastAPI, no containers.
- Content-addressable local storage (SQLite index) with automatic cross-app deduplication by SHA-256; opt out per upload with `force`.
- Static API key authentication per consumer application.
- Minimal S3-compatible API (path-style, SigV4) alongside the media API, for apps that already speak `boto3`/`django-storages`.
- `systemd`-managed deployment through a single `scripts/install.sh` script.
- Safe default behavior for private network usage.

## Project structure

```text
src/
├── core/
├── dal/local/
├── dal/var/        # gitignored: sqlite index (fsm.db)
├── domain/models/
├── domain/services/
├── presentation/routes/
├── presentation/cli/   # import_media, drive_layout
├── app.py
└── main.py
tests/
```

## Requirements

- Linux with `python3` available.
- `systemd` for service management.
- `sudo` access for service installation.
- Optional: `ufw` for firewall rules.

## Quick start

```bash
git clone <your-repo-url>
cd fsm
./scripts/install.sh
```

The install script:

- creates `.venv`
- installs Python dependencies
- generates `.env` if absent
- installs `fsm-application.service`
- enables and starts the service
- optionally configures `ufw` LAN rules when `ufw` is installed and active

## Configuration

Only secrets and environment-specific private values live in `.env`.

Example:

```env
FSM_HOST=0.0.0.0
FSM_PORT=8484
FSM_APP_KEYS={"default":"replace-me"}
```

Main non-secret defaults live in `src/core/settings.py`.

### Google Drive storage

FSM can keep every file in Google Drive. The API does not change for the
consumer apps. Set these values in `.env`:

```env
FSM_GDRIVE_CLIENT_ID=...
FSM_GDRIVE_CLIENT_SECRET=...
FSM_GDRIVE_REFRESH_TOKEN=...
# Optional: Drive folder for the files (default fsm).
FSM_GDRIVE_FOLDER=fsm
# Optional: local or gdrive. The default is gdrive when the three
# credentials are set, and local otherwise.
FSM_STORAGE_BACKEND=gdrive
```

- The OAuth scope is `https://www.googleapis.com/auth/drive.file`. FSM sees
  only the files that it creates, in the folder `FSM_GDRIVE_FOLDER`.
- Folder layout under `FSM_GDRIVE_FOLDER` (in the top level of My Drive):

  ```text
  <app>/<album>/<key><ext>   media
  s3/<bucket>/<key path>     S3 objects (the app slug s3 is reserved)
  _index/fsm.db              copy of the SQLite index
  ```

  Each file also has the Drive app properties `fsm_sha256`, `fsm_app`,
  `fsm_album` and `fsm_key` (S3 objects: `fsm_sha256`, `fsm_bucket`, `fsm_key`).
- Identical media bytes keep one Drive file, also across apps: the index maps
  the SHA-256 to one blob with a reference count. The file is in the folder of
  the oldest item that uses it. When that item is deleted and other items still
  use the file, FSM moves the file to the folder of the next oldest item.
- A background thread compares a snapshot of the index with the last copy once
  a minute, and uploads it to `_index/fsm.db` only when it changed. The service
  also saves the copy when it stops.
- Uploads go in chunks of 8 MiB in one resumable session. After a failed or
  stalled chunk, FSM asks Drive for the received bytes and continues from the
  first missing byte (5 attempts).
- The media routes and the S3 routes write, read and delete the file bytes in
  Drive. The SQLite index (`fsm.db`) stays local and keeps the Drive file ID of
  each file.
- An upload is written to a temporary file while the request arrives, and that
  file is deleted after the Drive upload. No file content stays on local disk.
- A Drive failure is an explicit error: HTTP 502 on the media routes and 503
  `ServiceUnavailable` on the S3 routes.
- FSM never logs request URLs or credentials.

## Application ownership

Give each file-owning application a distinct FSM namespace and server-side credential. The owning backend keeps the opaque FSM key with its application record. Clients use the owning application's route through the gateway for public and authenticated downloads. A consuming app can use that route without receiving the owner's FSM key or credential.

| Namespace | Owner and contents |
| --- | --- |
| `domain_api` | Asodya project covers, diagrams and documents, grouped in `project-<slug>` albums. |
| `wilson_borba_api` | Wilson Borba portfolio media, documents, diagrams and portfolio certificate PDFs. |
| `certifications`, `annotations`, `hippocampus`, `cortex` | Files managed by each respective backend. |
| `support` | Support attachments. The existing Support handler uses its dedicated credential and a `user-<id>` album derived from the authenticated user. |
| `api_for_apps` | Files owned directly by the gateway. |
| `plane` | Plane's S3-compatible objects and app-scoped SigV4 credential. |

An album groups files within one application. The backend enforces user, ticket or workspace permissions. Bundle static UI assets with the frontend when appropriate. Store editable or downloadable assets with the backend that owns the underlying record.

## API

Authentication uses `Authorization: Bearer <api-key>`.

- `POST /{app}/media`
  - multipart fields: `album`, `file`, `force` (optional, default `false`; forces an independent physical copy instead of deduplicating against identical content already stored)
- `GET /{app}/media/{key}`
- `GET /{app}/albums/{album}`
- `DELETE /{app}/media/{key}`
- `GET /stats`
- `GET /health`

### Upload example

```bash
curl -X POST "http://127.0.0.1:8484/default/media" \
  -H "Authorization: Bearer <api-key>" \
  -F "album=sample" \
  -F "file=@image.png"
```

## S3-compatible API

A separate, additive contract for apps that already talk to S3 via `boto3` (e.g. Django's `django-storages`). Bucket = app slug. Auth is AWS SigV4 (header, presigned query, and presigned POST policy), configured through `FSM_S3_CREDENTIALS` (access key id -> secret + app), independent from the `FSM_APP_KEYS` bearer tokens used by the media API.

Supported operations only — no ACLs, no bucket policies, no multipart upload:

- `PUT /{bucket}/{key}` — put object (also handles `x-amz-copy-source` for COPY)
- `GET /{bucket}/{key}` — get object (header-signed or presigned query)
- `HEAD /{bucket}/{key}` — object metadata
- `DELETE /{bucket}/{key}` — delete a single object
- `POST /{bucket}?delete` — batch delete (XML body)
- `POST /{bucket}` — presigned POST policy upload (browser direct upload)
- `GET /{bucket}?list-type=2` — `ListObjectsV2`, optionally with `prefix`

```python
import boto3
from botocore.config import Config

client = boto3.client(
    "s3",
    endpoint_url="http://127.0.0.1:8484",
    aws_access_key_id="<access-key-id>",
    aws_secret_access_key="<secret-access-key>",
    region_name="us-east-1",
    config=Config(signature_version="s3v4", s3={"addressing_style": "path", "payload_signing_enabled": False}),
)
client.put_object(Bucket="default", Key="avatars/user-1.png", Body=b"...", ContentType="image/png")
```

Uploads via `upload_fileobj`/`TransferManager` must keep `multipart_threshold` above the configured upload cap (`FSM_MAX_UPLOAD_BYTES`) — multipart upload is not implemented.

## Service operations

```bash
sudo systemctl status fsm-application
sudo systemctl restart fsm-application
journalctl -u fsm-application -f
```

### Import a file under its existing key

An application keeps FSM keys in its own records. To move a file from another FSM host, import it under the same key, so that every stored reference still finds it:

```bash
.venv/bin/python -m src.presentation.cli.import_media --app annotations --album model-releases \
  --key <32 hex characters> --file <path> --sha256 <expected sha256>
```

The import uses the normal storage path (Google Drive, deduplication and the index). It refuses a key of another form, a key that the application already has, and a file with another SHA-256.

### Put the Drive files in the folder layout

Files stored before v0.5.0 are flat in the root folder. This command moves each indexed Drive file to its layout folder, gives it its layout name and app properties, and saves the index copy. It changes no index row and deletes nothing. A file that is already in place is not changed, so the command can run again at any time (for example after a failed move of a shared file).

```bash
.venv/bin/python -m src.presentation.cli.drive_layout --dry-run
.venv/bin/python -m src.presentation.cli.drive_layout
```

The output shows the counts and the names of the root files that the index does not use. Those files are not deleted.

## Uninstall

```bash
./scripts/uninstall.sh
```

Use `./scripts/uninstall.sh --purge-data` to also remove generated storage/runtime data.


### Download response ownership

A media GET owns its upstream response from opening until completion or recipient
disconnect, including a recipient that stops before the first byte.
The existing authenticated album listing returns indexed integrity metadata without
opening Drive bytes; indexed existence does not guarantee remote byte availability.
No HEAD or Range support is implied. Consumers retain bounded retrieval/fallback,
and release delivery still requires a full download checksum.
