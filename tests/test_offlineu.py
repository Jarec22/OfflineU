import json
import re
import shutil
import subprocess
from contextlib import closing
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from offlineu_core import create_app


class OfflineUTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.courses = self.root / 'courses'
        self.data = self.root / 'data'
        self.a = 'Course A'
        self.b = 'Course A extra'
        self.lesson = 'Module 1/01 - Intro.mp4'
        self.second = 'Module 1/02 - Notes.txt'
        self.write(self.a, self.lesson, b'video-a-1234567890')
        self.write(self.a, self.second, b'a notes')
        self.write(self.b, self.lesson, b'video-b-1234567890')
        self.write(self.b, '03 - audio.mp3', b'audio-b')
        self.config = {'COURSES_DIR': self.courses, 'DATA_DIR': self.data, 'TESTING': True}
        self.app = create_app(self.config)
        self.client = self.app.test_client()

    def write(self, course, lesson, content):
        path = self.courses / course / lesson
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def url(self, course, kind='', lesson=None):
        base = '/courses/' + quote(course, safe='') + '/'
        return base + kind + (('/' + quote(lesson, safe='/')) if lesson is not None else '')

    def update(self, course, lesson=None, **fields):
        response = self.client.post(self.url(course, 'api/progress'), json={
            'lesson_path': self.lesson if lesson is None else lesson, **fields})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def row(self, course, lesson=None):
        with closing(sqlite3.connect(self.data / 'progress.sqlite3')) as db:
            db.row_factory = sqlite3.Row
            return db.execute('SELECT * FROM lesson_progress WHERE course_id=? AND lesson_path=?',
                              (course, lesson or self.lesson)).fetchone()

    def test_library_discovery_refresh_and_filtering(self):
        self.write('Document-only', 'notes.md', b'hello')
        self.write('Not a course', 'picture.jpg', b'jpeg')
        self.write('.Hidden', 'hidden.mp4', b'secret')
        (self.courses / 'Empty').mkdir()
        self.write(self.a, 'Module 1/01 - Intro.vtt', b'WEBVTT')
        page = self.client.get('/').get_data(as_text=True)
        for name in (self.a, self.b, 'Document-only'):
            self.assertIn(name, page)
        for name in ('Not a course', '.Hidden', 'Empty', 'Module 1'):
            self.assertNotIn(name, page)
        self.assertIn('3 courses', page)
        self.write('Just added', 'lesson.ts', b'transport stream')
        self.assertIn('Just added', self.client.get('/').get_data(as_text=True))
        self.assertEqual(self.client.get(self.url('Empty')).status_code, 404)
        self.assertEqual(self.client.get(self.url('Not a course')).status_code, 404)
        self.assertEqual(self.client.get(self.url('Missing')).status_code, 404)

    def test_library_search_status_and_recent_sorting(self):
        self.write('Third Course', 'lesson.txt', b'new')
        self.client.get(self.url(self.a, 'lesson', self.lesson))
        self.update(self.b, completed=True)
        self.update(self.b, '03 - audio.mp3', completed=True)

        def names(url):
            page = self.client.get(url).get_data(as_text=True)
            return re.findall(r'<article class="course">\s*<h2><a [^>]+>(.*?)</a></h2>', page)

        self.assertEqual(names('/'), [self.b, self.a, 'Third Course'])
        self.assertEqual(names('/?sort=name'), [self.a, self.b, 'Third Course'])
        self.assertEqual(names('/?sort=completion'), [self.b, self.a, 'Third Course'])
        self.assertEqual(names('/?q=EXTRA'), [self.b])
        self.assertEqual(names('/?status=in-progress'), [self.a])
        self.assertEqual(names('/?status=completed'), [self.b])
        self.assertEqual(names('/?status=not-started'), ['Third Course'])
        self.assertEqual(names('/?q=extra&status=in-progress'), [])
        self.assertIn('No matching courses', self.client.get('/?q=missing').get_data(as_text=True))
        self.assertEqual(names('/?q=%3Cscript%3E&status=invalid&sort=invalid'), [])

    def test_dashboard_expands_last_opened_module_and_counts_lessons(self):
        self.client.get(self.url(self.a, 'lesson', self.lesson))
        self.update(self.a, completed=True)
        dashboard = self.client.get(self.url(self.a)).get_data(as_text=True)
        self.assertIn('1/2 completed', dashboard)
        # Root and the relevant Module 1 are expanded.
        self.assertEqual(dashboard.count('aria-expanded="true"'), 2)

    def test_matching_transcript_is_attached_without_changing_default_counts(self):
        transcript = 'Module 1/01 - Intro.txt'
        self.write(self.a, transcript, b'actual transcript')
        page = self.client.get(self.url(self.a, 'lesson', self.lesson)).get_data(as_text=True)
        self.assertIn('<summary>Transcript</summary>', page)
        self.assertIn(self.url(self.a, 'files', transcript), page)
        self.assertIn('0/3', self.client.get(self.url(self.a)).get_data(as_text=True))
        self.assertEqual(self.client.get(self.url(self.a, 'lesson', transcript)).status_code, 200)
        # Another same-stem media file makes the match ambiguous; don't guess.
        self.write(self.a, 'Module 1/01 - Intro.mkv', b'another video')
        page = self.client.get(self.url(self.a, 'lesson', self.lesson)).get_data(as_text=True)
        self.assertNotIn('<summary>Transcript</summary>', page)

    def test_grouped_transcript_preserves_existing_progress_and_bookmark(self):
        transcript = 'Module 1/01 - Intro.txt'
        self.write(self.a, transcript, b'actual transcript')
        self.update(self.a, progress_seconds=20)
        self.client.get(self.url(self.a, 'lesson', transcript))
        self.update(self.a, transcript, completed=True)
        grouped = create_app({**self.config, 'GROUP_TRANSCRIPTS': True}).test_client()
        dashboard = grouped.get(self.url(self.a)).get_data(as_text=True)
        self.assertIn('0/2', dashboard)
        self.assertIn('Last Accessed:</strong> ' + self.lesson, dashboard)
        response = grouped.get(self.url(self.a, 'lesson', transcript))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, self.url(self.a, 'lesson', self.lesson) + '#transcript')
        page = grouped.get(self.url(self.a, 'lesson', self.lesson)).get_data(as_text=True)
        self.assertIn('const savedProgress = 20;', page)
        self.assertIn('let isCompleted = false;', page)
        self.assertNotIn(self.url(self.a, 'lesson', transcript), page)
        self.assertEqual(grouped.post(self.url(self.a, 'api/progress'), json={
            'lesson_path': transcript, 'completed': False}).status_code, 404)
        self.assertEqual(self.row(self.a, transcript)['completed'], 1)  # retained for opt-out
        with grouped.get(self.url(self.a, 'files', transcript)) as response:
            self.assertEqual(response.data, b'actual transcript')

    def test_empty_missing_library_and_health(self):
        app = create_app({**self.config, 'COURSES_DIR': self.root / 'missing'})
        client = app.test_client()
        response = client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('No courses found', response.get_data(as_text=True))
        self.assertIn('unavailable', response.get_data(as_text=True))
        self.assertEqual(client.get('/health').json, {'status': 'healthy'})

    def test_health_checks_progress_database_without_recreating_it(self):
        db = self.data / 'progress.sqlite3'
        db.unlink()
        response = self.client.get('/health')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {'status': 'unhealthy'})
        self.assertFalse(db.exists())

    def test_course_urls_and_media_isolated_across_tabs(self):
        other = self.app.test_client()
        a_view = self.client.get(self.url(self.a, 'lesson', self.lesson))
        b_view = other.get(self.url(self.b, 'lesson', self.lesson))
        self.assertEqual(a_view.status_code, 200)
        self.assertEqual(b_view.status_code, 200)
        self.assertIn(self.url(self.a, 'files', self.lesson), a_view.get_data(as_text=True))
        self.assertIn(self.url(self.a, 'api/progress'), a_view.get_data(as_text=True))
        self.assertIn(self.url(self.b, 'files', self.lesson), b_view.get_data(as_text=True))
        self.assertIn(self.url(self.a, 'lesson', self.second), a_view.get_data(as_text=True))
        with self.client.get(self.url(self.a, 'files', self.lesson)) as response:
            self.assertEqual(response.data, b'video-a-1234567890')
        with other.get(self.url(self.b, 'files', self.lesson)) as response:
            self.assertEqual(response.data, b'video-b-1234567890')
        self.update(self.a, completed=True, progress_seconds=45)
        response = other.post(self.url(self.b, 'api/progress'), json={'lesson_path': self.lesson, 'progress_seconds': 9})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.row(self.a)['completed'], 1)
        self.assertEqual(self.row(self.a)['progress_seconds'], 45)
        self.assertEqual(self.row(self.b)['completed'], 0)
        self.assertEqual(self.row(self.b)['progress_seconds'], 9)
        self.assertIn('1/2', self.client.get(self.url(self.a)).get_data(as_text=True))
        self.assertIn('0/2', other.get(self.url(self.b)).get_data(as_text=True))

    def test_completion_and_resume_survive_reopening_and_restart(self):
        self.update(self.a, progress_seconds=120)
        self.update(self.a, completed=True)  # keeps position
        response = self.client.get(self.url(self.a, 'lesson', self.lesson))
        self.assertIn('const savedProgress = 120;', response.get_data(as_text=True))
        self.assertIn('let isCompleted = true;', response.get_data(as_text=True))
        self.update(self.a, progress_seconds=85)  # backward seek must persist; must not uncomplete
        rebuilt = create_app(self.config).test_client()
        response = rebuilt.get(self.url(self.a, 'lesson', self.lesson))
        self.assertIn('const savedProgress = 85;', response.get_data(as_text=True))
        self.assertIn('let isCompleted = true;', response.get_data(as_text=True))
        self.assertEqual(self.row(self.a)['progress_seconds'], 85)
        self.assertEqual(self.row(self.a)['completed'], 1)
        self.update(self.a, completed=False)
        self.assertEqual(self.row(self.a)['progress_seconds'], 85)
        self.assertEqual(self.row(self.a)['completed'], 0)
        self.assertFalse((self.courses / self.a / '.offlineu_progress.json').exists())
        self.assertTrue((self.data / 'progress.sqlite3').exists())

    def test_concurrent_partial_updates_preserve_both_fields(self):
        tracker = self.app.extensions['offlineu_progress']
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(tracker.update, self.a, self.lesson, completed=True),
                    pool.submit(tracker.update, self.a, self.lesson, progress_seconds=77)]
            for job in jobs:
                job.result()
        self.assertEqual(self.row(self.a)['completed'], 1)
        self.assertEqual(self.row(self.a)['progress_seconds'], 77)

    def test_continue_is_last_opened_lesson_and_ignores_removed_files(self):
        self.client.get(self.url(self.a, 'lesson', self.lesson))
        self.client.get(self.url(self.a, 'lesson', self.second))
        self.update(self.a, progress_seconds=5)  # autosaving another tab does not move Continue
        dashboard = self.client.get(self.url(self.a)).get_data(as_text=True)
        self.assertIn('Last Accessed:</strong> ' + self.second, dashboard)
        (self.courses / self.a / self.second).unlink()
        dashboard = self.client.get(self.url(self.a)).get_data(as_text=True)
        self.assertIn('Last Accessed:</strong> ' + self.lesson, dashboard)
        self.assertIn('0/1', dashboard)

    def test_head_does_not_change_continue_and_progress_pages_are_not_cached(self):
        self.client.get(self.url(self.a, 'lesson', self.lesson))
        self.assertEqual(self.client.head(self.url(self.a, 'lesson', self.second)).status_code, 200)
        self.assertIsNone(self.row(self.a, self.second))
        for url in ('/', self.url(self.a), self.url(self.a, 'lesson', self.lesson)):
            self.assertTrue(self.client.get(url).cache_control.no_store, url)
        self.assertIn('Last Accessed:</strong> ' + self.lesson,
                      self.client.get(self.url(self.a)).get_data(as_text=True))

    def test_safe_paths_and_special_characters(self):
        course, lesson = "Jaro's 100% # course_é", "Module #1/01 - It's 100% # content.txt"
        self.write(course, lesson, b'encoded content')
        dashboard = self.client.get(self.url(course)).get_data(as_text=True)
        # Werkzeug leaves some URL-safe punctuation unescaped; verify exact URL via rendered href.
        from html.parser import HTMLParser
        class LinkParser(HTMLParser):
            hrefs = []
            def handle_starttag(self, tag, attrs):
                if tag == 'a' and 'href' in dict(attrs):
                    self.hrefs.append(dict(attrs)['href'])
        parser = LinkParser()
        parser.feed(dashboard)
        href = next(href for href in parser.hrefs if '/lesson/' in href)
        lesson_view = self.client.get(href)
        self.assertEqual(lesson_view.status_code, 200)
        self.assertIn('const lessonPath = ', lesson_view.get_data(as_text=True))
        self.update(course, lesson, completed=True)
        with self.client.get(self.url(course, 'files', lesson)) as response:
            self.assertEqual(response.data, b'encoded content')
        # A filename that looks percent-encoded must not be URL-decoded a second time.
        literal = 'literal%2e%2e.txt'
        self.write(course, literal, b'literal')
        with self.client.get(self.url(course, 'files', literal)) as response:
            self.assertEqual(response.data, b'literal')

    def test_file_range_traversal_and_symlinks(self):
        with self.client.get(self.url(self.a, 'files', self.lesson), headers={'Range': 'bytes=0-4'}) as response:
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.data, b'video')
        outside = self.root / 'secret.txt'
        outside.write_text('secret')
        (self.courses / self.a / 'linked.txt').symlink_to(outside)
        (self.courses / self.a / 'linked-folder').symlink_to(self.courses / self.b, target_is_directory=True)
        (self.courses / 'linked-course').symlink_to(self.courses / self.b, target_is_directory=True)
        self.write(self.a, '.private.txt', b'private')
        for filename in ('../Course A extra/' + self.lesson, '../../secret.txt', 'linked.txt',
                         'linked-folder/' + self.lesson, '.private.txt', 'missing.mp4', 'Module 1'):
            self.assertEqual(self.client.get(self.url(self.a, 'files', filename)).status_code, 404, filename)
        self.assertEqual(self.client.get(self.url('linked-course')).status_code, 404)
        self.assertNotIn('linked-course', self.client.get('/').get_data(as_text=True))
        self.assertNotIn('linked.txt', self.client.get(self.url(self.a)).get_data(as_text=True))
        response = self.client.post(self.url(self.a, 'api/progress'), json={
            'lesson_path': 'linked.txt', 'completed': True})
        self.assertEqual(response.status_code, 404)
        self.assertIsNone(self.row(self.a, 'linked.txt'))
        self.assertEqual(self.client.get('/browse?path=/').status_code, 404)
        self.assertEqual(self.client.post('/load_course', json={'course_path': '/'}).status_code, 404)

    def test_invalid_progress_payload_and_unknown_lessons(self):
        url = self.url(self.a, 'api/progress')
        for data in (None, [], {}, {'lesson_path': self.lesson},
                     {'lesson_path': self.lesson, 'completed': 'true'},
                     {'lesson_path': self.lesson, 'completed': None},
                     {'lesson_path': self.lesson, 'progress_seconds': -1},
                     {'lesson_path': self.lesson, 'progress_seconds': True},
                     {'lesson_path': self.lesson, 'progress_seconds': 2**64},
                     {'lesson_path': self.lesson, 'progress_seconds': 1.5}):
            self.assertEqual(self.client.post(url, json=data).status_code, 400, data)
        self.assertIsNone(self.row(self.a))
        self.assertEqual(self.client.post(url, json={'lesson_path': 'missing.mp4', 'completed': True}).status_code, 404)
        self.assertEqual(self.client.get(self.url(self.a, 'lesson', 'missing.mp4')).status_code, 404)
        self.assertEqual(self.client.post(url, json={'lesson_path': self.lesson, 'completed': True,
                                                     'padding': 'x' * 65536}).status_code, 413)

    def test_noncanonical_file_aliases_cannot_create_progress_rows(self):
        alias = self.lesson.lower()
        self.assertEqual(self.client.get(self.url(self.a, 'files', alias)).status_code, 404)
        response = self.client.post(self.url(self.a, 'api/progress'), json={
            'lesson_path': alias, 'completed': True})
        self.assertEqual(response.status_code, 404)
        self.assertIsNone(self.row(self.a, alias))

    def test_course_html_is_sandboxed(self):
        html = 'exercise.html'
        self.write(self.a, html, b'<script>document.body.innerText = "test"</script>')
        with self.client.get(self.url(self.a, 'files', html)) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['Content-Security-Policy'], 'sandbox allow-scripts')
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        page = self.client.get(self.url(self.a, 'lesson', html)).get_data(as_text=True)
        self.assertIn('sandbox="allow-scripts"', page)

    def test_legacy_import_keeps_original_and_never_overwrites_new_progress(self):
        legacy = self.courses / self.a / '.offlineu_progress.json'
        original = json.dumps({self.lesson: {'completed': True, 'progress_seconds': 29,
                                               'last_accessed': '2025-01-01T10:00:00'},
                               self.lesson + '/Intro': {'completed': False, 'progress_seconds': 44,
                                                         'last_accessed': '2025-01-01T11:00:00'},
                               'last_accessed_path': self.lesson + '/Intro'})
        legacy.write_text(original)
        response = self.client.get(self.url(self.a, 'lesson', self.lesson))
        self.assertIn('const savedProgress = 44;', response.get_data(as_text=True))
        self.assertIn('let isCompleted = true;', response.get_data(as_text=True))
        self.update(self.a, completed=False, progress_seconds=2)
        create_app(self.config).test_client().get('/')
        self.assertEqual(self.row(self.a)['completed'], 0)
        self.assertEqual(self.row(self.a)['progress_seconds'], 2)
        self.assertEqual(legacy.read_text(), original)
        self.assertEqual(self.client.get(self.url(self.a, 'files', legacy.name)).status_code, 404)

    def test_progress_data_cannot_be_configured_inside_courses(self):
        with self.assertRaises(ValueError):
            create_app({**self.config, 'DATA_DIR': self.courses / 'progress'})
        self.assertFalse((self.courses / 'progress').exists())

    def test_read_only_course_tree(self):
        course = self.courses / self.a
        paths = [course, *course.rglob('*')]
        for path in paths:
            path.chmod(0o555 if path.is_dir() else 0o444)
        try:
            self.client.get(self.url(self.a, 'lesson', self.lesson))
            self.update(self.a, completed=True, progress_seconds=20)
            self.assertEqual(self.row(self.a)['progress_seconds'], 20)
            self.assertEqual(set(course.rglob('*')), set(paths[1:]))
        finally:
            for path in paths:
                path.chmod(0o755 if path.is_dir() else 0o644)

    @unittest.skipUnless(shutil.which('node'), 'Node.js required for playback JavaScript regression')
    def test_playback_javascript(self):
        self.update(self.a, completed=True, progress_seconds=45)
        response = self.client.get(self.url(self.a, 'lesson', self.lesson)).get_data(as_text=True)
        script = re.search(r'<script>(.*?)</script>', response, re.DOTALL).group(1)
        result = subprocess.run(['node', str(Path(__file__).with_name('playback.cjs'))],
                                input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        result = subprocess.run(['node', str(Path(__file__).with_name('playback.cjs')), '--finished'],
                                input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        result = subprocess.run(['node', str(Path(__file__).with_name('playback.cjs')), '--compatible'],
                                input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_natural_order_navigation_matches_tree(self):
        self.write(self.a, 'Module 1/10 - End.mp4', b'10')
        self.write(self.a, 'Module 1/3 - Third.mp4', b'3')
        page = self.client.get(self.url(self.a, 'lesson', self.second)).get_data(as_text=True)
        self.assertIn(self.url(self.a, 'lesson', 'Module 1/3 - Third.mp4'), page)
        self.assertNotIn(self.url(self.a, 'lesson', 'Module 1/10 - End.mp4'), page)


if __name__ == '__main__':
    unittest.main()
