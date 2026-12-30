"""Authenticated, read-only browser audio previews with single byte ranges."""
from contextlib import ExitStack
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading

from django.db import connections
from django.http import HttpResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header

from . import retention
from .discovery import checked_path, observation_matches, signature
from .space import require, InsufficientSpace

_preview_slots = threading.BoundedSemaphore(1)
_mime = {
    '.flac': 'audio/flac', '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.aac': 'audio/aac',
    '.wav': 'audio/wav', '.wave': 'audio/wav', '.aiff': 'audio/aiff', '.aif': 'audio/aiff',
    '.ogg': 'audio/ogg', '.oga': 'audio/ogg', '.opus': 'audio/ogg',
}


class CheckedAudio:
    """One open regular file from observation and hash through response close."""

    @classmethod
    def from_location(cls, location, config, expected, *, allow_observation=False):
        # No transaction or open cursor may span path resolution or a full read.
        connections.close_all()
        return cls(checked_path(location, config), expected, location=location,
                   allow_observation=allow_observation)

    def __init__(self, path, expected, *, location=None, allow_observation=False):
        self.path = path
        self.streaming = False
        with ExitStack() as cleanup:
            with retention.open_directory(path.parent) as parent:
                before = retention.entry_info(parent, path.name)
                if not before or not stat.S_ISREG(before.st_mode):
                    raise ValueError('Expected an ordinary audio source')
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                stream = os.fdopen(os.open(path.name, flags, dir_fd=parent), 'rb')
                self.stream = cleanup.enter_context(stream)
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or signature(info) != signature(before):
                raise ValueError('Source changed while opening')
            if location is not None and not observation_matches(
                    info, location.signature, location.portable_signature):
                raise ValueError('Source observation changed')
            if not expected and (location is None or not allow_observation):
                raise ValueError('No recorded source digest')
            self.stamp = signature(info)
            self.size = info.st_size
            os.set_blocking(stream.fileno(), True)
            if expected:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                    raise ValueError('Source bytes changed')
                stream.seek(0)
            self.check_current()
            cleanup.pop_all()

    def check_current(self):
        if (signature(os.fstat(self.stream.fileno())) != self.stamp
                or self.path.resolve(strict=True) != self.path
                or signature(self.path.lstat()) != self.stamp):
            raise ValueError('Audio source changed during preview')

    def close(self):
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None or not self.streaming:
            self.close()

    def __iter__(self):
        # A rename may remove the old name while a listener is seeking.
        # Keep reading the verified file and stop on an in-place change.
        try:
            remaining = self.length
            while remaining:
                chunk = self.stream.read(min(remaining, 256 * 1024))
                if not chunk or signature(os.fstat(self.stream.fileno())) != self.stamp:
                    raise OSError('Audio changed during playback')
                remaining -= len(chunk)
                yield chunk
        finally:
            self.close()

    def response(self, request, config, *, recheck):
        # Check rights and the exact observation after each slow step. Return
        # the web connection before checking the descriptor and encoding.
        conflict = recheck()
        if conflict is not None:
            return conflict
        connections.close_all()
        self.check_current()
        if request.GET.get('compatible') == '1':
            response = _fallback(self, config)
            if response.status_code == 200:
                conflict = recheck()
                if conflict is not None:
                    return conflict
                connections.close_all()
                self.check_current()
            return response
        mime = _mime.get(self.path.suffix.casefold()) or mimetypes.guess_type(self.path.name)[0]
        value = request.headers.get('Range')
        start, end = 0, self.size - 1
        if value:
            try:
                match = re.fullmatch(r'bytes=(\d*)-(\d*)', value)
                if not match or not self.size or not (match[1] or match[2]):
                    raise ValueError
                if match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(end, int(match[2]))
                else:
                    suffix = int(match[2])
                    if suffix <= 0:
                        raise ValueError
                    start = max(0, self.size - suffix)
                if start >= self.size or end < start:
                    raise ValueError
            except ValueError:
                return HttpResponse(status=416, headers={
                    'Content-Range': f'bytes */{self.size}', 'Accept-Ranges': 'bytes',
                    'Cache-Control': 'private, no-store',
                })
        self.stream.seek(start)
        self.length = end - start + 1
        headers = {'Content-Length': str(self.length), 'Accept-Ranges': 'bytes',
                   'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}
        if value:
            headers['Content-Range'] = f'bytes {start}-{end}/{self.size}'
        else:
            headers['Content-Disposition'] = content_disposition_header(False, self.path.name)
        options = dict(status=206 if value else 200, content_type=mime or 'application/octet-stream',
                       headers=headers)
        if request.method == 'HEAD':
            return HttpResponse(**options)
        # Django registers the iterable's close() even on disconnect before
        # the first chunk. Transfer ownership only after a successful handoff.
        response = StreamingHttpResponse(self, **options)
        self.streaming = True
        return response


def review_candidate(path, expected):
    """Preserve normal source selection if one held or permanent copy is stale."""
    connections.close_all()
    try:
        return CheckedAudio(path, expected)
    except (OSError, ValueError):
        return None


def observation_current(locations, location):
    """Recheck the pinned file against the caller's current eligible rows."""
    if location.asset_id:
        locations = locations.filter(asset__sha256=location.asset.sha256)
    return locations.filter(pk=location.pk, present=True, generation=location.generation,
        asset_id=location.asset_id, track_id=location.track_id, signature=location.signature,
        portable_signature=location.portable_signature, role=location.role,
        root=location.root, relative_path=location.relative_path).exists()


def _fallback(source, config):
    """Encode a bounded compatible excerpt from the same verified file."""
    if not _preview_slots.acquire(blocking=False):
        return HttpResponse('Preview encoder busy; try again shortly', status=503)
    try:
        require(Path(tempfile.gettempdir()), 4 * 1024 * 1024, config)
        fd = source.stream.fileno()
        with tempfile.TemporaryFile() as out:
            args = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file,pipe',
                    '-i', f'/proc/self/fd/{fd}', '-map', '0:a:0', '-vn', '-sn', '-dn',
                    '-t', '90', '-ac', '2', '-ar', '44100', '-c:a', 'libmp3lame',
                    '-b:a', '128k', '-f', 'mp3', 'pipe:1']
            subprocess.run(args, pass_fds=(fd,), stdout=out, stderr=subprocess.DEVNULL,
                           timeout=45, check=True)
            out.seek(0)
            body = out.read(4 * 1024 * 1024 + 1)
        if not body or len(body) > 4 * 1024 * 1024:
            return HttpResponse('Preview unavailable', status=409)
        source.check_current()
        response = HttpResponse(body, content_type='audio/mpeg')
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    except (OSError, subprocess.SubprocessError, InsufficientSpace):
        return HttpResponse('Unable to decode preview', status=409)
    finally:
        _preview_slots.release()
