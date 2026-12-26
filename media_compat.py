"""On-demand, seekable MP4 copies of videos that browsers cannot play."""

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from pathlib import Path


LOGGER = logging.getLogger(__name__)
CACHE_VERSION = '1'
# Accept regular local video containers, not playlists, concat scripts or URLs.
INPUT_OPTIONS = ['-protocol_whitelist', 'file', '-format_whitelist',
                 'mpegts,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,asf']


class MediaCache:
    def __init__(self, directory):
        self.directory = Path(directory)

    def cache_path(self, source):
        source = Path(source).resolve()
        stat = source.stat()
        identity = (CACHE_VERSION, str(source), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        key = hashlib.sha256(repr(identity).encode()).hexdigest()
        return self.directory / f'{key}.mp4'

    def ready_path(self, source):
        path = self.cache_path(source)
        return path if path.is_file() and path.stat().st_size > 0 else None

    def prepare(self, source, retry=False):
        """Return immediately; at most one FFmpeg job runs across WSGI workers."""
        source = Path(source).resolve()
        target = self.cache_path(source)
        failure = target.with_suffix('.failed')
        if self.ready_path(source):
            return 'ready'
        self.directory.mkdir(parents=True, exist_ok=True)
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            return 'unavailable'
        if retry:
            failure.unlink(missing_ok=True)
        if failure.exists():
            return 'failed'

        # SQLite provides an OS-backed lock across processes, including on
        # Windows. A worker crash releases it; no permanent "pending" marker.
        lock = sqlite3.connect(self.directory / 'conversion-lock.sqlite3', timeout=0,
                               check_same_thread=False)
        try:
            lock.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            lock.close()
            if (getattr(exc, 'sqlite_errorcode', 0) & 0xFF) in (5, 6) or str(exc) == 'database is locked':
                return 'preparing'
            raise
        try:
            if self.ready_path(source):
                lock.close()
                return 'ready'
            if failure.exists():
                lock.close()
                return 'failed'
            threading.Thread(target=self._convert_locked, args=(source, target, failure, lock),
                             daemon=True, name='offlineu-video-conversion').start()
        except BaseException:
            lock.close()
            raise
        return 'preparing'

    def _convert_locked(self, source, target, failure, lock):
        try:
            # Never serve partial output. Work in a private temp directory on the
            # same filesystem so publishing the finished file is atomic.
            with tempfile.TemporaryDirectory(prefix='.conversion-', dir=self.directory) as work:
                output = Path(work) / 'video.mp4'
                self._convert(source, output)
                if output.stat().st_size == 0:
                    raise ValueError('FFmpeg produced an empty file')
                if self.cache_path(source) == target:
                    os.replace(output, target)
        except Exception:
            LOGGER.exception('Compatible video preparation failed for %s', source)
            try:
                failure.touch()
            except OSError:
                LOGGER.exception('Could not record video conversion failure')
        finally:
            lock.close()

    @staticmethod
    def _convert(source, output):
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', *INPUT_OPTIONS, '-show_entries',
             'stream=codec_type,codec_name,pix_fmt,profile,channels:stream_disposition=attached_pic',
             '-of', 'json', str(source)], capture_output=True, check=True, timeout=30)
        streams = json.loads(probe.stdout)['streams']
        video = next((stream for stream in streams if stream.get('codec_type') == 'video'
                      and not stream.get('disposition', {}).get('attached_pic')), None)
        if video is None:
            raise ValueError('No video stream found')
        audio = next((stream for stream in streams if stream.get('codec_type') == 'audio'), None)
        copy_video = video.get('codec_name') == 'h264' and video.get('pix_fmt') == 'yuv420p'
        copy_audio = audio is None or (audio.get('codec_name') == 'aac' and audio.get('profile') == 'LC' and audio.get('channels', 0) <= 2)

        def run(video_copy, audio_copy):
            command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
                       '-fflags', '+genpts', *INPUT_OPTIONS, '-i', str(source),
                       '-map', '0:V:0', '-map', '0:a:0?', '-sn', '-dn']
            if video_copy:
                command += ['-c:v', 'copy']
            else:
                command += ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22', '-threads', '2',
                            '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2', '-pix_fmt', 'yuv420p']
            command += ['-c:a', 'copy'] if audio_copy else ['-c:a', 'aac', '-b:a', '160k', '-ac', '2']
            command += ['-movflags', '+faststart', '-avoid_negative_ts', 'make_zero', str(output)]
            with tempfile.TemporaryFile() as log:
                result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=log, timeout=7200)
                if result.returncode:
                    log.seek(max(0, log.tell() - 4096))
                    LOGGER.warning('FFmpeg: %s', log.read().decode(errors='replace'))
                    raise subprocess.CalledProcessError(result.returncode, command)

        try:
            run(copy_video, copy_audio)
        except subprocess.CalledProcessError:
            if not (copy_video or (audio is not None and copy_audio)):
                raise
            # Some otherwise compatible streams cannot be muxed directly.
            run(False, False)
