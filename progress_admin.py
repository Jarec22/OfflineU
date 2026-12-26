"""OfflineU progress snapshots. No HTTP endpoint or course-file writes."""

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


REQUIRED_COLUMNS = {
    'lesson_progress': {'course_id', 'lesson_path', 'completed', 'progress_seconds', 'last_accessed'},
    'legacy_imports': {'course_id'},
}


def open_readonly(path):
    return sqlite3.connect(Path(path).resolve(strict=True).as_uri() + '?mode=ro', uri=True, timeout=10)


def validate_snapshot(db):
    if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
        raise ValueError('SQLite integrity check failed')
    for table, columns in REQUIRED_COLUMNS.items():
        kind = db.execute('SELECT type FROM sqlite_master WHERE name = ?', (table,)).fetchone()
        found = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
        if kind != ('table',) or not columns.issubset(found):
            raise ValueError('Not an OfflineU progress database')


def copy_snapshot(source, destination):
    # SQLite's online backup API makes a consistent snapshot even when the
    # running service is saving playback or completion in another connection.
    with closing(open_readonly(source)) as src, closing(sqlite3.connect(destination, timeout=10)) as dst:
        src.backup(dst)
        validate_snapshot(dst)


def backup_to_stream(database, output):
    with tempfile.TemporaryDirectory(prefix='offlineu-backup-') as temp:
        snapshot = Path(temp) / 'progress.sqlite3'
        copy_snapshot(database, snapshot)
        with snapshot.open('rb') as source:
            shutil.copyfileobj(source, output)


def restore_from_stream(database, source):
    """Restore only while OfflineU is stopped; save the prior DB first."""
    database = Path(database)
    with tempfile.TemporaryDirectory(prefix='offlineu-restore-') as temp:
        snapshot = Path(temp) / 'incoming.sqlite3'
        with snapshot.open('wb') as target:
            shutil.copyfileobj(source, target)
        # Never touch the live database until the entire input is validated.
        with closing(open_readonly(snapshot)) as incoming:
            validate_snapshot(incoming)
        database.parent.mkdir(parents=True, exist_ok=True)
        safety_backup = None
        if database.exists():
            timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            safety_backup = database.with_name(f'progress.pre-restore-{timestamp}.sqlite3')
            # Reserve an exclusive filename so a previous backup cannot be replaced.
            with safety_backup.open('xb'):
                pass
            try:
                copy_snapshot(database, safety_backup)
            except BaseException:
                safety_backup.unlink(missing_ok=True)
                raise
        copy_snapshot(snapshot, database)
        return safety_backup


def main(argv=None):
    parser = argparse.ArgumentParser(description='Backup or restore OfflineU progress as a SQLite stream.')
    parser.add_argument('action', choices=['backup', 'restore'])
    parser.add_argument('--data-dir', default=os.environ.get('OFFLINEU_DATA_DIR', './data'))
    parser.add_argument('--confirm-stopped', action='store_true', help='Confirm the OfflineU service is stopped before restoring')
    args = parser.parse_args(argv)
    database = Path(args.data_dir).expanduser().resolve() / 'progress.sqlite3'
    courses = Path(os.environ.get('OFFLINEU_COURSES_DIR', './courses')).expanduser().resolve()
    if database.resolve().is_relative_to(courses):
        parser.error('progress database must be outside OFFLINEU_COURSES_DIR')
    if args.action == 'restore' and not args.confirm_stopped:
        parser.error('stop OfflineU and use --confirm-stopped before restoring')
    try:
        if args.action == 'backup':
            backup_to_stream(database, sys.stdout.buffer)
        else:
            previous = restore_from_stream(database, sys.stdin.buffer)
            if previous:
                print(f'Previous progress saved to {previous}', file=sys.stderr)
            print('Progress restored. You can restart OfflineU.', file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f'OfflineU {args.action} failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
