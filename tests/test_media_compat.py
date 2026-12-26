import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from offlineu_core import create_app
from media_compat import MediaCache


class MediaCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.courses = self.root / 'courses'
        self.data = self.root / 'data'
        self.course = self.courses / 'Course A'
        self.course.mkdir(parents=True)
        self.config = {'COURSES_DIR': self.courses, 'DATA_DIR': self.data, 'TESTING': True}
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.cache = self.app.extensions['offlineu_media']
        self.api = '/courses/Course%20A/api/compatible-video'

    def poll(self, filename, retry=False):
        for _ in range(300):
            response = self.client.post(self.api, json={'lesson_path': filename, 'retry': retry})
            retry = False
            if response.status_code != 202:
                return response
            time.sleep(.1)
        self.fail('conversion did not finish in time')

    def fixture(self, filename, video_codec, audio_codec):
        source = self.course / filename
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=size=160x90:rate=15', '-f', 'lavfi', '-i',
                        'sine=frequency=440:sample_rate=44100', '-t', '3', '-c:v', video_codec,
                        '-pix_fmt', 'yuv420p', '-c:a', audio_codec, '-f', 'mpegts', str(source)], check=True)
        return source

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_real_transport_stream_remux_and_resume(self):
        source = self.fixture('lecture.ts', 'libx264', 'aac')
        original = source.read_bytes()
        page = self.client.get('/courses/Course%20A/lesson/lecture.ts').get_data(as_text=True)
        self.assertIn('const preferCompatible = true;', page)
        self.assertNotIn('id="video-player" src=', page)
        response = self.poll(source.name)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        url = response.json['url']
        with self.client.get(url, headers={'Range': 'bytes=0-31'}) as media:
            self.assertEqual(media.status_code, 206)
            self.assertEqual(media.mimetype, 'video/mp4')
            self.assertIn(b'ftyp', media.data)
        cached = self.cache.ready_path(source)
        self.assertIsNotNone(cached)
        mtime = cached.stat().st_mtime_ns
        self.assertEqual(self.poll(source.name).json['url'], url)
        self.assertEqual(cached.stat().st_mtime_ns, mtime)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(list(self.course.iterdir()), [source])
        self.assertEqual(self.client.post('/courses/Course%20A/api/progress', json={
            'lesson_path': source.name, 'progress_seconds': 2}).status_code, 200)
        page = self.client.get('/courses/Course%20A/lesson/lecture.ts').get_data(as_text=True)
        self.assertIn('const savedProgress = 2;', page)
        # Changing the original invalidates its cached copy without changing its lesson ID.
        with source.open('ab') as stream:
            stream.write(b'changed')
        self.assertIsNone(self.cache.ready_path(source))
        self.assertEqual(self.client.get(url).status_code, 404)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_legacy_ts_transcodes_to_h264_aac(self):
        source = self.fixture('old.ts', 'mpeg2video', 'mp2')
        response = self.poll(source.name)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        codecs = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name',
                                          '-of', 'csv=p=0', str(self.cache.ready_path(source))], text=True)
        self.assertEqual(set(codecs.splitlines()), {'h264', 'aac'})

    def test_rejects_nonvideo_and_traversal(self):
        (self.course / 'notes.txt').write_text('notes')
        for name in ('notes.txt', '../secret.ts', '.hidden.ts', 'missing.ts'):
            self.assertEqual(self.client.post(self.api, json={'lesson_path': name}).status_code, 404)
        self.assertEqual(self.client.post(self.api, json={'lesson_path': 'notes.txt', 'retry': 'yes'}).status_code, 400)
        self.assertEqual(self.client.get('/courses/Course%20A/compatible/notes.txt').status_code, 404)
        with self.assertRaises(ValueError):
            create_app({**self.config, 'MEDIA_CACHE_DIR': self.courses / 'cache'})

    def test_conversion_lock_and_failed_job_retry(self):
        first = self.course / 'first.ts'
        second = self.course / 'second.ts'
        first.write_bytes(b'fixture 1')
        second.write_bytes(b'fixture 2')
        entered, release = threading.Event(), threading.Event()
        calls = []

        def convert(source, output):
            calls.append(source)
            if source == first:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test timeout')
                raise RuntimeError('simulated conversion failure')
            output.write_bytes(b'converted fixture')

        with patch('media_compat.shutil.which', return_value='/fake/ffmpeg'), patch.object(MediaCache, '_convert', side_effect=convert):
            self.assertEqual(self.cache.prepare(first), 'preparing')
            try:
                self.assertTrue(entered.wait(5))
                other_worker = MediaCache(self.cache.directory)
                self.assertEqual(other_worker.prepare(second), 'preparing')
                self.assertEqual(other_worker.prepare(first), 'preparing')
                self.assertEqual(calls, [first])
            finally:
                release.set()
            self.assertEqual(self.poll(first.name).status_code, 422)
            self.assertEqual(self.poll(second.name).status_code, 200)
        with patch('media_compat.shutil.which', return_value='/fake/ffmpeg'), patch.object(MediaCache, '_convert', side_effect=lambda src, output: output.write_bytes(b'retried')):
            self.assertEqual(self.poll(first.name, retry=True).status_code, 200)
