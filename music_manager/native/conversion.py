"""Pure publication audio and tag routines adapted from the previous engine."""
import array
import hashlib
import json
import os
import stat
import selectors
import time
from contextlib import nullcontext
import subprocess
from . import worker_runtime
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

def require(ok,message):
    if not ok:
        raise ValueError(message)

PROFILES = {'aiff-24bit':('aiff',24,None), 'aiff-16bit':('aiff',16,None),
            'flac-24bit':('flac',24,None), 'flac-16bit':('flac',16,None),
            'mp3-320kbps':('mp3',None,320), 'mp3-128kbps':('mp3',None,128)}

@worker_runtime.decorate('FFprobe: inspect output stream')
def probe(path, binary):
    r=subprocess.run([str(binary),'-v','error','-protocol_whitelist','file,pipe','-show_streams','-show_format','-of','json',str(path)],capture_output=True,text=True,timeout=90,check=True)
    data=json.loads(r.stdout); streams=[s for s in data['streams'] if s['codec_type']=='audio']
    require(len(streams)==1,'Expected exactly one audio stream: '+str(path))
    s=streams[0]; codec=s['codec_name']; fmt=data['format']['format_name']
    def numeric(value):
        return int(value) if value not in (None,'','N/A') else 0
    depth=numeric(s.get('bits_per_raw_sample')) or numeric(s.get('bits_per_sample'))
    # FFprobe may report zero in bits_per_raw_sample. Fall back to bits_per_sample.
    if not depth:depth=numeric(s.get('bits_per_sample'))
    return {'codec':codec,'container':fmt,'declared_bit_depth':depth or None,'sample_rate':int(s['sample_rate']),'channels':int(s['channels']), 'audio_bitrate_bps':numeric(s.get('bit_rate'))}

def compatibility(pid, source):
    codec,depth,bitrate=PROFILES[pid]; effective=source['effective_bit_depth']; declared=source['declared_bit_depth']; rate=source['sample_rate']; channels=source['channels']
    result={'codec':codec,'bit_depth':depth,'bitrate_kbps':bitrate,'target_sample_rate':rate,'target_channels':channels,'precision_reduction':False,'dither_required':False,'resample_required':False}
    if not all(type(n) is int and n>0 for n in (effective,rate,channels)) or effective<16 or rate<44100:
        return {**result,'action':'INCOMPATIBLE','reason':'INVALID_SOURCE_PARAMETERS'}
    if declared and (type(declared) is not int or declared<effective):
        return {**result,'action':'INCOMPATIBLE','reason':'INCONSISTENT_PRECISION'}
    if codec=='mp3':
        if channels not in (1,2):return {**result,'action':'INCOMPATIBLE','reason':'MP3_REQUIRES_MONO_OR_STEREO_NO_AUTOMATIC_DOWNMIX'}
        target=rate if rate in (44100,48000) else (44100 if rate%44100==0 else 48000)
        return {**result,'action':'TRANSCODE','reason':'LOSSY_ENCODE_FROM_ELIGIBLE_LOSSLESS_SOURCE','target_sample_rate':target,'resample_required':target!=rate}
    if effective<depth:return {**result,'action':'INCOMPATIBLE','reason':'SOURCE_PRECISION_BELOW_PROFILE_TARGET'}
    # AIFF output is canonical signed big-endian PCM. Do not hardlink AIFC little-endian or padded PCM at a mismatched declared depth.
    match=source['family']==codec and declared==depth and (codec!='aiff' or (source['codec']==f'pcm_s{depth}be' and Path(source.get('path','source.aiff')).suffix.lower()=='.aiff'))
    return {**result,'action':'HARDLINK' if match else 'TRANSCODE', 'reason':'SOURCE_ALREADY_MATCHES_AUDIO_PROFILE' if match else 'FORMAT_OR_DECLARED_PRECISION_CONVERSION_REQUIRED','precision_reduction':bool(declared and declared>depth),'dither_required':effective>depth}

def catalog_plan(pid,location):
    """Project the worker's compatibility rules without probing or opening files."""
    from .upgrades import eligible_lossless
    asset=location.asset
    if not eligible_lossless(asset):
        return {'action':'INCOMPATIBLE','reason':'LOSSLESS_EVIDENCE_REQUIRED'}
    t=asset.technical
    source={key:t.get(key) for key in ('codec','sample_rate','channels','effective_bit_depth','declared_bit_depth')}
    plan=compatibility(pid,{**source,'family':t.get('format_family'),'path':location.relative_path})
    if plan['action']!='INCOMPATIBLE' and pid not in asset.quality.get('profiles',{}).get('resolution_compatible',[]):
        return {**plan,'action':'INCOMPATIBLE','reason':'PROFILE_NOT_CONFIRMED'}
    return plan


def explanation(plan):
    if plan['action']=='INCOMPATIBLE':
        return {
            'SOURCE_PRECISION_BELOW_PROFILE_TARGET':f"requires at least {plan.get('bit_depth')} effective bits",
            'MP3_REQUIRES_MONO_OR_STEREO_NO_AUTOMATIC_DOWNMIX':'MP3 requires mono or stereo, with no automatic downmix',
            'INVALID_SOURCE_PARAMETERS':'missing or insufficient precision, rate or channel count',
            'INCONSISTENT_PRECISION':'effective precision exceeds declared depth',
            'LOSSLESS_EVIDENCE_REQUIRED':'lossless eligibility is unconfirmed',
            'PROFILE_NOT_CONFIRMED':'profile eligibility is unconfirmed',
        }[plan['reason']]
    if plan['codec']=='mp3':
        return f"MP3 at {plan['target_sample_rate']} Hz" + (' with resampling' if plan['resample_required'] else '')
    if plan['action']=='HARDLINK':return 'audio already matches'
    if plan['dither_required']:return f"reduce to {plan['bit_depth']} bits with dither"
    if plan['precision_reduction']:return 'remove padding and preserve decoded samples'
    return 'convert format and preserve decoded samples'


def output_issue(plan,info):
    """A reusable derivative must still meet the requested audio profile."""
    codec=plan['codec']
    depth=plan['bit_depth']
    expected=f'pcm_s{depth}be' if codec=='aiff' else codec
    if info.get('codec')!=expected or info.get('container')!=codec:
        return 'Output codec or container differs from the profile'
    if info.get('sample_rate')!=plan['target_sample_rate'] or info.get('channels')!=plan['target_channels']:
        return 'Output sample rate or channel count differs from the profile'
    if depth and info.get('declared_bit_depth')!=depth:
        return 'Output precision differs from the profile'
    return ''


def asf_picture(value):
    raw=bytes(value.value);require(5<len(raw)<=32*1024*1024,'Invalid ASF picture size')
    typ=raw[0];size=int.from_bytes(raw[1:5],'little');pos=5;strings=[]
    for _ in range(2):
        start=pos
        while pos+2<=len(raw) and raw[pos:pos+2]!=b'\0\0':pos+=2
        require(pos+2<=len(raw) and pos-start<=8192,'Malformed ASF picture text')
        strings.append(raw[start:pos].decode('utf-16le'));pos+=2
    mime,desc=strings;img=raw[pos:]
    signatures={'image/jpeg':(b'\xff\xd8',),'image/png':(b'\x89PNG\r\n\x1a\n',),
                'image/gif':(b'GIF87a',b'GIF89a'),'image/bmp':(b'BM',)}
    valid=(img.startswith(signatures.get(mime,())) or
           (mime=='image/webp' and img[:4]==b'RIFF' and img[8:12]==b'WEBP'))
    require(typ<=20 and size==len(img)>0 and valid,'Unsupported ASF picture payload')
    return dict(data=img,mime=mime,type=typ,desc=desc,width=0,height=0,depth=0,colors=0)

@worker_runtime.decorate('FFmpeg: convert or verify audio')
def command(args,timeout=3600,*,pass_fds=()):
    return subprocess.run(list(map(str,args)),capture_output=True,check=True,timeout=timeout,pass_fds=pass_fds)

def pcm_summary(path, ffmpeg):
    """Bound memory and enforce the same wall timeout even on a stalled pipe."""
    args = [str(ffmpeg), '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist',
            'file,pipe', '-i', str(path), '-map', '0:a:0', '-vn', '-sn', '-dn',
            '-c:a', 'pcm_s32le', '-f', 's32le', 'pipe:1']
    digest = hashlib.sha256()
    size = 0
    deadline = time.monotonic() + 3600
    with selectors.DefaultSelector() as ready, subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            ready.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not ready.select(remaining):
                    raise subprocess.TimeoutExpired(args, 3600)
                block = os.read(proc.stdout.fileno(), 262144)
                if not block:
                    break
                size += len(block)
                digest.update(block)
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise subprocess.CalledProcessError(proc.returncode, args)
        finally:
            if proc.poll() is None:
                proc.kill()
    require(size > 0 and size % 4 == 0, 'Empty or truncated PCM')
    return size // 4, digest.hexdigest()


def pcm_file(path,out,ffmpeg):
    command([ffmpeg,'-nostdin','-v','error','-xerror','-n','-protocol_whitelist','file,pipe','-i',path,'-map','0:a:0','-vn','-sn','-dn','-c:a','pcm_s32le','-f','s32le',out])
    require(out.stat().st_size>0 and out.stat().st_size%4==0,'Empty or truncated PCM')
    return out.stat().st_size//4

def compare_reduced(source,out,depth):
    require(source.stat().st_size==out.stat().st_size,'PCM sample count differs')
    unit=1<<(32-depth);max_error=0;total=0
    with source.open('rb') as a,out.open('rb') as b:
        while True:
            x=a.read(262144);y=b.read(262144)
            if not x:break
            u=array.array('i');v=array.array('i');u.frombytes(x);v.frombytes(y)
            if sys.byteorder!='little':u.byteswap();v.byteswap()
            for s,t in zip(u,v):
                require(t%unit==0,'Output not on target precision grid')
                max_error=max(max_error,abs(s-t));total+=1
    require(max_error<=2*unit,'Precision reduction error exceeds two target LSBs')
    return {'method':'SAMPLEWISE_QUANTIZATION_ERROR_BOUND','samples':total,'max_error_target_lsb':max_error/unit,'limit_target_lsb':2}

def mp3_frames(path,bitrate,rate):
    # Generated MPEG-1 Layer III streams only. Skip a leading ID3v2 tag and
    # allow a trailing ID3v1 tag; require every MPEG frame to match the target.
    table=(0,32,40,48,56,64,80,96,112,128,160,192,224,256,320,0)
    rates=(44100,48000,32000,0);count=0
    with path.open('rb') as f:
        head=f.read(10);require(len(head)==10,'Truncated MP3')
        if head[:3]==b'ID3':
            require(head[3] in (3,4) and all(x<128 for x in head[6:10]),'Invalid ID3 header')
            size=0
            for x in head[6:10]:size=(size<<7)|x
            f.seek(10+size+(10 if head[3]==4 and head[5]&16 else 0))
        else:f.seek(0)
        end=path.stat().st_size
        while f.tell()<end:
            start=f.tell();h=f.read(4)
            if h[:3]==b'TAG' and end-start==128:break
            require(len(h)==4,'Truncated MPEG frame header')
            n=int.from_bytes(h,'big');require(n>>21==0x7ff and (n>>19)&3==3 and (n>>17)&3==1,'Not an MPEG-1 Layer III frame')
            br=table[(n>>12)&15];sr=rates[(n>>10)&3]
            require(br==bitrate and sr==rate,'MP3 frame bitrate/sample rate mismatch')
            length=144000*br//sr+((n>>9)&1);require(start+length<=end,'Truncated MPEG frame')
            f.seek(start+length);count+=1
    require(count>0,'No MPEG audio frames');return count

@worker_runtime.decorate('Convert publication audio')
def convert(source,out,plan,ffmpeg,*,private_fd=None):
    args=[ffmpeg,'-nostdin','-v','error','-xerror','-n','-protocol_whitelist','file,pipe','-i',source,'-map','0:a:0','-vn','-sn','-dn','-map_metadata','-1','-map_chapters','-1']
    codec=plan['codec'];depth=plan['bit_depth']
    if codec=='mp3':args+=['-c:a','libmp3lame','-b:a',f"{plan['bitrate_kbps']}k",'-ar',str(plan['target_sample_rate']),'-write_xing','1']
    else:
        if plan['dither_required']:args+=['-af',f"aresample=osf={'s16' if depth==16 else 's32'}:output_sample_bits={depth}:dither_method=triangular"]
        if codec=='flac':args+=['-c:a','flac','-sample_fmt','s16' if depth==16 else 's32','-bits_per_raw_sample',str(depth),'-compression_level','8']
        else:args+=['-c:a',f'pcm_s{depth}be']
    if private_fd is not None:
        # The only writable target is our exclusive, already-open empty file.
        info = os.fstat(private_fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0
                and os.path.samestat(info, Path(out).lstat()), 'Unsafe private conversion target')
        args[args.index('-n')] = '-y'
        args += ['-f', codec, f'/proc/self/fd/{private_fd}']
        command(args, pass_fds=(private_fd,))
    else:
        args.append(out)
        command(args)
    return list(map(str,args))

@worker_runtime.decorate('Verify converted audio')
def verify_audio(source,out,src,plan,ffmpeg,ffprobe,work,*,facts=None,timing=None):
    info=probe(out,ffprobe);codec=plan['codec'];depth=plan['bit_depth']
    if issue:=output_issue(plan,info):raise ValueError(issue)
    if plan['dither_required']:
        # Error bounds need corresponding samples, not just equal hashes.
        with tempfile.TemporaryDirectory(prefix='pcm-',dir=work) as d:
            a=Path(d)/'source.pcm';b=Path(d)/'output.pcm'
            pcm_file(source,a,ffmpeg)
            nb=pcm_file(out,b,ffmpeg)
            evidence=compare_reduced(a,b,depth)
    else:
        if facts is None:
            facts = {}
        if 'pcm' not in facts:
            facts['pcm'] = pcm_summary(source, ffmpeg)
        elif timing:
            timing.add('source_decodes_saved')
        na, expected = facts['pcm']
        nb, actual = pcm_summary(out, ffmpeg)
        if codec=='mp3':
            frames=mp3_frames(out,plan['bitrate_kbps'],info['sample_rate'])
            duration_error=abs(na/src['channels']/src['sample_rate']-nb/info['channels']/info['sample_rate'])
            require(duration_error<=2304/info['sample_rate'],'MP3 decoded duration mismatch')
            evidence={'method':'FULL_DECODE_FRAME_CBR_AND_DURATION','mpeg_frames':frames,'duration_error_seconds':duration_error}
        else:
            require(na==nb and expected==actual,'Lossless decoded PCM mismatch')
            evidence={'method':'EXACT_S32LE_PCM_EQUALITY','pcm_sha256':expected,'samples':na}
    # The full output PCM was already decoded for verification. Store its
    # duration without probing again or borrowing the source's duration.
    info['duration_ms'] = round(nb * 1000 / (info['channels'] * info['sample_rate']))
    return {'probe':info,'audio_verification':evidence}


def build(source,out,technical,profile,tag_plan,work,policy,analysis_mode,*,stage_inode,independent=False,facts=None,timing=None):
    from . import portable_tags, metadata, output_metadata, measurements
    if facts is None:
        facts = {}
    if 'probe' not in facts:
        facts['probe'] = probe(source,'ffprobe')
    elif timing:
        timing.add('probes_saved')
    info = facts['probe']
    effective=technical.get('effective_bit_depth')
    require(effective and info['declared_bit_depth'] and effective<=info['declared_bit_depth'] and info['sample_rate']==technical['sample_rate'] and info['channels']==technical['channels'],'Permanent source parameters changed')
    src={**info,'family':technical['format_family'],'effective_bit_depth':effective,'path':str(source)}
    plan=compatibility(profile,src)
    require(plan['action']!='INCOMPATIBLE',plan['reason'])
    desired=tag_plan['tags']
    require(desired.get('artist') or tag_plan.get('unknown_local_credit'), 'Missing publication artist')
    require(all(desired.get(k) for k in ('title','album','albumartist','tracknumber','discnumber','lossless_check')),'Incomplete portable publication metadata')
    require(desired['lossless_check'] in ([['NOT_APPLICABLE']] if profile.startswith('mp3')
            else [['TRUE'],['INCONCLUSIVE']]),'Publication quality marker does not match output profile')
    family='vorbis' if profile.startswith('flac') else 'id3'
    edited = None
    if plan['action']=='HARDLINK':
        # Same codec, samples and declared resolution. Never encode merely
        # to update text. A link is safe only when the existing tags match.
        measured=measurements.measure(source,analysis_mode)
        measurements.apply(tag_plan,measured,family,policy)
        if not independent and output_metadata.matches(source,tag_plan):
            os.link(source,out,follow_symlinks=False)
        else:
            before=metadata.proof(source)
            created = output_metadata.private_copy(source, out, stage_inode)
            with output_metadata.private_edit(out, created, stage_inode) as pinned:
                output_metadata.write(pinned, tag_plan)
                edited = pinned.stat()
            require(metadata.proof(out)==before,'Tag-only publication changed audio')
    else:
        with output_metadata.create_private(out, stage_inode) as stream:
            convert(source,out,plan,'ffmpeg',private_fd=stream.fileno())
            created = os.fstat(stream.fileno())
            output_metadata.check_private(out, created, stage_inode)
        measured=measurements.measure(out,analysis_mode)
        measurements.apply(tag_plan,measured,family,policy)
        with output_metadata.private_edit(out, created, stage_inode) as pinned:
            output_metadata.write(pinned, tag_plan)
            edited = pinned.stat()
    with timing.measure('verification') if timing else nullcontext():
        evidence=verify_audio(source,out,src,plan,'ffmpeg','ffprobe',work,facts=facts,timing=timing)
    require(output_metadata.matches(out,tag_plan),'Publication portable metadata read-back failed')
    evidence['text_fields_verified']=len(desired)
    return {'technical':{**evidence['probe'],'format_family':plan['codec'],'effective_bit_depth':plan['bit_depth'],
        'bit_depth':plan['bit_depth']},'evidence':evidence,'metadata_report':tag_plan['report'],
        'metadata_signature':tag_plan['signature'],'measurements':measured}, edited
