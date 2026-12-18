# Pure format checks extracted from music_match_audio.py (no legacy SQL or filesystem topology).
PCM_CODECS = {'pcm_s16le', 'pcm_s16be', 'pcm_s24le', 'pcm_s24be', 'pcm_s32le', 'pcm_s32be'}
CODECS = PCM_CODECS | {'flac', 'alac', 'ape', 'wavpack', 'wmalossless'}

def lossless_family(ext, codec, container):
    formats=set(str(container).split(','))
    if ext == '.flac' and codec == 'flac' and 'flac' in formats: return 'flac'
    if ext in ('.aif','.aiff','.aifc') and codec in PCM_CODECS and 'aiff' in formats: return 'aiff'
    if ext in ('.wav','.wave') and codec in PCM_CODECS and 'wav' in formats: return 'wav'
    if ext in ('.m4a','.mp4') and codec == 'alac' and 'mov' in formats: return 'alac'
    if ext == '.ape' and codec == 'ape' and 'ape' in formats: return 'ape'
    if ext == '.wv' and codec == 'wavpack' and 'wv' in formats: return 'wavpack'
    if ext == '.wma' and codec == 'wmalossless' and 'asf' in formats: return 'wmalossless'
    return None

def supported_lossy(ext, codec, container):
    fmt=set(str(container).split(','))
    return ((ext=='.mp3' and codec=='mp3' and 'mp3' in fmt) or
            (ext in ('.m4a','.mp4') and codec=='aac' and 'mov' in fmt) or
            (ext=='.aac' and codec=='aac' and 'aac' in fmt) or
            (ext in ('.ogg','.oga','.opus') and codec in ('vorbis','opus') and 'ogg' in fmt) or
            (ext=='.wma' and codec in ('wmav1','wmav2','wmapro','wmavoice') and 'asf' in fmt))

def wavpack_pure(path):
    # Check every block, not merely the first. Hybrid streams may decode without correction.
    import struct
    with path.open('rb') as f:
        count=0; size=path.stat().st_size
        while True:
            pos=f.tell(); h=f.read(32)
            if not h or h.startswith((b'APETAGEX',b'TAG')): return count>0
            if len(h)!=32 or h[:4]!=b'wvpk': return False
            block_size=struct.unpack_from('<I',h,4)[0]+8
            flags=struct.unpack_from('<I',h,24)[0]
            if flags & 8 or block_size<32 or pos+block_size>size: return False
            count+=1; f.seek(pos+block_size)

