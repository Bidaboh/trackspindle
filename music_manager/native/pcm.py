"""Canonical integer PCM evidence, adapted from the previous audio matcher."""
import hashlib
import json
import re
import subprocess
from .formats import lossless_family, wavpack_pure
EXTENSIONS = {'.flac','.aiff','.aif','.aifc','.wav','.wave','.m4a','.mp4','.ape','.wv','.wma'}
PCM_VERSION = 'integer-mono-stereo-s32le-v1'
LOCAL_INPUT = ['-protocol_whitelist','file,pipe','-format_whitelist','flac,mp3,aiff,wav,mov,mp4,m4a,3gp,3g2,mj2,aac,ogg,ape,wv,asf,matroska,webm']

def require(ok, message):
    if not ok:
        raise ValueError(message)

def command(args, timeout):
    out = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout)
    require(out.returncode == 0, 'Audio tool failed: ' + out.stderr[-2000:])
    return out.stdout

def pcm(path, ffmpeg, ffprobe, timeout=180):
    # Do not apply canonical lossless matching to compressed lossy or float PCM.
    if path.suffix.lower() not in EXTENSIONS:
        return None, 'UNSUPPORTED_CONTAINER'
    data = json.loads(command([ffprobe, '-v', 'error', *LOCAL_INPUT, '-show_streams', '-show_format', '-of', 'json', path], min(timeout, 30)))
    streams = [s for s in data['streams'] if s.get('codec_type') == 'audio']
    if len(streams) != 1 or any(s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic') for s in data['streams']):
        return None, 'EXPECTED_ONE_AUDIO_STREAM'
    a = streams[0]
    formats = set(data['format']['format_name'].split(','))
    family = lossless_family(path.suffix.lower(), a.get('codec_name'), data['format']['format_name'])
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
    # FFmpeg hash muxer streams decoded bytes directly, no PCM temp files.
    # No -ar/-ac, no filters, no dither, no normalization.
    result = command([ffmpeg,'-nostdin','-v','error','-xerror',*LOCAL_INPUT,'-i',path,'-map','0:a:0','-vn','-sn','-dn',
                      '-c:a','pcm_s32le','-f','hash','-hash','sha256','-'], timeout).strip()
    match = re.fullmatch(r'SHA256=([0-9a-fA-F]{64})', result)
    require(match and match[1].lower() != hashlib.sha256(b'').hexdigest(), 'Invalid or empty decoded PCM')
    return dict(version=PCM_VERSION, sample_rate=rate, channels=n, layout=layout,
                pcm_sha256=match[1].lower()), None



def key(result):
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest() if result else ''

