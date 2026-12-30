"""Read-only measurements of the actual audio version, never normalization."""
import hashlib
import math
import os
import re
import stat
import subprocess
from . import measurement_cache, worker_runtime
import tempfile
import time
import numpy as np
from django.db import transaction, connections
from . import pcm, metadata_facts, portable_tags, metadata_policy

VERSION='r128-rg2-spectral-v4'
PREVIOUS='r128-rg2-spectral-v3'
GAIN_VERSION='r128-rg2-spectral-v1'  # Unchanged R128 and album projection.
GAIN_KEYS=('replaygain_track_gain','replaygain_track_peak','loudness','true_peak')
MUSIC_KEYS=('bpm','initialkey')
ALBUM_KEYS=('replaygain_album_gain','replaygain_album_peak')


def ffmpeg(path):
    return ['ffmpeg','-nostdin','-v','error','-xerror','-threads','1',
            *pcm.LOCAL_INPUT,'-i',str(path),'-map','0:a:0','-vn','-sn','-dn']


def summary(log,dynamics=None):
    # Use the final integrated summary, never periodic momentary values.
    part=log.rsplit('Summary:',1)
    if len(part)!=2:return {}
    text=part[1]
    def number(pattern):
        match=re.search(pattern,text,re.S)
        if not match:return None
        try:value=float(match[1])
        except ValueError:return None
        return value if math.isfinite(value) else None
    loud=number(r'Integrated loudness:\s*I:\s*([-\d.]+)\s*LUFS')
    peaks=re.findall(r'Peak level dB:\s*([-\d.]+)',log)
    try:sample=float(peaks[-1]) if peaks else None
    except ValueError:sample=None
    if sample is not None and not math.isfinite(sample):sample=None
    true=number(r'True peak:\s*Peak:\s*([-\d.]+)\s*dBFS')
    result={}
    # EBU silence floor is not a usable gain. ReplayGain 2 reference
    # loudness is -18 LUFS; peak is linear full-scale sample amplitude.
    if loud is not None and -70<loud<=10:
        result.update(loudness=loud,replaygain_track_gain=round(-18-loud,2))
    if sample is not None and -150<sample<=30:
        result['replaygain_track_peak']=round(10**(sample/20),8)
    if true is not None and -150<true<=30:result['true_peak']=true
    if dynamics is not None and 'loudness' in result:
        # LRA is a spread of gated short-term loudness, not a DR score.
        lra=number(r'Loudness range:\s*LRA:\s*([-\d.]+)\s*LU')
        low=number(r'LRA low:\s*([-\d.]+)\s*LUFS')
        high=number(r'LRA high:\s*([-\d.]+)\s*LUFS')
        if (lra is not None and low is not None and high is not None and
                -70<low<=high<=10 and lra>=0 and abs(high-low-lra)<=.2):
            dynamics.update(lra_lu=lra,low_lufs=low,high_lufs=high)
    return result


@worker_runtime.decorate('FFmpeg: loudness and gain analysis')
def gain(path,dynamics):
    args=ffmpeg(path)
    args[args.index('-v')+1]='info'
    result=subprocess.run([*args,'-progress','pipe:1','-nostats','-filter_threads','1','-af',
        'asetpts=N/SR/TB,ebur128=peak=sample+true:framelog=verbose,astats=metadata=0:reset=0:measure_perchannel=none:measure_overall=Peak_level','-f','null','-'],
        capture_output=True,timeout=900,check=True)
    times=re.findall(rb'^out_time_us=(\d+)\r?$',result.stdout,re.M)
    # Avoid treating a short clip's zero/default R128 range as evidence.
    if times and int(times[-1])>0:dynamics['duration_us']=int(times[-1])
    enough=bool(times and int(times[-1])>=30_000_000)
    return summary(result.stderr.decode(errors='replace'),dynamics if enough else None)


def octave_pair(a,b):
    return abs(max(a,b)-2*min(a,b))<=3


def pulse(flux,sr,hop,row):
    """Only vote for an isolated pulse. Look beyond the output band for rivals."""
    centered=flux-flux.mean()
    corr=np.correlate(centered,centered,mode='full')[len(centered)-1:]
    row['tempo_status']='Weak or irregular pulse'
    if corr[0]<=1e-12:return None
    scale=60*sr/hop
    peaks=[]
    for i in range(math.floor(scale/360),min(math.ceil(scale/32)+1,len(corr)-1)):
        left,peak,right=corr[i-1:i+2]
        if not (peak>left and peak>=right and peak>=.20*corr[0]):continue
        lag=i+.5*(left-right)/(left-2*peak+right)
        peaks.append((float(peak/corr[0]),float(scale/lag),i))
    peaks.sort(reverse=True)
    best=next((p for p in peaks if 65<=p[1]<=180),None)
    if not best or best[0]<.25:return None
    strength,bpm,index=best
    row.update(candidate=round(bpm,1),pulse_strength=round(strength,3))
    for score,other,i in peaks:
        if abs(index-i)<=2:continue
        # Half/double-time can sit just outside the selectable tempo band.
        # A regular beat naturally repeats after two periods. Outside
        # the selectable band require stronger evidence than that echo.
        threshold=.85 if 65<=other<=180 else 1.10
        if octave_pair(bpm,other) and score>=strength*threshold:
            row.update(tempo_status='Half or double time',rival=round(other,1),octave=True)
            return None
    for score,other,i in peaks:
        if abs(index-i)>2 and 65<=other<=180 and strength<=1.15*score:
            row.update(tempo_status='Competing pulses',rival=round(other,1))
            return None
    row['tempo_status']='Supported'
    row['grouping']=accent_group(flux,scale/bpm)
    return bpm


def accent_group(flux,period):
    """Look for a repeated strong beat in both halves, without inferring meter."""
    # Fit a single pulse grid, then compare phase medians within 2/3/4 beat
    # groups. A uniform pulse or several plausible periods give no evidence.
    grid=np.arange(0,len(flux)-period,period)
    if len(grid)<24:return None
    def beats(phase):
        return flux[np.rint(grid+phase).astype(int).clip(0,len(flux)-1)]
    phase=max(range(math.floor(period)),key=lambda p:float(np.median(beats(p))))
    levels=np.maximum.reduce([beats(phase+d) for d in (-1,0,1)])
    if np.median(levels)<=0:return None
    matches=[]
    for size in (2,3,4):
        cycles=levels[:len(levels)//size*size].reshape(-1,size)
        if len(cycles)<6:continue
        winners=[]
        for half in np.array_split(cycles,2):
            accents=np.median(half,axis=0)
            top=int(np.argmax(accents))
            if accents[top]<=1.25*max(np.delete(accents,top)):break
            if np.mean(np.argmax(half,axis=1)==top)<.75:break
            winners.append(top)
        if len(winners)==2 and winners[0]==winners[1]:matches.append(size)
    return matches[0] if len(matches)==1 else None


def consensus(observations,tempos,keys):
    sections=observations['sections']
    result={}
    required=max(2,observations['active']//2+1)
    observations.update(tempo_votes=len(tempos),key_votes=len(keys),required=required)
    if any(s.get('octave') for s in sections) or any(octave_pair(a,b) for a in tempos for b in tempos):
        tempo='Half-time and double-time pulses compete. No single BPM was chosen.'
    elif tempos and max(tempos)-min(tempos)>3:
        tempo='Supported tempos differ by more than 3 BPM.'
    elif len(tempos)<required:
        tempo='Too few sections have an isolated pulse.'
    else:
        result['bpm']=round(float(np.median(tempos)))
        tempo='Supported sections agree within 3 BPM.'
        accents=[s['grouping'] for s in sections if s.get('grouping')]
        if len(accents)>=required and len(set(accents))==1:
            observations.update(accent_beats=accents[0],accent_votes=len(accents))
    if len(set(keys))>1:
        key='Sections suggest different keys. This can indicate a key change or an ambiguous tonal center.'
    elif len(keys)<required:
        key='Too few sections distinguish one key from nearby alternatives.'
    else:
        result['initialkey']=keys[0]
        key='All supported sections agree on the key.'
    observations.update(tempo_reason=tempo,key_reason=key)
    return result


@worker_runtime.decorate('Sample spectral audio windows')
def spectral_windows(path,sr,duration_us,observations):
    """Bound the combined decoder time and sample budget across all seeks."""
    deadline=time.monotonic()+180
    if not duration_us:
        # A prior gain snapshot can predate recorded decoder duration.
        try:
            output=subprocess.run(['ffprobe','-v','error',*pcm.LOCAL_INPUT,
                '-select_streams','a:0','-show_entries','stream=duration',
                '-of','default=noprint_wrappers=1:nokey=1',str(path)],
                capture_output=True,check=True,timeout=15).stdout
            seconds=float(output.strip())
            if math.isfinite(seconds) and 0<seconds<2**43:
                duration_us=int(seconds*1_000_000)
                observations['duration_source']='stream estimate'
        except (OSError,ValueError,subprocess.SubprocessError):
            pass
    else:
        observations['duration_source']='decoded audio'
    if duration_us:
        observations['duration_s']=round(duration_us/1_000_000,2)
    distributed=bool(duration_us and duration_us>121_000_000)
    if distributed:
        # Leave one second of end margin for codec padding and seeking.
        last=(duration_us-41_000_000)//1000
        starts=(0,last//2,last)
    else:
        starts=(0,)
    observations['sampling']='distributed' if distributed else 'opening' if not duration_us else 'continuous'
    windows=[]
    for start_ms in starts:
        args=ffmpeg(path)
        if start_ms:
            index=args.index('-i')
            args[index:index]=['-ss',f'{start_ms//1000}.{start_ms%1000:03d}']
        remaining=deadline-time.monotonic()
        if remaining<=0:raise ValueError('Spectral decoding deadline exceeded')
        length=40 if distributed else 120
        raw=subprocess.run([*args,'-t',str(length),'-ac','1','-ar',str(sr),
            '-c:a','pcm_f32le','-f','f32le','-'],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            check=True,timeout=remaining).stdout
        audio=np.frombuffer(raw,dtype='<f4')
        if not np.isfinite(audio).all():raise ValueError('Non-finite audio')
        count=min(len(audio)//(20*sr),length//20)
        if distributed and count!=2:
            raise ValueError('Incomplete distributed spectral sample')
        if count<2:return []
        for offset in np.linspace(0,len(audio)-20*sr,count,dtype=int):
            windows.append((round(start_ms/1000+float(offset)/sr,3),audio[offset:offset+20*sr]))
    return windows


@worker_runtime.decorate('Estimate tempo and key')
def estimate(path,observations,duration_us=None):
    sr=11025;hop=256;n=4096
    observations.update(windows=0,active=0,tempo_votes=0,key_votes=0,sections=[])
    windows=spectral_windows(path,sr,duration_us,observations)
    if not windows:return {}
    chroma_ref=np.array([[6.35,2.23,3.48,2.33,4.38,4.09,2.52,5.19,2.39,3.66,2.29,2.88],
                         [6.33,2.68,3.52,5.38,2.60,3.53,2.54,4.75,3.98,2.69,3.34,3.17]])
    profiles=np.array([np.roll(row,i) for row in chroma_ref for i in range(12)])
    profiles-=profiles.mean(axis=1,keepdims=True)
    profiles/=np.linalg.norm(profiles,axis=1,keepdims=True)
    names=['C','C#','D','D#','E','F','F#','G','G#','A','A#','B']
    freq=np.fft.rfftfreq(n,1/sr);valid=(freq>=60)&(freq<=1800)
    notes=np.rint(69+12*np.log2(freq[valid]/440)).astype(int)%12
    w=np.hanning(n); tempos=[];keys=[]
    observations['windows']=len(windows)
    for start,segment in windows:
        row={'start_s':start,'tempo_status':'Insufficient audio','key_status':'Insufficient audio'}
        observations['sections'].append(row)
        power=np.mean(segment.reshape(20,sr).astype(float)**2,axis=1)
        if np.count_nonzero(power>max(1e-10,power.max()*1e-4))<12:continue
        observations['active']+=1
        frames=np.lib.stride_tricks.sliding_window_view(segment,n)[::hop]
        magnitude=np.abs(np.fft.rfft(frames*w,axis=1))
        if np.max(magnitude)<1e-6:continue
        log=np.log1p(magnitude)
        flux=np.maximum(0,np.diff(log,axis=0)).mean(axis=1)
        row['key_status']='Weak tonal evidence'
        tempo=pulse(flux,sr,hop,row)
        if tempo is not None:tempos.append(tempo)
        # Aggregate spectral pitch energy, normalize and compare major/minor
        # profiles. Relative-major/minor ambiguity remains unreported.
        # Equalize energy across frames so a single loud section cannot
        # dominate the key. Subtract the floor of each pitch class.
        energy=np.sqrt(magnitude[:,valid])
        energy/=np.maximum(energy.sum(axis=1,keepdims=True),1e-12)
        chroma=np.bincount(notes,weights=energy.mean(axis=0),minlength=12)
        chroma/=np.maximum(np.bincount(notes,minlength=12),1)
        chroma-=chroma.min()
        if np.count_nonzero(chroma>.15*chroma.max())<3:continue
        chroma-=chroma.mean()
        norm=np.linalg.norm(chroma)
        if norm:
            scores=profiles@(chroma/norm);order=np.argsort(scores)
            row.update(key_score=round(float(scores[order[-1]]),3),
                       key_margin=round(float(scores[order[-1]]-scores[order[-2]]),3))
            if scores[order[-1]]>=.70 and scores[order[-1]]-scores[order[-2]]>=.10:
                k=int(order[-1]);keys.append(names[k%12]+('m' if k>=12 else ''))
                row.update(key=keys[-1],key_status='Supported')
            elif scores[order[-1]]>=.70:row['key_status']='Competing keys'
    result=consensus(observations,tempos,keys)
    if observations['sampling']=='distributed':
        # A single active passage surrounded by silence is weak evidence
        # for a track-wide tag, even if its two adjacent windows agree.
        for field,status,reason in (('bpm','tempo_status','tempo_reason'),('initialkey','key_status','key_reason')):
            regions={i//2 for i,row in enumerate(observations['sections']) if row[status]=='Supported'}
            if field in result and len(regions)<2:
                result.pop(field)
                observations[reason]='Only one part of the track supports this estimate.'
                if field=='bpm':
                    observations.pop('accent_beats',None)
                    observations.pop('accent_votes',None)
    return result


def cached_gain(previous):
    if previous.get('version') not in (GAIN_VERSION,'r128-rg2-spectral-v2',PREVIOUS,VERSION):return {}
    return {k:v for k,v in previous.get('values',{}).items() if k in GAIN_KEYS}


def dynamics_report(values,recorded):
    # These are separate descriptive measurements. Neither is a DR rating
    # and neither should be projected onto a generic DYNAMICRANGE tag.
    result=dict(recorded)
    if 'loudness' in values and 'true_peak' in values:
        ratio=values['true_peak']-values['loudness']
        if math.isfinite(ratio) and ratio>=0:result['plr_db']=round(ratio,1)
    return result


def inspection(snapshot,mode):
    # Do not start a decoder during a GET. Compatible gain data remains
    # useful even when an earlier algorithm supplied the spectral votes.
    if snapshot.get('version')!=VERSION:
        gain_values=cached_gain(snapshot)
        if snapshot.get('version')==PREVIOUS:
            return {'mode':mode,'values':gain_values,'dynamics':snapshot.get('dynamics',{}),
                    'status':'Earlier spectral results withheld. Saved whole-track measurements remain available.'}
        return {'mode':mode,'values':gain_values,
                'status':'Existing loudness or peak data only' if gain_values else 'not yet measured'}
    if mode=='none' and snapshot.get('values'):
        return {**snapshot,'mode':mode,'status':'Showing recorded results with new analysis disabled'}
    if mode=='gain_loudness' and snapshot.get('mode')!='gain_loudness':
        return {**snapshot,'mode':mode,'values':cached_gain(snapshot),'spectral':{},
                'unavailable':[k for k in GAIN_KEYS if k not in snapshot.get('values',{})],
                'status':'Showing recorded gain and loudness only'}
    return snapshot


@worker_runtime.decorate('Measure audio characteristics')
def measure(path,mode,previous=None):
    # Callers supply a snapshot only for the exact same byte asset. R128
    # measurements survive a spectral revision. Never import old music votes.
    previous=previous or {}
    values=cached_gain(previous);errors=[];observations={}
    dynamics=dict(previous.get('dynamics',{})) if previous.get('version') in (PREVIOUS,VERSION) else {}
    if mode=='none':
        if previous.get('version')==VERSION and previous.get('values'):
            return {**previous,'status':'reused existing measurements with new analysis disabled'}
        return {'version':VERSION,'mode':mode,'values':values,
                'status':'reused existing gain measurements' if values else 'disabled'}
    if len(values)!=len(GAIN_KEYS):
        try:
            dynamics={}
            values.update(gain(path,dynamics))
        except (OSError,ValueError,subprocess.SubprocessError):errors.append('gain/loudness unavailable')
    elif not dynamics:
        dynamics['cached_only']=True
    if mode=='full':
        try:
            duration=dynamics.get('duration_us')
            values.update(estimate(path,observations,duration if type(duration) is int and 0<duration<2**63 else None))
        except (OSError,ValueError,subprocess.SubprocessError,MemoryError):
            observations.clear()
            errors.append('spectral estimates unavailable')
    status='; '.join(errors) if errors else 'measured' if values else 'insufficient evidence'
    return {'version':VERSION,'mode':mode,'values':values,'status':status,'spectral':observations,'dynamics':dynamics,
            'unavailable':sorted(set(GAIN_KEYS+(MUSIC_KEYS if mode=='full' else ()))-set(values))}


def persist(asset,result,*,expected_cache=None):
    """Cache under exact byte asset; preserve typed, selected provenance.
    No DB transaction spans analysis. Measurement records don't dirty editions.
    """
    # A replayed pre-upgrade publication journal can still reference an
    # older snapshot. Do not let it displace current spectral evidence.
    if result['mode']=='none' or result.get('version')!=VERSION:return
    from .models import AudioAsset
    with transaction.atomic():
        current=AudioAsset.objects.select_for_update().get(pk=asset.pk)
        existing=current.technical.get('local_measurements',{})
        if expected_cache is not None:
            if current.sha256!=asset.sha256 or current.size!=asset.size:
                raise ValueError('Audio asset changed during measurement')
            if (existing!=expected_cache or
                    current.technical.get('format_family')!=asset.technical.get('format_family')):
                # Another placement or analysis of these bytes finished first.
                asset.technical=current.technical
                return False
        if (result['mode']=='gain_loudness' and existing.get('version')==VERSION
                and existing.get('mode')=='full' and existing.get('spectral')
                and len(cached_gain(existing))==len(GAIN_KEYS)):
            asset.technical=current.technical
            return
        current.technical={**current.technical,'local_measurements':result}
        current.save(update_fields=['technical'])
    asset.technical=current.technical
    for key,value in result['values'].items():
        metadata_facts.record(asset,key,[value],source='local_analysis',rights='allowed',
                              precision='measured' if key not in MUSIC_KEYS else '',
                              confidence=None)


def _available(current,mode):
    if current.get('version')==VERSION and 'unavailable' not in current.get('status',''):
        if current.get('mode')==mode:return current
        if mode=='gain_loudness' and len(cached_gain(current))==len(GAIN_KEYS):
            return inspection(current,mode)
    return None


def _input_binding(asset,path,mode,info):
    if not stat.S_ISREG(info.st_mode) or info.st_size!=asset.size or path.resolve(strict=True)!=path:
        return None
    tools=measurement_cache.source_key(path,asset.sha256,asset.size,
        asset.technical.get('format_family'),'ffmpeg','ffprobe')
    if not tools:
        return None
    return (asset.pk,path,tools,VERSION,mode,info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)


def premeasure(asset,path,mode,check_source):
    """Read a fresh original without saving facts or holding an album lock."""
    current=asset.technical.get('local_measurements',{})
    if mode not in ('gain_loudness','full') or _available(current,mode) is not None:
        return None
    connections.close_all()
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        before=os.fstat(stream.fileno())
        check_source(before)
        binding=_input_binding(asset,path,mode,before)
        if binding is None:
            return None
        with worker_runtime.timing('Verify file contents'):
            if hashlib.file_digest(stream,'sha256').hexdigest()!=asset.sha256:
                return None
        result=measure(path,mode,current)
        after=os.fstat(stream.fileno())
        check_source(after)
        if (binding!=_input_binding(asset,path,mode,after) or
                result.get('version')!=VERSION or result.get('mode')!=mode or
                'unavailable' in result.get('status','')):
            return None
    return binding,current,result


def for_asset(asset,path,mode,*,premeasured=None):
    from .retention import digest
    current=asset.technical.get('local_measurements',{})
    if mode=='none':
        return measure(path,mode,current)
    available=_available(current,mode)
    if available is not None:
        return available
    connections.close_all()
    if premeasured is not None:
        binding,previous,result=premeasured
        if current==previous and binding==_input_binding(asset,path,mode,path.lstat()):
            if digest(path)!=asset.sha256:raise ValueError('Audio changed during measurement')
            if binding==_input_binding(asset,path,mode,path.lstat()):
                if persist(asset,result,expected_cache=previous) is not False:
                    return result
                return for_asset(asset,path,mode)
    result=measure(path,mode,current)
    if digest(path)!=asset.sha256:raise ValueError('Audio changed during measurement')
    persist(asset,result)
    return result


def tag_value(key,value):
    if key.endswith('_gain'):return f'{float(value):+.2f} dB'
    if key.endswith('_peak') and key.startswith('replaygain'):return f'{float(value):.8f}'
    return str(value)


def publication_evidence(manifest):
    # Only count supported estimates, never tags copied from a source or
    # historical analyses built under different voting rules.
    current=[item['measurements'] for item in manifest if item.get('track') and
             (item.get('measurements') or {}).get('version')==VERSION]
    analyzed=[item for item in current if item.get('spectral')]
    return {'analyzed':len(analyzed),
            'tempo':sum('bpm' in item['values'] for item in analyzed),
            'key':sum('initialkey' in item['values'] for item in analyzed),
            'range':sum('lra_lu' in item.get('dynamics',{}) for item in current)}


def apply(plan,result,family,policy,album=None):
    # Version-specific measured values supersede stale inherited data, not
    # manually confirmed catalog facts. Album facts live in the manifest.
    tags=plan['tags']
    values=result.get('values',{})
    spectral=result.get('spectral',{})
    plan['report']['measurements']={
        'status':result['status'],'unavailable':result.get('unavailable',[]),'mode':result['mode'],
        # Keep individual windows in the asset/manifest snapshot only.
        'spectral':{k:v for k,v in spectral.items() if k!='sections'},
        'dynamics':dynamics_report(values,result.get('dynamics',{})),
        'bpm':values.get('bpm'),'key':values.get('initialkey'),
        'enabled':metadata_policy.includes(policy,'analysis')}
    for key,reason in (('bpm','tempo_reason'),('initialkey','key_reason')):
        if (key not in values and key not in plan.get('manual_fields',[]) and spectral.get(reason)
                and key in plan['report'].get('withheld_fields',[])):
            plan['report'].setdefault('field_reasons',{})[key]=spectral[reason]
    if not metadata_policy.includes(policy,'analysis'):return
    if album:plan['report']['album_measurements']='measured complete output set'
    for key,value in {**result.get('values',{}),**(album or {})}.items():
        vals=[tag_value(key,value)]
        if key in plan.get('manual_fields',[]):continue
        report=plan['report']
        if portable_tags.supported(family,key,vals):
            tags[key]=vals
            for bucket in ('unsupported_fields','withheld_fields'):
                if key in report[bucket]:report[bucket].remove(key)
            report.get('field_reasons',{}).pop(key,None)
        else:
            report['unsupported_fields']=sorted(set(report['unsupported_fields'])|{key})
            report.setdefault('field_reasons',{})[key]='No supported measurement tag in this format.'
    plan['report']['text_fields']=len(tags)


@worker_runtime.decorate('Analyse album loudness')
def _album(paths,technical,mode):
    """Integrated ReplayGain 2 for an entire exact output set. Stream
    homogeneous mono/stereo PCM to one R128 analyzer, without an album-sized
    scratch file, gaps, resampling or channel mixing.
    """
    if mode=='none' or not paths:return {}
    rates={(v.get('sample_rate'),v.get('channels')) for v in technical}
    if len(rates)!=1:return {}
    rate,channels=next(iter(rates))
    if not rate or channels not in (1,2):return {}
    with tempfile.TemporaryFile() as log:
        args=['ffmpeg','-nostdin','-v','info','-xerror','-nostats','-filter_threads','1',
              '-f','f32le','-ar',str(rate),'-ac',str(channels),'-i','pipe:0','-af',
              'ebur128=peak=sample+true:framelog=verbose,astats=metadata=0:reset=0:measure_perchannel=none:measure_overall=Peak_level','-f','null','-']
        analyzer=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=log)
        try:
            for path in paths:
                subprocess.run([*ffmpeg(path),'-c:a','pcm_f32le','-f','f32le','-'],
                               stdout=analyzer.stdin,stderr=subprocess.DEVNULL,timeout=900,check=True)
            analyzer.stdin.close()
            if analyzer.wait(timeout=120):return {}
            log.seek(0);values=summary(log.read().decode(errors='replace'))
            if not all(k in values for k in ('replaygain_track_gain','replaygain_track_peak')):return {}
            return {'replaygain_album_gain':values['replaygain_track_gain'],
                    'replaygain_album_peak':values['replaygain_track_peak']}
        except (OSError,ValueError,subprocess.SubprocessError):return {}
        finally:
            if analyzer.poll() is None:analyzer.kill()
            if not analyzer.stdin.closed:analyzer.stdin.close()
            analyzer.wait()


def album(paths,technical,mode):
    try:return _album(paths,technical,mode)
    except (OSError,ValueError,subprocess.SubprocessError):return {}


def _permanent_members(edition,role,config):
    """Database-only snapshot. A verified tag edit preserves the audio key,
    but any observation change during measurement invalidates this attempt.
    """
    import hashlib
    import json
    from .models import Location, Track, MetadataCopy
    from .retention import role_root
    from .upgrades import eligible_lossless
    if edition.local_state not in ('','confirmed') or role not in ('pre-share','jellyfin'):return None
    tracks=list(Track.objects.filter(edition=edition).order_by('disc','position').values_list('pk',flat=True))
    rows=list(Location.objects.filter(track__edition=edition,role=role,
        root=str(role_root(config,role)),present=True).select_related('asset').order_by('track__disc','track__position'))
    if not tracks or [loc.track_id for loc in rows]!=tracks or any(not loc.asset_id for loc in rows):return None
    origins={}
    links=MetadataCopy.objects.filter(track__edition=edition,output_id__in=[loc.asset_id for loc in rows])
    for track,output,source,origin in links.order_by('created_at','pk').values_list(
            'track_id','output_id','source_id','proof__origin_asset'):
        origins.setdefault((track,output),origin or str(source))
    members=[];observations=[]
    for loc in rows:
        asset=loc.asset
        if role=='pre-share' and not eligible_lossless(asset):return None
        origin=origins.get((loc.track_id,asset.pk),str(asset.pk))
        members.append([str(loc.track_id),origin,asset.technical.get('sample_rate'),asset.technical.get('channels')])
        observations.append((loc.pk,loc.generation,loc.relative_path,loc.signature,loc.portable_signature,asset.pk,asset.sha256))
    key=hashlib.sha256(json.dumps([GAIN_VERSION,role,members],separators=(',',':')).encode()).hexdigest()
    return key,observations,rows


def _observed_paths(rows,config):
    from .discovery import checked_path, observation_matches
    from .naming import require_discoverable
    paths=[]
    for loc in rows:
        require_discoverable(loc.relative_path,config)
        path=checked_path(loc,config)
        if not observation_matches(path.stat(),loc.signature,loc.portable_signature):
            raise ValueError('Permanent album member changed')
        paths.append(path)
    return paths


def permanent_album_entry(edition,role,config,mode,*,read_only=False):
    """Return evidence for the complete current role set. The caller holds
    the edition lock for writes. Never hash or analyse audio in a transaction.
    """
    from .models import Edition, MaintenanceEvent
    from .retention import digest
    try:
        row=Edition.objects.get(pk=edition.pk)
        snapshot=_permanent_members(row,role,config)
        if not snapshot:return {}
        key,observations,rows=snapshot
        paths=_observed_paths(rows,config)
        expected={'signature':key,'version':GAIN_VERSION,'role':role,'tracks':len(rows)}
        cache=row.provenance.get('local_album_measurements')
        cached=cache.get(role) if isinstance(cache,dict) else None
        if not isinstance(cached,dict):cached={}
        values=cached.get('values',{})
        if (all(cached.get(k)==v for k,v in expected.items()) and isinstance(values,dict)
                and set(values)==set(ALBUM_KEYS) and all(type(v) in (int,float) and math.isfinite(v) for v in values.values())):
            # Discovery can revise a location while we stat the other tracks.
            row=Edition.objects.get(pk=edition.pk)
            current=_permanent_members(row,role,config)
            if not current or current[:2]!=(key,observations):return {}
            cache=row.provenance.get('local_album_measurements')
            if not isinstance(cache,dict) or cache.get(role)!=cached:return {}
            return {**expected,'values':values}
        if read_only or mode=='none':return {}
        if any(digest(p)!=loc.asset.sha256 for p,loc in zip(paths,rows)):return {}
        connections.close_all()
        values=album(paths,[loc.asset.technical for loc in rows],mode)
        if not values or any(digest(p)!=loc.asset.sha256 for p,loc in zip(paths,rows)):return {}
        _observed_paths(rows,config)
        with transaction.atomic():
            row=Edition.objects.select_for_update().get(pk=edition.pk)
            current=_permanent_members(row,role,config)
            if not current or current[:2]!=(key,observations):return {}
            entry={**expected,'values':values}
            MaintenanceEvent.objects.create(kind='album_local_measurements',state='done',
                details={'edition':str(edition.pk),**entry})
            cache=row.provenance.get('local_album_measurements')
            row.provenance={**row.provenance,'local_album_measurements':{**(cache if isinstance(cache,dict) else {}),role:entry}}
            row.save(update_fields=['provenance'])
        return entry
    except (Edition.DoesNotExist,OSError,ValueError,KeyError,subprocess.SubprocessError):
        return {}


def permanent_album(edition,role,config,mode,*,read_only=False):
    return permanent_album_entry(edition,role,config,mode,read_only=read_only).get('values',{})
