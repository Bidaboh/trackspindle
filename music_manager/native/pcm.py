"""Canonical integer PCM evidence, adapted from the previous audio matcher."""
import hashlib
import json
import re
import subprocess
from .formats import lossless_family, supported_lossy, wavpack_pure
EXTENSIONS = {'.flac','.aiff','.aif','.aifc','.wav','.wave','.m4a','.mp4','.ape','.wv','.wma'}
LOSSY_FAMILIES = frozenset({'mp3','aac','ogg','opus','wma'})
LOSSY_NOT_APPLICABLE = 'LOSSY_AUDIO_NOT_APPLICABLE'
PCM_VERSION = 'integer-mono-stereo-s32le-v1'
LOCAL_INPUT = ['-protocol_whitelist','file,pipe','-format_whitelist','flac,mp3,aiff,wav,mov,mp4,m4a,3gp,3g2,mj2,aac,ogg,ape,wv,asf,matroska,webm']

def require(ok, message):
    if not ok:
        raise ValueError(message)

from . import worker_runtime


def command(args, timeout, *, initial_probe=False):
    label = 'FFprobe: inspect stream' if str(args[0]).endswith('ffprobe') else 'FFmpeg: decode audio'
    out = worker_runtime.run(label, subprocess.run, [str(a) for a in args], capture_output=True, text=True, timeout=timeout, result=lambda v: 'Exit OK' if v.returncode == 0 else 'Decoder failed')
    if out.returncode and initial_probe:
        # Preserve the classification failure category used by queue.fail().
        raise RuntimeError('FFprobe failed: ' + out.stderr[-2000:])
    require(out.returncode == 0, 'Audio tool failed: ' + out.stderr[-2000:])
    return out.stdout

def inspect_streams(path, ffprobe, timeout, *, initial=False):
    return json.loads(command([ffprobe, '-v', 'error', *LOCAL_INPUT, '-show_streams',
                               '-show_format', '-of', 'json', path], min(timeout, 30), initial_probe=initial))


def integer_layout(path, ffprobe, timeout, *, probe=None):
    # Do not apply canonical lossless matching to compressed lossy or float PCM.
    if path.suffix.lower() not in EXTENSIONS:
        return None, 'UNSUPPORTED_CONTAINER'
    data = inspect_streams(path, ffprobe, timeout) if probe is None else probe
    streams = [s for s in data['streams'] if s.get('codec_type') == 'audio']
    if len(streams) != 1 or any(s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic') for s in data['streams']):
        return None, 'EXPECTED_ONE_AUDIO_STREAM'
    a = streams[0]
    container = data['format']['format_name']
    extension = path.suffix.lower()
    codec = a.get('codec_name')
    if supported_lossy(extension,codec,container):
        return None, LOSSY_NOT_APPLICABLE
    family = lossless_family(extension,codec,container)
    if family == 'wavpack' and not wavpack_pure(path): return None, 'HYBRID_OR_INVALID_WAVPACK'
    if not family or a.get('sample_fmt') not in ('s16','s16p','s32','s32p'):
        return None, 'UNSUPPORTED_INTEGER_AUDIO'
    # Only mono/stereo, whose order is unambiguous for these formats. Some
    # WAV/AIFF files have no explicit channel mask; use conventional order.
    n = int(a['channels']); rate = int(a['sample_rate'])
    if n not in (1,2) or rate <= 0:
        return None, 'UNSUPPORTED_CHANNELS_OR_RATE'
    layout = 'mono' if n == 1 else 'stereo'
    if a.get('channel_layout') not in (None, '', 'unknown', layout):
        return None, 'UNSUPPORTED_CHANNEL_LAYOUT'
    return dict(version=PCM_VERSION, sample_rate=rate, channels=n, layout=layout), None


@worker_runtime.decorate('Exact lossless PCM fingerprint', lambda v: 'Fingerprint ready' if v[0] else 'Not applicable')
def pcm(path, ffmpeg, ffprobe, timeout=180):
    layout, reason = integer_layout(path, ffprobe, timeout)
    if not layout:
        return None, reason
    # FFmpeg hash muxer streams decoded bytes directly, no PCM temp files.
    # No -ar/-ac, no filters, no dither, no normalization.
    result = command([ffmpeg,'-nostdin','-v','error','-xerror',*LOCAL_INPUT,'-i',path,'-map','0:a:0','-vn','-sn','-dn',
                      '-c:a','pcm_s32le','-f','hash','-hash','sha256','-'], timeout).strip()
    match = re.fullmatch(r'SHA256=([0-9a-fA-F]{64})', result)
    require(match and match[1].lower() != hashlib.sha256(b'').hexdigest(), 'Invalid or empty decoded PCM')
    return dict(layout, pcm_sha256=match[1].lower()), None



def display_reason(analysis):
    # Existing v2 checkpoints used UNSUPPORTED_CONTAINER for valid lossy
    # extensions and UNSUPPORTED_INTEGER_AUDIO for valid lossy MP4/ASF.
    # Present the correct meaning without changing the historical evidence.
    if not isinstance(analysis,dict):
        return ''
    reason=analysis.get('pcm_reason')
    technical=analysis.get('technical') or {}
    if (not analysis.get('canonical_pcm') and technical.get('format_family') in LOSSY_FAMILIES
            and reason in (LOSSY_NOT_APPLICABLE,'UNSUPPORTED_CONTAINER','UNSUPPORTED_INTEGER_AUDIO')):
        return 'Not applicable: exact lossless PCM matching is not performed for native lossy audio.'
    return reason or ''


def key(result):
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest() if result else ''
