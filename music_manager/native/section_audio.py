"""Bounded local Chromaprint comparisons. No provider payload or placement authority."""
import array
import json
import struct
import subprocess
import sys
from django.db.models import Count, Q
from .acoustic import LOCAL_INPUT
from .models import Fingerprint, FingerprintBand

ALGORITHM = 'chromaprint-sections-v1'
PCM = ['-ar','11025','-ac','1','-f','s16le']


def run(args, payload=None):
    return subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror',*args],
        input=payload, capture_output=True, check=True, timeout=45).stdout


def analyze(path,duration):
    first=sample(path,duration)
    if duration<72000 or first['status'] not in ('Silent section','Insufficient distinct audio'):
        return first
    alternate=sample(path,duration,True)
    if alternate.get('parts'):
        alternate['adaptive']=True
        alternate['status']='Alternate interior windows'
        return alternate
    return first


def sample(path, duration, alternate=False):
    if duration < 6000:
        return {'status':'Too short for section matching'}
    width = min(24000, duration if duration < 30000 else duration//3)
    windows = [('short',0)] if duration < 30000 else [
        ('start',0), ('middle',(duration-width)//2), ('end',duration-width)]
    if alternate:
        width=min(20000,duration//5)
        windows=[(name,(duration-width)*n//10) for name,n in [('early',1),('center',4),('late',9)]]
    parts = {}
    padding = 0
    try:
        for name, start in windows:
            raw = run([*LOCAL_INPUT,'-ss',str(start/1000),'-i',str(path),'-map','0:a:0',
                       '-t',str(width/1000),*PCM,'pipe:1'])
            samples = array.array('h',raw)
            if sys.byteorder != 'little':
                samples.byteswap()
            if abs(len(samples)/11.025-width)>500:
                return {'status':'Incomplete section'}
            active = [i for i in range(0,len(samples),220)
                      if max(map(abs,samples[i:i+220])) > 100]
            if not active:
                return {'status':'Silent section'}
            left = active[0] if name in ('start','short') else 0
            right = min(len(samples),active[-1]+220) if name in ('end','short') else len(samples)
            padding += round((left+len(samples)-right)/11.025)
            fp = run([*PCM,'-i','pipe:0','-f','chromaprint','-algorithm','1',
                      '-fp_format','raw','pipe:1'],raw[left*2:right*2])
            words = [x[0] for x in struct.iter_unpack('<I',fp)]
            if not 24 <= len(words) <= 256 or len(set(words)) < 16:
                return {'status':'Insufficient distinct audio'}
            parts[name] = words
    except (OSError,subprocess.SubprocessError,ValueError,struct.error):
        return {'status':'Section analysis unavailable'}
    return dict(status='Compared locally', parts=parts, duration_ms=duration,
                active_ms=duration-padding, padding_ms=padding)


def bands(data):
    for name, words in data['parts'].items():
        band = 10 + ('short','start','middle','end','early','center','late').index(name)
        yield band, {format(word & 0xfffff,'05x') for word in words[::3]}


def store(asset, data):
    if not data or not data.get('parts'):
        return
    row, created = Fingerprint.objects.get_or_create(asset=asset,algorithm=ALGORITHM,
        defaults=dict(duration_ms=data['active_ms'],raw=json.dumps(data)))
    if created:
        FingerprintBand.objects.bulk_create([
            FingerprintBand(fingerprint=row,band=i,value=value)
            for i, values in bands(data) for value in values])


def similarity(a,b):
    best = 0
    for shift in range(-32,33):
        i,j = max(shift,0), max(-shift,0)
        size = min(len(a)-i,len(b)-j)
        if size >= max(24,.8*max(len(a),len(b))):
            errors = sum((x^y).bit_count() for x,y in zip(a[i:],b[j:]))
            best = max(best,1-errors/(32*size))
    return best


def combine(data, asset_id, prefix):
    if not data or not data.get('parts'):
        return prefix
    query = Q()
    for i,values in bands(data):
        query |= Q(band=i,value__in=values)
    duration = data['active_ms']
    short = 'short' in data['parts']
    tolerance = 500 if short else 3000
    search_margin=tolerance if short else 15000
    ids = (FingerprintBand.objects.filter(query,fingerprint__algorithm=ALGORITHM,
        fingerprint__duration_ms__range=(duration-search_margin,duration+search_margin))
        .exclude(fingerprint__asset_id=asset_id).values('fingerprint_id')
        .annotate(hits=Count('pk')).filter(hits__gte=2).order_by('-hits','fingerprint_id')
        .values_list('fingerprint_id',flat=True)[:48])
    matches = {hit['asset_id']:hit for hit in prefix}
    # Always inspect compatible section records for prefix hits, even
    # where their bucket votes did not reach the independent shortlist.
    for hit in matches.values():
        hit.update(prefix_similarity=hit['similarity'],agreement='Prefix only')
    rows=Fingerprint.objects.filter(Q(pk__in=list(ids)) | Q(asset_id__in=list(matches)),algorithm=ALGORITHM)
    data['partial']=[]
    for row in rows:
        other = json.loads(row.raw)
        scores = {k:similarity(v,other['parts'].get(k,[])) for k,v in data['parts'].items()}
        score = min(scores.values())
        key = str(row.asset_id)
        if set(other['parts'])!=set(data['parts']):
            continue
        if score < (.95 if short else .88) or abs(duration-row.duration_ms)>tolerance:
            strong=[name for name,value in scores.items() if value>=.92]
            if strong and not short:
                data['partial'].append(dict(asset_id=key,sections=strong,
                    difference_ms=duration-row.duration_ms,kind='Boundary difference' if len(strong)==3 else 'Shared excerpt'))
            if key in matches:
                matches[key].update(section_scores=scores,agreement='Sections disagree',
                    active_difference_ms=abs(duration-row.duration_ms),conflicting=True)
            continue
        hit = matches.setdefault(key,dict(asset_id=key,similarity=score,
            duration_difference_ms=abs(data['duration_ms']-other['duration_ms'])))
        hit.update(similarity=score,agreement='Consistent sections',section_scores=scores,active_difference_ms=abs(duration-row.duration_ms))
    return sorted(matches.values(),key=lambda hit:(-hit['similarity'],hit['asset_id']))

