import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from offlineu_core import ProgressTracker
from progress_admin import backup_to_stream, restore_from_stream


class ProgressAdminTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'progress.sqlite3'
        self.tracker = ProgressTracker(self.path)

    def state(self, path=None):
        with closing(sqlite3.connect(path or self.path)) as db:
            return db.execute('SELECT completed, progress_seconds FROM lesson_progress').fetchall()

    def test_backup_restore_roundtrip_and_pre_restore_safety_copy(self):
        self.tracker.update('Course', 'lesson.mp4', completed=True, progress_seconds=25)
        with self.tracker.connection() as db:
            db.execute('INSERT INTO legacy_imports VALUES (?)', ('Course',))
        snapshot = io.BytesIO()
        backup_to_stream(self.path, snapshot)
        self.assertTrue(snapshot.getvalue().startswith(b'SQLite format 3'))
        self.tracker.update('Course', 'lesson.mp4', completed=False, progress_seconds=50)
        safety = restore_from_stream(self.path, io.BytesIO(snapshot.getvalue()))
        self.assertEqual(self.state(), [(1, 25)])
        self.assertEqual(self.state(safety), [(0, 50)])
        with self.tracker.connection() as db:
            self.assertEqual(db.execute('SELECT course_id FROM legacy_imports').fetchone()[0], 'Course')

    def test_restore_invalid_snapshot_does_not_change_live_database(self):
        self.tracker.update('Course', 'lesson.mp4', completed=True, progress_seconds=25)
        for invalid in [b'', b'not SQLite']:
            with self.assertRaises((ValueError, sqlite3.Error)):
                restore_from_stream(self.path, io.BytesIO(invalid))
            self.assertEqual(self.state(), [(1, 25)])
        other = self.path.with_name('unrelated.sqlite3')
        with closing(sqlite3.connect(other)) as db:
            db.execute('CREATE TABLE unrelated (id INTEGER)')
        with self.assertRaises(ValueError):
            restore_from_stream(self.path, io.BytesIO(other.read_bytes()))
        self.assertEqual(self.state(), [(1, 25)])
        self.assertEqual(list(self.path.parent.glob('progress.pre-restore-*.sqlite3')), [])

    def test_missing_database_is_not_silently_created_by_backup(self):
        missing = self.path.with_name('missing.sqlite3')
        with self.assertRaises(FileNotFoundError):
            backup_to_stream(missing, io.BytesIO())
        self.assertFalse(missing.exists())

    def test_restore_into_new_data_directory(self):
        self.tracker.update('Course', 'lesson.mp4', completed=True, progress_seconds=25)
        stream = io.BytesIO()
        backup_to_stream(self.path, stream)
        new = self.path.parent / 'new' / 'progress.sqlite3'
        self.assertIsNone(restore_from_stream(new, io.BytesIO(stream.getvalue())))
        self.assertEqual(self.state(new), [(1, 25)])

    def test_cli_streams_snapshot_and_requires_stopped_confirmation(self):
        self.tracker.update('Course', 'lesson.mp4', completed=True, progress_seconds=25)
        script = Path(__file__).resolve().parents[1] / 'progress_admin.py'
        env = {**os.environ, 'OFFLINEU_DATA_DIR': str(self.path.parent),
               'OFFLINEU_COURSES_DIR': str(self.path.parent / 'courses')}
        backup = subprocess.run([sys.executable, str(script), 'backup'], env=env, capture_output=True, check=True)
        self.assertTrue(backup.stdout.startswith(b'SQLite format 3'))
        self.tracker.update('Course', 'lesson.mp4', completed=False, progress_seconds=99)
        result = subprocess.run([sys.executable, str(script), 'restore'], env=env,
                                input=backup.stdout, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state(), [(0, 99)])
        subprocess.run([sys.executable, str(script), 'restore', '--confirm-stopped'], env=env,
                       input=backup.stdout, capture_output=True, check=True)
        self.assertEqual(self.state(), [(1, 25)])
