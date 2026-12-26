# OfflineU: Self-Hosted Local Course Library & Progress Tracker

OfflineU turns a directory of offline course videos, audio, documents and quizzes into a navigable library. Courses are discovered automatically, each course and lesson has its own bookmarkable URL, and completion and playback position persist in SQLite.

## Quick start (Docker)

Clone the fork and put course folders under `./courses` (or change the source of the read-only mount in `docker-compose.yml`). Then:

```sh
docker compose up --build -d
```

Open <http://localhost:5000>. Add a new course folder and refresh the library to discover it; no container restart or manual path entry is required.

The image defaults to `/courses` for its course library and `/data` for writable progress. Compose mounts courses read-only and uses a separate named `offlineu-data` volume for progress. Do not mount `/data` inside `/courses` or remove the data volume when updating the app.

Docker runs Gunicorn (two workers with four threads each), while the direct Python command below uses Flask's development server for local development. The library is sorted by recently opened courses by default; search, progress filters and name/completion sorting are available without changing any stored progress.

## Quick start (local Python)

Python 3.10+ and the pinned dependencies are required; the Docker image and CI use Python 3.13. Install FFmpeg (including `ffprobe` and the H.264/AAC encoders) on the host for compatible video playback. Docker includes it automatically.

```sh
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python offlineu_core.py --courses-dir "$HOME/Courses" --data-dir ./data
```

Open <http://localhost:5000>.

| Configuration | Environment variable | Default (local) | Default (Docker image) |
| --- | --- | --- | --- |
| Course parent directory | `OFFLINEU_COURSES_DIR` | `./courses` | `/courses` |
| Writable progress directory | `OFFLINEU_DATA_DIR` | `./data` | `/data` |
| Writable compatible video cache | `OFFLINEU_MEDIA_CACHE_DIR` | `./data/media-cache` | `/data/media-cache` |
| Group matching transcripts | `OFFLINEU_GROUP_TRANSCRIPTS` | off | off |

CLI `--courses-dir` / `--data-dir` override the environment. Other options: `--host` (default `0.0.0.0`), `--port` (default `5000`) and `--debug`. This version replaces the old manually selected global course, `AUTO_LOAD_COURSE`, positional `course_path` argument and runtime template generation with a configured library and bundled templates.

## Course structure

```text
Courses/
├── Charisma University/
│   ├── Module 1/
│   │   ├── 01 - Intro.mp4
│   │   ├── 01 - Intro.vtt
│   │   └── 02 - Notes.txt
│   └── Module 2/
│       └── Day 1/
│           └── 01 - Exercise.pdf
└── Python Tutorial/
    └── 01 - Getting Started.mp4
```

Each immediate subdirectory of the configured parent is considered a course if it contains at least one supported lesson, including in its nested folders. Hidden files/directories, symlinks, empty folders and folders with only unsupported files are ignored. Modules and lessons are naturally sorted (e.g. 2 before 10).

The exact course folder name identifies the course and the course-relative filename (including extension) identifies the lesson. Moving the whole library to a different absolute path does not change identities, but renaming a course folder or moving/renaming individual lesson files **does** change their identities. Keep the SQLite volume when moving an existing library. Deleted files are excluded from completion totals and Continue links; their saved rows are retained if the files return.

- Video: `.mp4`, `.mkv`, `.avi`, `.mov`, `.webm`, `.m4v`, `.flv`, `.wmv`, `.ts`
- Audio: `.mp3`, `.wav`, `.m4a`, `.aac`, `.ogg`, `.flac`
- Documents: `.txt`, `.md`, `.html`, `.htm`, `.pdf`, `.docx`, `.doc`, `.rtf`
- Matching `.vtt` subtitle files are attached to video lessons.
- An unambiguous exact-stem `.txt` sibling (for example `01 - Intro.txt` next to `01 - Intro.mp4`) is shown as a collapsible transcript in the video or audio lesson. It remains a separate lesson by default to preserve existing completion totals. Set `OFFLINEU_GROUP_TRANSCRIPTS=1` to treat matching transcripts solely as attachments and exclude them from lesson counts. Existing transcript progress rows are retained; previously bookmarked transcript lessons redirect to the media/transcript view when grouping is enabled. Standalone notes, summaries and ambiguous matches remain separate lessons.
- Quizzes/exercises are identified by their filename.

## Compatible video playback

OfflineU automatically prepares a browser-friendly H.264/AAC MP4 for MPEG-TS, MKV, AVI, MOV, FLV and WMV lessons. MP4, M4V and WebM try native playback first, with automatic fallback on playback errors and a manual **Use compatible video** button. FFmpeg copies compatible streams without re-encoding where possible and transcodes incompatible ones when needed. The original course files are never modified.

The first request may take seconds for a simple container conversion or substantially longer if encoding is required. One conversion runs at a time across the server's workers. The player displays preparation status and offers a retry if conversion fails; the original video can always be downloaded. Once ready, the cached copy supports seeking, normal playback controls and the existing lesson's saved position and completion state.

Converted copies are stored on demand in `OFFLINEU_MEDIA_CACHE_DIR`, which defaults to `media-cache` inside the configured data directory. Changing a source file invalidates its cached copy. The cache has no automatic size limit or eviction, so monitor disk usage for large libraries. If desired, mount a separate writable storage directory at `/cache` and set `OFFLINEU_MEDIA_CACHE_DIR: /cache` in Compose. The cache contains only derived videos and temporary conversion files; it can be cleared with OfflineU stopped without affecting progress. Do not delete the whole data directory or its volume.

Browser support still depends on available H.264/AAC decoders, and corrupt or unusual media may fail to convert. Audio-only lessons use native browser playback. HTML course documents are isolated from OfflineU's origin; interactive pages that depend on unrestricted same-origin access may not work. Other documents may need to be opened or downloaded separately.

## Progress and routes

- `/` — discovered course library with progress summaries and Continue links.
- `/courses/<course-name>/` — course dashboard and lesson tree.
- `/courses/<course-name>/lesson/<relative-filename>` — direct lesson link, no global selection or session required.
- `/courses/<course-name>/files/<relative-filename>` — course-scoped file serving with byte ranges for media seeks.
- `POST /courses/<course-name>/api/compatible-video` — prepare or check a cached MP4 for the JSON `lesson_path`; accepts optional boolean `retry`.
- `/courses/<course-name>/compatible/<relative-filename>` — serve the finished MP4 with byte-range support.
- `POST /courses/<course-name>/api/progress` — JSON with `lesson_path` and either/both `completed` (boolean) and `progress_seconds` (nonnegative integer).
- `/health` — application health endpoint.

Playback is restored after media metadata loads, autosaved every 15 seconds during playback, and saved on pause, seek and page exit. Failed position saves are retried even when paused. Ordinary lesson navigation waits briefly for pending saves; closing a tab or losing connectivity is still best effort. Ending a media lesson completes it; completion can also be toggled manually without losing playback position. Opening a lesson does not reset its existing progress. Continue links lead to the last opened available lesson in that course.

Playback speed is remembered per browser, not in the progress database. The course dashboard shows completed lesson counts for each module and expands the module containing the last opened lesson. Start links lead to the first lesson of an untouched course.

SQLite persists completion and playback independently in `progress.sqlite3` under the data directory. On first discovery/opening of a course with an old `.offlineu_progress.json`, valid matching records are imported once. The original JSON is left untouched, and existing SQLite rows take precedence. Both legacy relative-filename and filename/title keys are recognized; if both exist, migration keeps known completion and uses the latest recorded position. The old application may already have overwritten some values; these cannot be recovered by migration.

This is a single shared library and progress profile, not a multi-user application. It has no built-in authentication. Even with Gunicorn, run it on a trusted network or behind your existing authentication/reverse proxy; do not expose its unauthenticated port to the public internet.

## Backup and restore progress

The administrative tool uses SQLite's online backup API to create a consistent snapshot while OfflineU is running. It streams the database to standard output, so the snapshot can be stored on the host (outside the Docker volume) and included in a regular backup such as Backrest. It does not expose a backup/restore HTTP endpoint.

From the homelab Compose directory:

```sh
mkdir -p backups
backup="backups/offlineu-progress-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
docker compose -f compose.yml exec -T offlineu python /app/progress_admin.py backup > "$backup.tmp" && mv "$backup.tmp" "$backup"
```

Only a successful command publishes the final backup filename. Copy it to an independent backup location; the course files themselves are not included. The database contains lesson names and study progress, so keep backups private.

To restore a trusted backup, stop the service first. The tool validates the SQLite snapshot and expected tables before modifying progress, then retains a timestamped pre-restore snapshot in `/data` if a database already exists. Restoration replaces all progress and legacy-import markers with those in the selected backup.

```sh
# Set this to the actual backup you want to restore.
backup=backups/offlineu-progress-YYYYMMDDTHHMMSSZ.sqlite3
docker compose -f compose.yml stop offlineu
docker compose -f compose.yml run --rm --no-deps -T offlineu \
  python /app/progress_admin.py restore --confirm-stopped < "$backup"
# Only restart after a successful restore.
docker compose -f compose.yml up -d offlineu
```

For a local Python deployment, use `python progress_admin.py backup --data-dir ./data > backup.sqlite3`, or stop the server and use `python progress_admin.py restore --data-dir ./data --confirm-stopped < backup.sqlite3`.

## Homelab deployment (existing port 5000)

`deploy/homelab.compose.yml` is a reference for the existing deployment at `/srv/homelab/compose/offlineu/compose.yml`. It keeps `/srv/storage/courses` mounted at `/courses:ro` and uses a writable named volume `offlineu-data:/data`. Keep any existing site-specific networks, labels, proxy settings and container name when editing your compose file.

Open a pull request and wait for the pinned-dependency tests and Docker/browser smoke checks to pass before merging. After merging/pushing the changes to the fork, wait for GitHub Actions to publish `ghcr.io/jarec22/offlineu:main` (make the package accessible to your homelab, or log in if private). Back up your current Compose configuration and tag the currently running image for rollback before changing it:

```sh
cd /srv/homelab/compose/offlineu
cp compose.yml compose.yml.bak
docker image tag "$(docker inspect offlineu --format '{{.Image}}')" offlineu:pre-course-library
# Merge the changes from deploy/homelab.compose.yml into compose.yml.
docker compose config
docker compose pull offlineu
docker compose up -d offlineu
docker compose ps offlineu
curl -f http://localhost:5000/health
```

If you prefer building locally, use `build: /path/to/your/OfflineU/checkout` instead of `image` and run `docker compose up -d --build offlineu`. When switching a previous local build to the GHCR image, remove the old `build:` entry so Compose does not rebuild the upstream image.

Check that both mounts have the expected permissions:

```sh
docker inspect offlineu --format '{{range .Mounts}}{{println .Destination .RW}}{{end}}'
# Expected: /courses false; /data true
```

Do not run `docker compose down -v` unless you intend to delete the progress volume. Back up `progress.sqlite3` with a SQLite-consistent backup or while the service is stopped.

Manually check the real library, open two different courses, play/seek a video, mark a lesson complete, and reopen it. To roll back, restore the backed-up Compose configuration (including its original networks and labels), set the service `image` to `offlineu:pre-course-library` and remove its `build` entry, then run `docker compose up -d --no-build offlineu`. Retain the new SQLite volume for a subsequent upgrade; the old app will not see SQLite progress.

## Tests

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

The regression suite exercises automatic discovery, course/file isolation, restart persistence, partial updates, legacy migration, paths and symlinks, range requests, a read-only course tree, real MPEG-TS remuxing and transcoding (requires FFmpeg), and browser playback JavaScript (requires Node.js). Both FFmpeg and Node.js are included in CI.

The disposable container smoke test creates synthetic courses, uses an isolated named volume, verifies Gunicorn and the exact installed dependency versions, checks range requests and mount permissions, and replaces the container to verify persistence and backup/restore. It uses a dynamically allocated localhost port and does not touch an existing deployment. With Docker, Python 3 and FFmpeg installed:

```sh
docker build -t offlineu:review .
bash tests/docker_smoke.sh offlineu:review
```

To include the real browser smoke test (native and compatible MPEG-TS playback, seek, resume, speed, transcript, search/filter, completion, course switching and mobile overflow), also install Node.js and Playwright. Use Chrome for its H.264/AAC support:

```sh
npm install --no-save --no-package-lock playwright@1.61.1
npx playwright install chrome
OFFLINEU_BROWSER_SMOKE=1 OFFLINEU_BROWSER_CHANNEL=chrome bash tests/docker_smoke.sh offlineu:review
```

GitHub Actions runs the pinned-dependency regression suite, builds the image, and runs both container and browser smoke checks before publishing that same image.

## License & original author

MIT License — see `LICENSE`. Originally built by [@WhiskeyCoder](https://github.com/WhiskeyCoder).
