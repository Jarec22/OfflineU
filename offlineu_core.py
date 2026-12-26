#!/usr/bin/env python3
"""OfflineU - self-hosted course library and progress tracker."""

import argparse
import json
import logging
import mimetypes
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, current_app, jsonify, redirect, render_template, request, send_file, url_for
from media_compat import MediaCache

VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.mov', '.webm', '.m4v', '.flv', '.wmv', '.ts'}
# These containers are not reliably playable by native desktop/mobile players.
PREFER_COMPATIBLE = {'.ts', '.mkv', '.avi', '.mov', '.flv', '.wmv'}
AUDIO_EXTENSIONS = {'.mp3', '.wav', '.m4a', '.aac', '.ogg', '.flac'}
TEXT_EXTENSIONS = {'.txt', '.md', '.html', '.htm', '.pdf', '.docx', '.doc', '.rtf'}
LESSON_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | TEXT_EXTENSIONS
QUIZ_INDICATORS = {'quiz', 'exam', 'test', 'assessment', 'exercise', 'assignment', 'homework'}
LOGGER = logging.getLogger(__name__)


@dataclass
class Lesson:
    title: str
    path: str  # canonical, course-relative POSIX path, including the extension
    lesson_type: str
    video_file: str | None = None
    audio_file: str | None = None
    subtitle_file: str | None = None
    transcript_file: str | None = None
    text_files: list[str] = field(default_factory=list)
    completed: bool = False
    last_accessed: str | None = None
    progress_seconds: int = 0


@dataclass
class DirectoryNode:
    name: str
    children: dict[str, 'DirectoryNode'] = field(default_factory=dict)
    lessons: list[Lesson] = field(default_factory=list)

    @property
    def has_content(self):
        return bool(self.children or self.lessons)

    @property
    def lesson_count(self):
        return len(self.lessons) + sum(child.lesson_count for child in self.children.values())

    @property
    def completed_count(self):
        return sum(lesson.completed for lesson in self.lessons) + sum(child.completed_count for child in self.children.values())


@dataclass
class Course:
    name: str  # exact folder name; also the stable course ID while the folder exists
    path: Path
    root_node: DirectoryNode
    last_accessed_path: str | None = None
    last_accessed_at: str | None = None

    @property
    def id(self):
        return self.name


def name_key(path):
    """Natural ordering for numbered modules/lessons, with a deterministic tie-breaker."""
    return ([int(part) if part.isdecimal() else part.casefold()
             for part in re.split(r'(\d+)', path.name)], path.name)


def visible_entry(path):
    return not path.name.startswith('.') and '\\' not in path.name and not path.is_symlink()


def transcript_pairs(files):
    """Only pair unambiguous exact-stem TXT/media siblings; never guess across folders."""
    media, texts = {}, {}
    for path in files:
        if path.suffix.lower() in VIDEO_EXTENSIONS | AUDIO_EXTENSIONS:
            media.setdefault(path.stem, []).append(path)
        elif path.suffix.lower() == '.txt':
            texts.setdefault(path.stem, []).append(path)
    return {paths[0]: texts[stem][0] for stem, paths in media.items()
            if len(paths) == 1 and len(texts.get(stem, [])) == 1}


class DynamicCourseParser:
    @staticmethod
    def scan_directory(course_path: Path, group_transcripts=False) -> Course:
        return Course(course_path.name, course_path,
                      DynamicCourseParser._build_directory_tree(course_path, course_path, group_transcripts))

    @staticmethod
    def _build_directory_tree(course_path: Path, current_path: Path, group_transcripts=False) -> DirectoryNode:
        node = DirectoryNode(current_path.name if current_path != course_path else 'Course Root')
        try:
            items = [item for item in sorted(current_path.iterdir(), key=name_key) if visible_entry(item)]
            pairs = transcript_pairs(item for item in items if item.is_file())
            grouped = set(pairs.values()) if group_transcripts else set()
            for item in items:
                if item.is_dir():
                    child = DynamicCourseParser._build_directory_tree(course_path, item, group_transcripts)
                    if child.has_content:
                        node.children[child.name] = child
                elif item.is_file() and item.suffix.lower() in LESSON_EXTENSIONS and item not in grouped:
                    lesson = DynamicCourseParser._create_lesson_from_file(item, course_path)
                    if item in pairs:
                        lesson.transcript_file = pairs[item].relative_to(course_path).as_posix()
                    node.lessons.append(lesson)
        except OSError as exc:
            LOGGER.warning('Cannot read directory %s: %s', current_path, exc)
        return node

    @staticmethod
    def _create_lesson_from_file(file_path: Path, course_path: Path) -> Lesson:
        ext = file_path.suffix.lower()
        relative_path = file_path.relative_to(course_path).as_posix()
        name = re.sub(r'^\d+[\.\-_\s]*', '', file_path.stem)
        name = re.sub(r'[-_]+', ' ', name)
        title = ' '.join(word.capitalize() for word in name.split()) or 'Untitled Lesson'
        if ext in VIDEO_EXTENSIONS:
            lesson = Lesson(title, relative_path, 'video', video_file=relative_path)
            # Native browser players support WebVTT tracks.
            subtitle = file_path.with_suffix('.vtt')
            if subtitle.is_file() and not subtitle.is_symlink():
                lesson.subtitle_file = subtitle.relative_to(course_path).as_posix()
            return lesson
        if ext in AUDIO_EXTENSIONS:
            return Lesson(title, relative_path, 'audio', audio_file=relative_path)
        kind = 'quiz' if any(word in file_path.name.lower() for word in QUIZ_INDICATORS) else 'text'
        return Lesson(title, relative_path, kind, text_files=[relative_path])


def all_lessons(node: DirectoryNode):
    """Use the same order as the course dashboard: modules, then files in each directory."""
    for child in node.children.values():
        yield from all_lessons(child)
    yield from node.lessons


def completion_stats(course):
    lessons = list(all_lessons(course.root_node))
    total = len(lessons)
    completed = sum(lesson.completed for lesson in lessons)
    return {'total_lessons': total, 'completed_lessons': completed,
            'completion_percentage': round(completed / total * 100, 1) if total else 0,
            'last_accessed_path': course.last_accessed_path,
            'last_accessed_at': course.last_accessed_at,
            'first_lesson_path': lessons[0].path if lessons else None,
            'status': 'completed' if total and completed == total else
                      'in-progress' if course.last_accessed_path else 'not-started'}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


class ProgressTracker:
    """Persist course-relative lesson IDs and independently updated fields in SQLite."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS lesson_progress (
                    course_id TEXT NOT NULL,
                    lesson_path TEXT NOT NULL,
                    completed INTEGER NOT NULL DEFAULT 0 CHECK (completed IN (0, 1)),
                    progress_seconds INTEGER NOT NULL DEFAULT 0 CHECK (progress_seconds >= 0),
                    last_accessed TEXT NOT NULL,
                    PRIMARY KEY (course_id, lesson_path)
                );
                CREATE TABLE IF NOT EXISTS legacy_imports (
                    course_id TEXT PRIMARY KEY
                );
            ''')

    @contextmanager
    def connection(self):
        # Short-lived connections per operation work across requests, threads and processes.
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def touch(self, course_id, lesson_path):
        """Opening a lesson only changes last_accessed, never its other state."""
        with self.connection() as db:
            db.execute('''INSERT INTO lesson_progress (course_id, lesson_path, last_accessed)
                VALUES (?, ?, ?) ON CONFLICT(course_id, lesson_path) DO UPDATE SET
                last_accessed = excluded.last_accessed''', (course_id, lesson_path, utc_now()))
            return dict(db.execute('''SELECT * FROM lesson_progress
                WHERE course_id = ? AND lesson_path = ?''', (course_id, lesson_path)).fetchone())

    def update(self, course_id, lesson_path, completed=None, progress_seconds=None):
        """Partial, atomic upsert: autosaves don't clear completion; toggles don't reset playback."""
        with self.connection() as db:
            db.execute('''INSERT INTO lesson_progress
                (course_id, lesson_path, completed, progress_seconds, last_accessed)
                VALUES (?, ?, COALESCE(?, 0), COALESCE(?, 0), ?)
                ON CONFLICT(course_id, lesson_path) DO UPDATE SET
                completed = COALESCE(?, lesson_progress.completed),
                progress_seconds = COALESCE(?, lesson_progress.progress_seconds)''',
                (course_id, lesson_path, completed, progress_seconds, utc_now(),
                 completed, progress_seconds))
            return dict(db.execute('''SELECT * FROM lesson_progress
                WHERE course_id = ? AND lesson_path = ?''', (course_id, lesson_path)).fetchone())

    def import_legacy(self, course):
        """Import the original in-course JSON once, without editing it or overwriting SQLite rows."""
        legacy = course.path / '.offlineu_progress.json'
        if not legacy.is_file() or legacy.is_symlink():
            return
        with self.connection() as db:
            if db.execute('SELECT 1 FROM legacy_imports WHERE course_id = ?', (course.id,)).fetchone():
                return
        try:
            old = json.loads(legacy.read_text(encoding='utf-8'))
            if not isinstance(old, dict):
                raise ValueError('expected JSON object')
        except (OSError, ValueError) as exc:
            LOGGER.warning('Cannot import legacy progress for %s: %s', course.name, exc)
            return

        rows = []
        for lesson in all_lessons(course.root_node):
            # Older versions used both relative filename and filename/title keys.
            alias = f"{lesson.path}/{lesson.title.replace(' ', '_')}"
            entries = [old[key] for key in (lesson.path, alias) if isinstance(old.get(key), dict)]
            if not entries:
                continue
            def timestamp(entry):
                try:
                    return datetime.fromisoformat(entry['last_accessed']).astimezone(timezone.utc).isoformat(timespec='microseconds')
                except (KeyError, TypeError, ValueError, OverflowError, OSError):
                    return '1970-01-01T00:00:00.000000+00:00'
            latest = max(entries, key=timestamp)
            seconds = latest.get('progress_seconds', 0)
            if type(seconds) is not int or not 0 <= seconds <= 2**63 - 1:
                seconds = 0
            # The old UI sometimes sent false on autosave, so keep any known completion.
            completed = any(entry.get('completed') is True for entry in entries)
            accessed = timestamp(latest)
            if old.get('last_accessed_path') in (lesson.path, alias):
                accessed = utc_now()
            rows.append((course.id, lesson.path, int(completed), seconds, accessed))

        with self.connection() as db:
            # Acquire the write lock before checking the marker again for concurrent requests.
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM legacy_imports WHERE course_id = ?', (course.id,)).fetchone():
                return
            db.executemany('''INSERT INTO lesson_progress
                (course_id, lesson_path, completed, progress_seconds, last_accessed)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(course_id, lesson_path) DO NOTHING''', rows)
            db.execute('INSERT INTO legacy_imports (course_id) VALUES (?)', (course.id,))

    def apply(self, course):
        self.import_legacy(course)
        with self.connection() as db:
            rows = db.execute('''SELECT * FROM lesson_progress WHERE course_id = ?
                ORDER BY last_accessed DESC, lesson_path''', (course.id,)).fetchall()
        lessons = {lesson.path: lesson for lesson in all_lessons(course.root_node)}
        # A previously standalone transcript can now be grouped with a media
        # lesson. Preserve its Continue target without marking the media done.
        grouped = {lesson.transcript_file: lesson for lesson in lessons.values()
                   if lesson.transcript_file and lesson.transcript_file not in lessons}
        for row in rows:
            lesson = lessons.get(row['lesson_path'])
            if lesson is None:
                if course.last_accessed_path is None and row['lesson_path'] in grouped:
                    course.last_accessed_path = grouped[row['lesson_path']].path
                    course.last_accessed_at = row['last_accessed']
                continue  # a removed file does not count towards current completion or Continue
            if course.last_accessed_path is None:
                course.last_accessed_path = lesson.path
                course.last_accessed_at = row['last_accessed']
            lesson.completed = bool(row['completed'])
            lesson.progress_seconds = row['progress_seconds']
            lesson.last_accessed = row['last_accessed']


def parent_directory():
    return Path(current_app.config['COURSES_DIR'])


def course_directories():
    """Only immediate, non-hidden, real directories of the configured parent are candidates."""
    try:
        return [path for path in sorted(parent_directory().iterdir(), key=name_key)
                if visible_entry(path) and path.is_dir()]
    except OSError as exc:
        LOGGER.warning('Cannot read course library: %s', exc)
        return []


def course_directory(course_id):
    # Match the exact discovered name; avoids traversal, alias IDs and case-folding issues.
    for path in course_directories():
        if path.name == course_id:
            return path
    abort(404)


def tracker():
    return current_app.extensions['offlineu_progress']


def load_course(course_id):
    course = DynamicCourseParser.scan_directory(course_directory(course_id), current_app.config['GROUP_TRANSCRIPTS'])
    if not course.root_node.has_content:
        abort(404)
    tracker().apply(course)
    return course


def safe_course_file(course_path, filename):
    """Resolve a canonical, non-hidden relative path without crossing symlinks."""
    parts = filename.split('/')
    if any(not part or part.startswith('.') or '\\' in part or '\x00' in part for part in parts):
        abort(404)
    candidate = course_path
    try:
        for part in parts:
            # Match real directory entries, not filesystem aliases (case, trailing
            # dots, Unicode normalization, Windows alternate streams, etc.).
            candidate = next(entry for entry in candidate.iterdir() if entry.name == part)
            if candidate.is_symlink():
                abort(404)
        if not candidate.resolve().is_relative_to(course_path.resolve()) or not candidate.is_file():
            abort(404)
    except (OSError, RuntimeError, ValueError, StopIteration):
        abort(404)
    return candidate


def create_app(config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        COURSES_DIR=os.environ.get('OFFLINEU_COURSES_DIR', './courses'),
        DATA_DIR=os.environ.get('OFFLINEU_DATA_DIR', './data'),
        MEDIA_CACHE_DIR=os.environ.get('OFFLINEU_MEDIA_CACHE_DIR'),
        GROUP_TRANSCRIPTS=os.environ.get('OFFLINEU_GROUP_TRANSCRIPTS', '').lower() in {'1', 'true', 'yes', 'on'},
    )
    if config:
        app.config.update(config)
    app.config['COURSES_DIR'] = Path(app.config['COURSES_DIR']).expanduser().resolve()
    app.config['DATA_DIR'] = Path(app.config['DATA_DIR']).expanduser().resolve()
    # Do not let a mistaken data configuration write anywhere under the library mount.
    if app.config['DATA_DIR'].is_relative_to(app.config['COURSES_DIR']):
        raise ValueError('OFFLINEU_DATA_DIR must be outside OFFLINEU_COURSES_DIR')
    app.extensions['offlineu_progress'] = ProgressTracker(app.config['DATA_DIR'] / 'progress.sqlite3')
    cache_dir = Path(app.config['MEDIA_CACHE_DIR'] or app.config['DATA_DIR'] / 'media-cache').expanduser().resolve()
    if cache_dir.is_relative_to(app.config['COURSES_DIR']):
        raise ValueError('OFFLINEU_MEDIA_CACHE_DIR must be outside OFFLINEU_COURSES_DIR')
    app.extensions['offlineu_media'] = MediaCache(cache_dir)

    @app.after_request
    def avoid_stale_progress(response):
        if request.endpoint in {'index', 'course_dashboard', 'view_lesson', 'update_progress', 'prepare_video', 'compatible_video'}:
            response.cache_control.no_store = True
        return response

    @app.get('/')
    def index():
        query = request.args.get('q', '').strip()
        status_filter = request.args.get('status', 'all')
        sort = request.args.get('sort', 'recent')
        if status_filter not in {'all', 'in-progress', 'not-started', 'completed'}:
            status_filter = 'all'
        if sort not in {'recent', 'name', 'completion'}:
            sort = 'recent'
        courses = []
        for path in course_directories():
            course = DynamicCourseParser.scan_directory(path, app.config['GROUP_TRANSCRIPTS'])
            if course.root_node.has_content:
                tracker().apply(course)
                courses.append({'id': course.id, 'name': course.name, **completion_stats(course)})
        total_courses = len(courses)
        courses = [course for course in courses
                   if query.casefold() in course['name'].casefold()
                   and (status_filter == 'all' or course['status'] == status_filter)]
        # Discovery already uses natural name order; stable sorting preserves
        # that order for equally recent/complete courses.
        if sort == 'recent':
            courses.sort(key=lambda course: course['last_accessed_at'] or '', reverse=True)
        elif sort == 'completion':
            courses.sort(key=lambda course: course['completed_lessons'] / course['total_lessons'], reverse=True)
        return render_template('select_course.html', courses=courses,
                               courses_dir=parent_directory().is_dir(), total_courses=total_courses,
                               query=query, status_filter=status_filter, sort=sort)

    @app.get('/courses/<course_id>/')
    def course_dashboard(course_id):
        course = load_course(course_id)
        return render_template('course_dashboard.html', course=course, stats=completion_stats(course))

    @app.get('/courses/<course_id>/lesson/<path:lesson_path>')
    def view_lesson(course_id, lesson_path):
        course = load_course(course_id)
        lessons = list(all_lessons(course.root_node))
        index = next((i for i, lesson in enumerate(lessons) if lesson.path == lesson_path), None)
        if index is None:
            grouped = next((lesson for lesson in lessons if lesson.transcript_file == lesson_path), None)
            if grouped:
                return redirect(url_for('view_lesson', course_id=course.id, lesson_path=grouped.path) + '#transcript')
            abort(404)
        lesson = lessons[index]
        # HEAD requests (e.g. link checkers) must not change Continue.
        if request.method == 'GET':
            state = tracker().touch(course.id, lesson.path)
            lesson.completed = bool(state['completed'])
            lesson.progress_seconds = state['progress_seconds']
        return render_template('lesson_view.html', course=course, lesson=lesson, lesson_path=lesson.path,
                               prev_lesson=lessons[index - 1].path if index else None,
                               next_lesson=lessons[index + 1].path if index + 1 < len(lessons) else None,
                               prefer_compatible=bool(lesson.video_file and Path(lesson.video_file).suffix.lower() in PREFER_COMPATIBLE))

    @app.post('/courses/<course_id>/api/progress')
    def update_progress(course_id):
        course_path = course_directory(course_id)
        request.max_content_length = 64 * 1024
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('lesson_path'), str):
            return jsonify(error='lesson_path is required'), 400
        lesson_path = data['lesson_path']
        file_path = safe_course_file(course_path, lesson_path)
        if file_path.suffix.lower() not in LESSON_EXTENSIONS:
            abort(404)
        if app.config['GROUP_TRANSCRIPTS'] and file_path.suffix.lower() == '.txt':
            try:
                grouped = transcript_pairs(path for path in file_path.parent.iterdir()
                                           if visible_entry(path) and path.is_file()).values()
            except OSError:
                abort(404)
            if file_path in grouped:
                abort(404)
        completed, seconds = data.get('completed'), data.get('progress_seconds')
        if ('completed' in data and type(completed) is not bool or
                'progress_seconds' in data and (type(seconds) is not int or not 0 <= seconds <= 2**63 - 1) or
                'completed' not in data and 'progress_seconds' not in data):
            return jsonify(error='Provide completed (boolean) and/or progress_seconds (nonnegative integer)'), 400
        # Normally imported by the library/lesson view; also support direct API clients.
        legacy = course_path / '.offlineu_progress.json'
        if legacy.is_file() and not legacy.is_symlink():
            with tracker().connection() as db:
                imported = db.execute('SELECT 1 FROM legacy_imports WHERE course_id = ?', (course_id,)).fetchone()
            if not imported:
                tracker().import_legacy(DynamicCourseParser.scan_directory(course_path, app.config['GROUP_TRANSCRIPTS']))
        row = tracker().update(course_id, lesson_path, completed, seconds)
        return jsonify(success=True, completed=bool(row['completed']), progress_seconds=row['progress_seconds'])

    @app.get('/courses/<course_id>/files/<path:filepath>')
    def serve_file(course_id, filepath):
        file_path = safe_course_file(course_directory(course_id), filepath)
        mimetype, _ = mimetypes.guess_type(file_path)
        if file_path.suffix.lower() == '.ts':
            mimetype = 'video/mp2t'
        response = send_file(file_path, mimetype=mimetype or 'application/octet-stream', conditional=True)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        # Course documents may contain arbitrary HTML. Never grant them the application's origin.
        if file_path.suffix.lower() != '.pdf':
            response.headers['Content-Security-Policy'] = 'sandbox allow-scripts'
        return response

    @app.post('/courses/<course_id>/api/compatible-video')
    def prepare_video(course_id):
        request.max_content_length = 64 * 1024
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('lesson_path'), str) or type(data.get('retry', False)) is not bool:
            return jsonify(error='Invalid video preparation request'), 400
        lesson_path = data['lesson_path']
        source = safe_course_file(course_directory(course_id), lesson_path)
        if source.suffix.lower() not in VIDEO_EXTENSIONS:
            abort(404)
        try:
            state = app.extensions['offlineu_media'].prepare(source, retry=data.get('retry', False))
        except (OSError, sqlite3.Error):
            LOGGER.exception('Could not access compatible video cache')
            return jsonify(state='unavailable'), 503
        if state == 'ready':
            return jsonify(state=state, url=url_for('compatible_video', course_id=course_id, filepath=lesson_path))
        return jsonify(state=state), {'preparing': 202, 'failed': 422, 'unavailable': 503}[state]

    @app.get('/courses/<course_id>/compatible/<path:filepath>')
    def compatible_video(course_id, filepath):
        source = safe_course_file(course_directory(course_id), filepath)
        if source.suffix.lower() not in VIDEO_EXTENSIONS:
            abort(404)
        try:
            cached = app.extensions['offlineu_media'].ready_path(source)
        except OSError:
            abort(404)
        if cached is None:
            abort(404)
        response = send_file(cached, mimetype='video/mp4', conditional=True)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.get('/health')
    def healthcheck():
        # A live HTTP process is not sufficient if progress storage is gone or
        # unreadable. Never silently create a replacement DB from a health probe.
        if not tracker().path.is_file():
            return jsonify(status='unhealthy'), 503
        try:
            uri = tracker().path.resolve().as_uri() + '?mode=rw'
            with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                db.execute('SELECT completed FROM lesson_progress LIMIT 1').fetchone()
        except sqlite3.Error:
            LOGGER.exception('Progress storage health check failed')
            return jsonify(status='unhealthy'), 503
        return jsonify(status='healthy')

    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='OfflineU Course Viewer & Tracker')
    parser.add_argument('--host', default='0.0.0.0', help='Host to bind to')
    parser.add_argument('--port', type=int, default=5000, help='Port to bind to')
    parser.add_argument('--debug', action='store_true', help='Enable debug mode')
    parser.add_argument('--courses-dir', help='Parent directory containing course folders')
    parser.add_argument('--data-dir', help='Writable directory for SQLite progress')
    args = parser.parse_args()
    config = {key: value for key, value in {'COURSES_DIR': args.courses_dir, 'DATA_DIR': args.data_dir}.items()
              if value is not None}
    create_app(config).run(debug=args.debug, host=args.host, port=args.port)
