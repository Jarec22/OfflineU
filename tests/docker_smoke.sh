#!/usr/bin/env bash
# Disposable fixture, container and volume; never uses the live course library.
set -euo pipefail
image=${1:?Usage: bash tests/docker_smoke.sh IMAGE_TAG}
root=$(mktemp -d "${TMPDIR:-/tmp}/offlineu-smoke.XXXXXXXX")
suffix=$(basename "$root" | tr '[:upper:]' '[:lower:]' | tr '.' '-')
container="$suffix-container"
volume="$suffix-data"
cleanup() {
    if [[ $? != 0 ]]; then docker logs "$container" >&2 || true; fi
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker volume rm "$volume" >/dev/null 2>&1 || true
    rm -rf "$root"
}
trap cleanup EXIT

mkdir -p "$root/courses/Course A/Module 1/Day 1" "$root/courses/Course B/Module 1/Day 1"
lesson='Module 1/Day 1/01 - Intro.webm'
ffmpeg -nostdin -loglevel error -f lavfi -i testsrc2=size=160x90:rate=10 -t 40 \
    -c:v libvpx -pix_fmt yuv420p -an "$root/courses/Course A/$lesson"
cp "$root/courses/Course A/$lesson" "$root/courses/Course B/$lesson"
ffmpeg -nostdin -loglevel error -f lavfi -i testsrc2=size=160x90:rate=15 \
    -f lavfi -i sine=frequency=440:sample_rate=44100 -t 12 -c:v libx264 -pix_fmt yuv420p \
    -c:a aac -f mpegts "$root/courses/Course B/Module 1/Day 1/02 - Transport stream.ts"
printf 'Browser smoke transcript\n' > "$root/courses/Course A/Module 1/Day 1/01 - Intro.txt"
printf 'Browser smoke notes\n' > "$root/courses/Course A/Module 1/Day 1/02 - LongLessonNameForMobileLayoutXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX.txt"
docker volume create "$volume" >/dev/null

start() {
    docker run -d --name "$container" \
        --mount "type=bind,source=$root/courses,target=/courses,readonly" \
        --mount "type=volume,source=$volume,target=/data" \
        -e OFFLINEU_GROUP_TRANSCRIPTS=1 \
        -p 127.0.0.1::5000 "$image" >/dev/null
    export OFFLINEU_SMOKE_URL="http://$(docker port "$container" 5000/tcp)"
    export OFFLINEU_SMOKE_MOUNTS="$(docker inspect "$container" --format '{{json .Mounts}}')"
    python3 - <<'PY'
import json, os, time, urllib.request
mounts = {m['Destination']: m['RW'] for m in json.loads(os.environ['OFFLINEU_SMOKE_MOUNTS'])}
assert mounts['/courses'] is False and mounts['/data'] is True, mounts
url = os.environ['OFFLINEU_SMOKE_URL']
for attempt in range(60):
    try:
        with urllib.request.urlopen(url + '/health', timeout=2) as response:
            assert json.load(response)['status'] == 'healthy'
        break
    except OSError:
        time.sleep(0.5)
else:
    raise SystemExit('Container did not become healthy')
PY
}

start
test "$(docker inspect "$container" --format '{{.Path}}')" = gunicorn
docker exec "$container" python -c 'from importlib.metadata import version; from pathlib import Path; pins = [line.split("==") for line in Path("/app/requirements.txt").read_text().splitlines() if line.strip()]; assert all(version(name) == expected for name, expected in pins), pins'
if [[ ${OFFLINEU_BROWSER_SMOKE:-0} == 1 ]]; then
    node "$(dirname "$0")/browser_smoke.cjs"
fi
python3 - <<'PY'
import json, os, time, urllib.request
base = os.environ['OFFLINEU_SMOKE_URL']
lesson = 'Module 1/Day 1/02 - Transport stream.ts'
for _ in range(60):
    request = urllib.request.Request(base + '/courses/Course%20B/api/compatible-video',
        data=json.dumps({'lesson_path': lesson}).encode(), headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request) as response:
        data = json.load(response)
    if data['state'] == 'ready':
        break
    time.sleep(1)
else:
    raise SystemExit('Compatible TS video was not prepared')
with urllib.request.urlopen(urllib.request.Request(base + data['url'], headers={'Range': 'bytes=0-31'})) as response:
    assert response.status == 206 and response.headers.get_content_type() == 'video/mp4'
    assert b'ftyp' in response.read()
PY
python3 - <<'PY'
import json, os, urllib.request
from urllib.parse import quote
base = os.environ['OFFLINEU_SMOKE_URL']
course = base + '/courses/Course%20A'
lesson = 'Module 1/Day 1/01 - Intro.webm'
with urllib.request.urlopen(base) as response:
    page = response.read().decode()
    assert 'Course A' in page and 'Course B' in page
request = urllib.request.Request(course + '/files/' + quote(lesson), headers={'Range': 'bytes=0-31'})
with urllib.request.urlopen(request) as response:
    assert response.status == 206 and len(response.read()) == 32
request = urllib.request.Request(course + '/api/progress', data=json.dumps({
    'lesson_path': lesson, 'completed': True, 'progress_seconds': 17}).encode(),
    headers={'Content-Type': 'application/json'})
with urllib.request.urlopen(request) as response:
    assert json.load(response) == {'success': True, 'completed': True, 'progress_seconds': 17}
PY
# Exercise the same online backup command used by operators.
docker exec "$container" python /app/progress_admin.py backup > "$root/progress.sqlite3"
python3 - "$root/progress.sqlite3" <<'PY'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    assert db.execute('PRAGMA quick_check').fetchone() == ('ok',)
    assert db.execute('SELECT completed, progress_seconds FROM lesson_progress WHERE course_id = ? AND lesson_path = ?',
                      ('Course A', 'Module 1/Day 1/01 - Intro.webm')).fetchone() == (1, 17)
PY
# Replace the container, retaining only its named data volume and course files.
docker rm -f "$container" >/dev/null
start
python3 - <<'PY'
import os, urllib.request
from urllib.parse import quote
base = os.environ['OFFLINEU_SMOKE_URL']
lesson = '/lesson/' + quote('Module 1/Day 1/01 - Intro.webm')
with urllib.request.urlopen(base + '/courses/Course%20A' + lesson) as response:
    page = response.read().decode()
    assert 'const savedProgress = 17;' in page and 'let isCompleted = true;' in page
with urllib.request.urlopen(base + '/courses/Course%20B' + lesson) as response:
    page = response.read().decode()
    assert 'const savedProgress = 0;' in page and 'let isCompleted = false;' in page
PY
# Restore into the volume while the service is stopped, after changing the row.
python3 - <<'PY'
import json, os, urllib.request
request = urllib.request.Request(os.environ['OFFLINEU_SMOKE_URL'] + '/courses/Course%20A/api/progress',
    data=json.dumps({'lesson_path': 'Module 1/Day 1/01 - Intro.webm', 'progress_seconds': 3}).encode(),
    headers={'Content-Type': 'application/json'})
with urllib.request.urlopen(request) as response:
    assert json.load(response)['progress_seconds'] == 3
PY
docker rm -f "$container" >/dev/null
docker run --rm -i --mount "type=volume,source=$volume,target=/data" "$image" \
    python /app/progress_admin.py restore --confirm-stopped < "$root/progress.sqlite3"
start
python3 - <<'PY'
import os, urllib.request
from urllib.parse import quote
with urllib.request.urlopen(os.environ['OFFLINEU_SMOKE_URL'] + '/courses/Course%20A/lesson/' + quote('Module 1/Day 1/01 - Intro.webm')) as response:
    assert 'const savedProgress = 17;' in response.read().decode()
PY
test ! -e "$root/courses/Course A/.offlineu_progress.json"
test ! -e "$root/courses/Course B/.offlineu_progress.json"
echo 'Docker smoke passed: Gunicorn, health, discovery, compatible TS playback, range requests, mount permissions, per-course isolation, persistence, and backup/restore.'
