"""On-demand, read-only excerpt plots. No catalog or quality decisions."""
import json
import math
import subprocess

import numpy as np
from django.contrib.auth.decorators import login_required
from django.db import connections
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import duplicates, pcm, preview, reviews
from .configuration import effective, ROLES
from .discovery import checked_path
from .models import Control, Location, Review

FFT = 4096
COLUMNS = 240
BANDS = 160


def db(values):
    return np.rint(np.clip(20 * np.log10(np.maximum(values, 1e-6)), -120, 24)).astype(int).tolist()


def plots(samples):
    # All samples contribute to the waveform. Equally spaced Hann windows
    # sample the frequency view without allocating a full-track transform.
    count = len(samples)
    offsets = np.linspace(0, count, min(count, 960), endpoint=False, dtype=int)
    low = np.minimum.reduceat(samples, offsets)
    high = np.maximum.reduceat(samples, offsets)
    width = min(FFT, count)
    window = np.hanning(width)
    scale = 2 / window.sum()
    starts = np.linspace(0, count - width, min(COLUMNS, 1 + (count - width) // 128), dtype=int)
    if len(starts) == 1:
        starts[0] = (count - width) // 2
    bands = np.linspace(0, FFT // 2 + 1, BANDS, endpoint=False, dtype=int)
    peak = np.zeros(FFT // 2 + 1)
    power = np.zeros_like(peak)
    heat = []
    for start in starts:
        bins = np.abs(np.fft.rfft(samples[start:start+width] * window, n=FFT)) * scale
        bins[0] /= 2
        bins[-1] /= 2
        peak = np.maximum(peak, bins)
        power += bins ** 2
        heat.append(db(np.maximum.reduceat(bins, bands)))
    return {'low': low.round(5).tolist(), 'high': high.round(5).tolist(),
            'peak': db(peak), 'rms': db(np.sqrt(power / len(starts))), 'heat': heat,
            'level': float(np.max(np.abs(samples))), 'width': width}


def run(args, fd, timeout):
    return subprocess.run(args, pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout, check=True).stdout


def decode(fd, start, seconds, channel):
    # Keep both tools on the same open file, even across a path replacement.
    source = f'/proc/self/fd/{fd}'
    info = json.loads(run(['ffprobe', '-v', 'error', *pcm.LOCAL_INPUT, '-select_streams', 'a:0',
                           '-show_entries', 'stream=channels,sample_rate,duration:format=duration',
                           '-of', 'json', source], fd, 6))
    stream = info['streams'][0]
    rate, channels = int(stream['sample_rate']), int(stream['channels'])
    if not 0 < rate <= 384000 or not 1 <= channels <= 32 or not 0 <= channel < channels:
        raise ValueError
    duration = None
    for raw in (stream.get('duration'), info.get('format', {}).get('duration')):
        try:
            if math.isfinite(float(raw)) and float(raw) > 0:
                duration = float(raw)
                break
        except (ValueError, TypeError):
            continue
    raw = run(['ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-threads', '1', *pcm.LOCAL_INPUT,
               '-ss', str(start), '-i', source, '-map', '0:a:0', '-vn', '-sn', '-dn',
               '-t', str(seconds), '-af', f'pan=mono|c0=c{channel},atrim=end_sample={int(rate*seconds)}',
               '-ar', str(rate), '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'], fd, 15)
    samples = np.frombuffer(raw, dtype='<f4')
    if len(samples) < 64 or len(samples) > int(rate*seconds) or not np.isfinite(samples).all():
        raise ValueError
    return dict(plots(samples), rate=rate, channels=channels, channel=channel, duration=duration,
                start=start, seconds=len(samples)/rate, fft=FFT)


def error(message, status=409):
    return JsonResponse({'error': message}, status=status)


def review_active(pk):
    return (not Control.objects.get(pk=1).review_sweeping
            and Review.objects.filter(pk=pk, state='pending').exists())


@login_required
@require_POST
@never_cache
def inspect(request, pk, kind, track=None):
    try:
        start = float(request.POST.get('start', '0'))
        seconds = float(request.POST.get('seconds', '5'))
        channel = int(request.POST.get('channel', '0'))
        if not math.isfinite(start) or start < 0 or seconds not in (.25, 1, 5, 10):
            raise ValueError
    except (ValueError, OverflowError):
        return error('Choose a valid start time, window and channel.', 400)
    if not preview._preview_slots.acquire(blocking=False):
        return error('Another preview is running. Try again shortly.', 503)
    try:
        config = effective()
        if kind == 'review':
            if not review_active(pk):
                return error('Review closed or source scan in progress.')
            review = Review.objects.filter(pk=pk, state='pending').first()
            if review is None:
                return error('Review closed. Refresh Reviews and reopen the item if it is still listed.')
            source = reviews.available(review, config, verify=preview.review_candidate)
            if not source:
                reviews.begin_source_sweep()
                return error('Review audio is missing or changed. A source scan is underway. '
                             'Refresh Reviews when it finishes and reopen the review if still listed.')
        else:
            sources = (duplicates.eligible(config).filter(track_id=track) if kind == 'duplicate'
                       else Location.objects.filter(present=True, role__in=ROLES))
            loc = get_object_or_404(sources.select_related('asset'), pk=pk)
            if kind in ('file','duplicate') and 'expected_generation' in request.POST and (
                request.POST.get('expected_generation') != str(loc.generation)
                or request.POST.get('expected_asset') != str(loc.asset_id or '')
                or request.POST.get('expected_track') != str(loc.track_id or '')
                or request.POST.get('expected_signature') != loc.signature
            ):
                return error('Catalog observation changed. Refresh the source before inspecting.')
            expected = loc.asset.sha256 if kind == 'duplicate' else None
            connections.close_all()
            try:
                source = preview.CheckedAudio(checked_path(loc, config), expected, location=loc,
                                              allow_observation=kind == 'file')
            except (OSError, ValueError):
                return error('Source changed. Reconcile before inspecting it.')
        with source:
            if kind == 'review':
                connections.close_all()
            data = decode(source.stream.fileno(), start, seconds, channel)
            try:
                source.check_current()
            except (OSError, ValueError):
                if kind == 'review':
                    reviews.begin_source_sweep()
                    return error('Review audio changed during inspection. Refresh Reviews after the source scan.')
                return error('Audio changed during inspection. Reload the page.')
        if kind == 'review':
            if not review_active(pk):
                return error('Review changed. Reload the page.')
        elif not sources.filter(pk=pk, generation=loc.generation, signature=loc.signature,
                                asset_id=loc.asset_id, track_id=loc.track_id, root=loc.root).exists():
            return error('Catalog location changed. Reload the page.')
        return JsonResponse(data)
    except (OSError, ValueError, OverflowError, KeyError, TypeError, IndexError, subprocess.SubprocessError,
            Location.DoesNotExist):
        return error('Could not decode this excerpt. Check the source, start time, format and channel.')
    finally:
        preview._preview_slots.release()
