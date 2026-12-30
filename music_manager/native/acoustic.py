"""Indexed candidate selection; acoustic evidence never assigns an edition."""
import base64
import hashlib
import json
import math
import struct
import subprocess
from django.db.models import Count, Q
from .models import Fingerprint, FingerprintBand
from . import pcm as m

LOCAL_INPUT=['-protocol_whitelist','file,pipe','-format_whitelist','flac,mp3,aiff,wav,mov,mp4,m4a,3gp,3g2,mj2,aac,ogg,ape,wv,asf,matroska,webm']
POLICY={'algorithm':1,'prefix_seconds':120,'minimum_seconds':30,'minimum_frames':150,'minimum_distinct_frames':20,'max_offset_frames':64,'min_overlap_fraction':0.85,'minimum_similarity':0.88,'duration_absolute_seconds':3,'duration_relative_fraction':0.03,'version':'chromaprint-prefix-hamming-v1'}

def words(fp):
    raw=base64.b64decode(fp['raw_base64'],validate=True)
    m.require(len(raw)%4==0 and len(raw)//4==fp['frames'] and hashlib.sha256(raw).hexdigest()==fp['raw_sha256'] and 150<=fp['frames']<=2000,'Invalid fingerprint payload')
    return tuple(x[0] for x in struct.iter_unpack('<I',raw))

from . import worker_runtime


@worker_runtime.decorate('FFmpeg / Chromaprint fingerprint', lambda v: 'Fingerprint ready' if v[0] else 'No fingerprint')
def fingerprint(path,ffmpeg,ffprobe,timeout,*,probe=None):
    data=m.inspect_streams(path,ffprobe,timeout) if probe is None else probe
    audio=[s for s in data['streams'] if s.get('codec_type')=='audio']
    if len(audio)!=1:return None,'EXPECTED_ONE_AUDIO_STREAM'
    s=audio[0]
    if int(s.get('channels',0)) not in (1,2):return None,'UNSUPPORTED_CHANNEL_COUNT'
    if s.get('channel_layout') not in (None,'','unknown','mono' if int(s['channels'])==1 else 'stereo'):return None,'UNSUPPORTED_CHANNEL_LAYOUT'
    try:duration=float(s.get('duration') or data['format']['duration'])
    except (KeyError,ValueError,TypeError):return None,'DURATION_UNAVAILABLE'
    if not math.isfinite(duration) or duration<POLICY['minimum_seconds']:return None,'INSUFFICIENT_DURATION'
    result=subprocess.run([ffmpeg,'-nostdin','-v','error','-xerror',*LOCAL_INPUT,'-i',str(path),'-map','0:a:0','-vn','-sn','-dn','-t',str(POLICY['prefix_seconds']),'-ac','1','-ar','11025','-c:a','pcm_s16le','-f','chromaprint','-algorithm',str(POLICY['algorithm']),'-fp_format','raw','-'],capture_output=True,timeout=timeout)
    m.require(result.returncode==0,'Chromaprint failed: '+result.stderr.decode(errors='replace')[-2000:])
    raw=result.stdout
    m.require(len(raw)%4==0 and len(raw)<=8000,'Unexpected raw fingerprint length')
    frames=len(raw)//4
    if frames<POLICY['minimum_frames']:return None,'INSUFFICIENT_FINGERPRINT_FRAMES'
    if len(set(struct.iter_unpack('<I',raw)))<POLICY['minimum_distinct_frames']:return None,'LOW_INFORMATION_FINGERPRINT'
    return {'duration_ms':round(duration*1000),'frames':frames,'raw_base64':base64.b64encode(raw).decode(),'raw_sha256':hashlib.sha256(raw).hexdigest()},None

def compare(a,b):
    d=abs(a['duration_ms']-b['duration_ms'])/1000
    if d>max(POLICY['duration_absolute_seconds'],max(a['duration_ms'],b['duration_ms'])/1000*POLICY['duration_relative_fraction']):return None
    x,y=words(a),words(b); best=None
    for offset in range(-POLICY['max_offset_frames'],POLICY['max_offset_frames']+1):
        i=max(0,-offset);j=max(0,offset);n=min(len(x)-i,len(y)-j)
        if n<max(POLICY['minimum_frames'],math.ceil(POLICY['min_overlap_fraction']*max(len(x),len(y)))):continue
        errors=sum((u^v).bit_count() for u,v in zip(x[i:i+n],y[j:j+n])); score=1-errors/(32*n)
        k=(score,n,-abs(offset),-offset)
        if best is None or k>best[0]:best=(k,{'similarity':score,'overlap_frames':n,'offset_frames':offset,'duration_difference_ms':abs(a['duration_ms']-b['duration_ms'])})
    return best[1] if best and best[1]['similarity']>=POLICY['minimum_similarity'] else None


ALGORITHM = 'chromaprint-prefix-hamming-v1'

def bands(fp, *, probe=False):
    # Leave existing index rows intact. Query all eight possible offsets, with
    # up to 32 additional probes distributed over each non-indexed phase.
    frames=words(fp)
    sampled=list(frames[::8])
    if probe:
        for phase in range(1,8):
            values=frames[phase::8]
            count=min(32,len(values))
            sampled.extend(values[i*len(values)//count] for i in range(count))
    return sorted({(i, format((word >> (16*i)) & 65535, '04x'))
                   for word in sampled for i in (0,1)})


def shortlist(qs, minimum, limit, audit, label):
    # Each fingerprint has a unique (band, value) index row. Repeated keys
    # from overlapping query phases must never multiply its votes.
    ids=list(qs.values('fingerprint_id').annotate(hits=Count('pk')).filter(hits__gte=minimum)
             .order_by('-hits','fingerprint_id').values_list('fingerprint_id',flat=True)[:limit+1])
    if audit is not None:
        audit[label]=dict(limit=limit,compared=min(limit,len(ids)),saturated=len(ids)>limit)
    return ids[:limit]

def store(asset, fp):
    if not fp:
        return
    row, created = Fingerprint.objects.get_or_create(asset=asset, algorithm=ALGORITHM,
        defaults={'raw': json.dumps(fp), 'duration_ms': fp['duration_ms']})
    if created:
        FingerprintBand.objects.bulk_create([FingerprintBand(fingerprint=row, band=i, value=v)
                                              for i,v in bands(fp)], ignore_conflicts=True)

def candidates(fp, asset_id=None, *, audit=None):
    if not fp:
        return []
    keys = bands(fp,probe=True)
    condition = Q()
    for i in (0,1):
        condition |= Q(band=i, value__in=[v for b,v in keys if b==i])
    duration = fp['duration_ms']
    margin = max(3000, int(duration*.04))
    qs = FingerprintBand.objects.filter(condition, fingerprint__algorithm=ALGORITHM,
        fingerprint__duration_ms__range=(max(0,duration-margin), duration+margin))
    if asset_id:
        qs = qs.exclude(fingerprint__asset_id=asset_id)
    ids = shortlist(qs,3,64,audit,'prefix')
    result = []
    for row in Fingerprint.objects.filter(pk__in=ids):
        match = compare(fp, json.loads(row.raw))
        if match:
            result.append({'asset_id':str(row.asset_id), **match})
    return sorted(result,key=lambda v:(-v['similarity'],v['asset_id']))
