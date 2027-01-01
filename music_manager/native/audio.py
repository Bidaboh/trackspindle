"""Read-only audio analysis; scanner output is evidence, not a container guess."""
import hashlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from . import quality, tag_adapter, scanner, pcm, acoustic, worker_runtime, measurement_cache

@worker_runtime.decorate('Inspect audio format and precision', lambda v: 'Format: '+str(v['audio']['format_family']).upper() if v['audio']['format_family'] in ('flac','aiff','wav','alac','wavpack','ape','wmalossless','mp3','aac','ogg','opus','wma') else 'Format inspected')
def classify(path, *, validated_scan=None, decoded_precision=None, probe=None):
    # Only scan_lossless's validated return value can authorize a verdict.
    result = quality.classify_file(path, SimpleNamespace(ffprobe='ffprobe', ffmpeg='ffmpeg',
                                    lossless_verdict=validated_scan['transcode_verdict'] if validated_scan else None,
                                    lossless_codec_guess=validated_scan.get('codec_guess') if validated_scan else None,
                                    scan_validated=validated_scan is not None),
                                    decoded_precision=decoded_precision, probe=probe)
    if validated_scan is not None:
        scanner.validate_audio_parameters(validated_scan,result['audio'])
    result.pop('file', None)
    return result

@worker_runtime.decorate('FLACCheck authenticity scan', lambda v: 'Scan: '+v['transcode_verdict'] if v.get('transcode_verdict') in ('GENUINE','INCONCLUSIVE','SUSPICIOUS','TRANSCODED') else 'Scan returned')
def scan_lossless(path, info, canonical, *, mode='max'):
    family = info['format_family']
    binary = Path('/usr/local/bin/flaccheck')
    if family in ('flac','aiff','wav'):
        result = scanner.scan_file(binary,path,mode=mode)
        scanner.validate_audio_parameters(result,info)
        return result
    if family in ('alac','wavpack','ape','wmalossless') and canonical and info['declared_bit_depth'] in (16,24,32):
        from .erase_paths import temporary_directory
        with temporary_directory(prefix='music-scan-') as folder:
            wav = Path(folder)/'audio.wav'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror',*pcm.LOCAL_INPUT,
                '-i',str(path),'-map','0:a:0','-vn','-sn','-dn','-c:a',
                'pcm_s'+str(info['declared_bit_depth'])+'le','-rf64','auto',str(wav)],check=True,timeout=300)
            normalized,_ = pcm.pcm(wav,'ffmpeg','ffprobe',300)
            if normalized != canonical:
                raise ValueError('Scanner normalization changed decoded audio')
            result = scanner.scan_file(binary,wav,mode=mode)
            scanner.validate_audio_parameters(result,info)
            result['analysis_input'] = {'container':'wav','canonical_pcm':normalized}
            result['path'] = str(path)
            return result
    raise ValueError('Scanner input format or precision not supported')

@worker_runtime.decorate('Exact lossless PCM fingerprint', lambda v: 'Fingerprint ready' if v[0] else 'Not applicable')
def original_pcm(path, probe, previous):
    """One bounded s32le decode for the original. Normalized scanner input stays independent."""
    layout, reason = pcm.integer_layout(path, 'ffprobe', 300, probe=probe)
    if not layout:
        return None, reason, None
    if previous:
        canonical, precision = previous['canonical'], previous['precision']
        if canonical and precision and all(canonical.get(k) == value for k, value in layout.items()):
            return canonical, None, precision
    digest = hashlib.sha256()
    try:
        precision = quality.infer_pcm_precision(path, 'ffmpeg', layout['channels'], pcm_digest=digest)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        # Discard partial results. Use the independent hash and, for an accepted
        # scan, the original separate precision path with its failure reporting.
        canonical, reason = pcm.pcm(path, 'ffmpeg', 'ffprobe', 300)
        return canonical, reason, None
    return (dict(layout, pcm_sha256=digest.hexdigest()), None,
            (layout['sample_rate'], layout['channels'], precision))


@worker_runtime.decorate('Analyse original audio', lambda v: 'Audio analysed')
def analyze(path,config=None,*,check_source=None,reuse=False):
    # Compare the opened file itself with discovery before either hash.
    # A pathname check alone can succeed immediately before a replacement.
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        if check_source:check_source(os.fstat(stream.fileno()))
        digest = worker_runtime.run('Hash original audio file', hashlib.file_digest, stream, 'sha256', result=lambda _: 'Hash calculated').hexdigest()
        if check_source:check_source(os.fstat(stream.fileno()))
        initial = os.fstat(stream.fileno())
    probe = pcm.inspect_streams(path, 'ffprobe', 30, initial=True)
    result = classify(path, probe=probe)
    audio_file, tags, tag_format = worker_runtime.run('Read embedded tags', tag_adapter.read_normalized_tags, path, result=lambda _: 'Tags read')
    for field,claims in tag_adapter.identification_tags(audio_file, tag_format).items():
        tags[field]=tag_adapter._dedupe(tags.get(field,[])+claims)
    # Hash already loaded image bytes only. No image decoder or file lookup.
    covers=[]
    embedded=audio_file.tags
    if embedded is not None and tag_format in ('id3','id3-readonly'):
        covers=[v.data for v in embedded.getall('APIC') if v.type==3]
    elif tag_format=='mp4' and embedded is not None:
        covers=embedded.get('covr',[])
    else:
        covers=[v.data for v in getattr(audio_file,'pictures',[]) if v.type==3]
    cover_hashes=[hashlib.sha256(v).hexdigest() for v in covers[:4] if isinstance(v,bytes) and 0<len(v)<=16777216]
    duration_ms=round(float(audio_file.info.length)*1000)
    from . import space
    mode = 'max' if (config or {}).get('FLACCHECK_DETAILED_ANALYSIS',True) else 'balanced'
    tools = (result['audio']['format_family'], 'ffmpeg', 'ffprobe')
    key = measurement_cache.source_key(path, digest, initial.st_size, *tools) if reuse else None
    cache_key = ('original', key, duration_ms, pcm.PCM_VERSION, acoustic.ALGORITHM,
                 result['audio']['format_family'], result['audio']['sample_rate'],
                 result['audio']['channels'], mode) if key else None
    previous = measurement_cache.read(cache_key)
    scratch=0
    if config and result['audio']['format_family'] in ('alac','wavpack','ape','wmalossless'):
        scratch=space.pcm_bytes({**result['audio'],'duration_ms':duration_ms})
    # Native lossy containers already identified by the classifier were never
    # candidates for lossless PCM hashing. Avoid a redundant probe for these
    # extensions, but preserve the existing stream checks for MP4/ASF.
    if path.suffix.lower() not in pcm.EXTENSIONS and result['audio']['format_family'] in pcm.LOSSY_FAMILIES:
        canonical, pcm_reason, decoded_precision = None, pcm.LOSSY_NOT_APPLICABLE, None
    else:
        canonical, pcm_reason, decoded_precision = original_pcm(path, probe, previous)
    scan = {}
    scan_error = ''
    scan_mode = None
    if result['audio']['format_family'] in quality.LOSSLESS_FORMATS:
        scan_mode = mode
        try:
            with space.reserve(config,scratch=scratch):
                scan = scan_lossless(path,result['audio'],canonical,mode=scan_mode)
            result = classify(path,validated_scan=scan,decoded_precision=decoded_precision,probe=probe)
        except (ValueError, OSError, scanner.ScannerError, subprocess.SubprocessError) as exc:
            scan_error = str(exc)[:2000] or type(exc).__name__
            result['lossless']['scan_status'] = 'FAILED'
            result['lossless']['eligibility_reason'] = 'SCAN_FAILED'
    if previous and previous['fingerprint']:
        fp, fp_reason = previous['fingerprint'], None
    else:
        fp, fp_reason = acoustic.fingerprint(path,'ffmpeg','ffprobe',180,probe=probe)
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        if check_source:check_source(os.fstat(stream.fileno()))
        if worker_runtime.run('Hash original audio file', hashlib.file_digest, stream, 'sha256').hexdigest() != digest:
            raise ValueError('Audio changed during analysis')
        final=os.fstat(stream.fileno())
        if check_source:check_source(final)
    if (key and not previous and not scan_error and (fp or decoded_precision)
            and (not scan_mode or result['lossless']['screen_passed'])
            and initial.st_ctime_ns == final.st_ctime_ns
            and key == measurement_cache.source_key(path, digest, final.st_size, *tools)):
        measurement_cache.remember(cache_key, dict(canonical=canonical, precision=decoded_precision, fingerprint=fp))
    return {'version':2,'identification_metadata_version':1,'cover_hashes':cover_hashes,'sha256':digest,'size':final.st_size,'quality':result,
            'technical':{**result['audio'],'duration_ms':duration_ms},'tags':tags,'tag_format':tag_format,
            'canonical_pcm':canonical,'pcm_reason':pcm_reason,'fingerprint':fp,
            'fingerprint_error':fp_reason,'scanner':scan,'scanner_error':scan_error,'scanner_mode':scan_mode}
