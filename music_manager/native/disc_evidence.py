"""Local, bounded sidecar hints. Referenced files are never opened."""
import os
from pathlib import Path
import re
import stat
from . import discovery
from .metadata_fields import safe_display

LIMIT = 512*1024
DISC_ID = re.compile(r'[A-Za-z0-9._]{27}-')


def basename(value):
    value = value.strip().removeprefix('./')
    if value in ('', '.', '..') or value.startswith('~') or any(c in value for c in '/\\:\x00'):
        raise ValueError
    return value


def playlist(lines, target):
    names = [basename(line) for line in lines if line and not line.startswith('#')]
    if names.count(target)==1:
        return dict(source='Playlist', position=names.index(target)+1, count=len(names))


def cue(lines, target):
    selected = False
    hits = []
    seen = set()
    current = None
    details = {}
    tracks=[]
    for line in lines:
        if line.upper().startswith('FILE '):
            match = re.fullmatch(r'FILE\s+(?:"([^"]+)"|(\S+))\s+\w+', line, re.I)
            if not match:
                raise ValueError
            current = None
            selected = basename(match[1] or match[2]) == target
        elif match := re.fullmatch(r'TRACK\s+([0-9]{1,3})\s+AUDIO',line,re.I):
            position = int(match[1])
            if not position or position in seen or position>99:
                raise ValueError
            seen.add(position)
            current = position
            if selected:
                hits.append(position)
                details={}
                tracks.append(details)
        elif re.match(r'^(?:FILE|TRACK)\b',line,re.I):
            raise ValueError
        elif selected and current and (hit := re.fullmatch(
                r'(TITLE|PERFORMER|ISRC|INDEX\s+01)\s+(.+)',line,re.I)):
            key = hit[1].lower().split()[0]
            value = hit[2].strip('"')
            if key in details:
                raise ValueError
            if key=='index':
                stamp = re.fullmatch(r'(\d{1,3}):([0-5]\d):(\d\d)',value)
                if not stamp or int(stamp[3])>=75:
                    raise ValueError
                value = (int(stamp[1])*60+int(stamp[2]))*75+int(stamp[3])
            elif key=='isrc':
                if not re.fullmatch(r'[A-Z]{2}[A-Z0-9]{3}[0-9]{7}',value.upper()):
                    raise ValueError
                value = value.upper()
            else:
                value = safe_display(value[:200])
            details[key] = value
    if len(hits)==1:
        return dict(source='CUE',position=hits[0],count=len(seen),**details,
                    structured='index' in details and seen==set(range(1,len(seen)+1)))
    if hits:
        indexes=[t.get('index') for t in tracks]
        if all(isinstance(v,int) for v in indexes) and indexes==sorted(set(indexes)):
            return dict(source='Multi-track CUE',position=hits[0],count=len(hits),
                        image=True,indexes=indexes,tracks=tracks)
        raise ValueError


def extraction(lines,target):
    # Accept only a contiguous EAC sector table explicitly linked by basename.
    rows, files, checks = [], {}, {}
    current = 0
    if not any(line.lower()=='toc of the extracted cd' for line in lines):
        return None
    for line in lines:
        parts = [p.strip() for p in line.split('|')]
        if len(parts)==5 and parts[0].isdecimal():
            number,start,end = map(int,(parts[0],parts[3],parts[4]))
            if number!=len(rows)+1 or number>99 or start<0 or end<start or (
                    rows and start!=rows[-1][1]+1) or end>500000:
                raise ValueError
            rows.append((start,end))
        elif hit := re.fullmatch(r'Track\s+([0-9]{1,2})',line,re.I):
            current=int(hit[1])
        elif line.lower().startswith('filename ') and current:
            if current in files:
                raise ValueError
            files[current]=basename(line[9:])
        elif current and (hit := re.fullmatch(r'(Test|Copy) CRC\s+([A-F0-9]{8})',line,re.I)):
            values = checks.setdefault(current,{})
            if hit[1].lower() in values:
                raise ValueError
            values[hit[1].lower()] = hit[2].upper()
    if rows and set(files)==set(range(1,len(rows)+1)) and list(files.values()).count(target)==1:
        number=next(k for k,v in files.items() if v==target)
        pair=checks.get(number,{})
        return dict(source='Extraction log',position=number,
                    crc=('agree' if pair['test']==pair['copy'] else 'differ') if len(pair)==2 else '',
                    track_ms=round((rows[number-1][1]-rows[number-1][0]+1)*1000/75),
                    offsets=[a+150 for a,b in rows], sectors=rows[-1][1]+151, count=len(rows))


def collect(job, config, path, tags):
    ids = {s for key in ('musicbrainz_discid','discid') for s in tags.get(key,[]) if DISC_ID.fullmatch(s)}
    result = dict(ids=sorted(ids), claims=[], skipped=0, incomplete=False)
    result['enabled']=config.get('IDENTIFY_SIDECARS',True)
    if not result['enabled']:
        return result
    directory = None
    try:
        if job.location.role == 'hold' or path != Path(job.location.root)/job.location.relative_path:
            result['held']=True
            return result
        if path != discovery.checked_path(job.location,config):
            raise ValueError
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        directory = os.open('/', flags)
        for part in path.parent.parts[1:]:
            if part in ('.','..'):
                raise ValueError
            child = os.open(part,flags,dir_fd=directory)
            os.close(directory)
            directory = child
        remaining = 2*1024*1024
        parsers = {'.cue':cue,'.m3u':playlist,'.m3u8':playlist,'.log':extraction}
        names = []
        with os.scandir(directory) as entries:
            for i,entry in enumerate(entries):
                if i>=4096 or len(names)>=32:
                    result['incomplete']=True
                    break
                if not entry.name.startswith('.') and Path(entry.name).suffix.lower() in parsers:
                    names.append(entry.name)
        for name in sorted(names):
            try:
                before = os.stat(name,dir_fd=directory,follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode) or before.st_size>min(LIMIT,remaining):
                    raise ValueError
                fd = os.open(name,os.O_NOFOLLOW|os.O_RDONLY|os.O_NONBLOCK,dir_fd=directory)
                try:
                    opened = os.fstat(fd)
                    if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before,opened):
                        raise ValueError
                    raw = os.read(fd,before.st_size+1)
                    remaining -= len(raw)
                    if len(raw)!=before.st_size or before.st_mtime_ns!=os.fstat(fd).st_mtime_ns:
                        raise ValueError
                finally:
                    os.close(fd)
                text = raw.decode('utf-16' if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig')
                if '\x00' in text:
                    raise ValueError
                claim = parsers[Path(name).suffix.lower()]([s.strip() for s in text.splitlines()],path.name)
                if claim:
                    result['claims'].append(claim)
            except (OSError,ValueError):
                result['skipped']+=1
    except (OSError,ValueError):
        result['incomplete']=True
    finally:
        if directory is not None:
            os.close(directory)
    return result


def valid_discs(medium):
    discs=medium.get('discs',[])
    if not isinstance(discs,list):
        return False
    for disc in discs:
        if not isinstance(disc,dict) or not disc:
            return False
        if 'id' in disc and (not isinstance(disc['id'],str) or not DISC_ID.fullmatch(disc['id'])):
            return False
        sectors=disc.get('sectors')
        if 'sectors' in disc and (type(sectors) is not int or not 0<sectors<2**31):
            return False
        if 'offsets' in disc:
            offsets=disc['offsets']
            if (not isinstance(offsets,list) or not offsets
                    or any(type(v) is not int or not 0<=v<2**31 for v in offsets)
                    or any(a>=b for a,b in zip(offsets,offsets[1:]))
                    or (sectors is not None and offsets[-1]>=sectors)):
                return False
            if 'offset-count' in disc and (type(disc['offset-count']) is not int or disc['offset-count']!=len(offsets)):
                return False
    return True


def compare(evidence, medium):
    if not valid_discs(medium):
        from .identity import ReleaseEvidenceError
        raise ReleaseEvidenceError('Invalid release disc information')
    discs = medium.get('discs')
    discs = [d for d in discs if isinstance(d,dict)] if isinstance(discs,list) else []
    result = {}
    ids = set(evidence.get('ids') or ())
    tables = [c for c in evidence.get('claims',[]) if 'offsets' in c and c.get('crc')!='differ']
    possible = discs
    if ids:
        known = [d for d in discs if d.get('id')]
        possible = [d for d in known if len(ids)==1 and d['id'] in ids]
        result['Disc ID'] = 'different' if len(ids)>1 else 'match' if possible else 'different' if known else 'missing'
    if tables:
        available = [d for d in possible if d.get('offsets') and d.get('sectors')]
        common = any(all(d['offsets']==c['offsets'] and d['sectors']==c['sectors'] for c in tables)
                     for d in available)
        conflicting = any((c['offsets'],c['sectors']) != (tables[0]['offsets'],tables[0]['sectors'])
                          for c in tables[1:])
        other_pressing = ids and any(d.get('id') and d['id'] not in ids
            and d.get('offsets')==tables[0]['offsets'] and d.get('sectors')==tables[0]['sectors']
            for d in discs)
        result['Sector table'] = ('match' if common else 'different'
                                  if available or conflicting or other_pressing else 'missing')
        if not common and result.get('Disc ID')=='match':
            # A matching ID alone cannot validate a table from another pressing.
            result['Disc ID'] = result['Sector table']
    return result


def gnudb_id(evidence):
    """Legacy CDDB lookup hint from a single, complete extraction TOC only."""
    if (not isinstance(evidence,dict) or evidence.get('enabled') is not True
            or evidence.get('incomplete') is not False or evidence.get('skipped') != 0
            or not isinstance(evidence.get('claims'),list)):
        return ''
    toc = None
    for claim in evidence['claims']:
        if not isinstance(claim,dict):
            return ''
        if claim.get('source') != 'Extraction log':
            continue
        offsets, end = claim.get('offsets'), claim.get('sectors')
        count, pos = claim.get('count'), claim.get('position')
        if (claim.get('crc') not in ('','agree') or type(count) is not int
                or not 1<=count<=99 or type(pos) is not int or not 1<=pos<=count
                or not isinstance(offsets,list) or len(offsets)!=count
                or type(end) is not int or end>500151
                or any(type(x) is not int or x<150 for x in offsets)
                or any(a>=b for a,b in zip(offsets,offsets[1:]+[end]))):
            return ''
        stop = end if pos==count else offsets[pos]
        if claim.get('track_ms') != round((stop-offsets[pos-1])*1000/75):
            return ''
        if toc and toc != (offsets,end,pos):
            return ''
        toc = offsets,end,pos
    if not toc:
        return ''
    offsets,end,_ = toc
    seconds = end//75 - offsets[0]//75
    if seconds <= 0:
        return ''
    checksum = sum(int(digit) for start in offsets for digit in str(start//75)) % 255
    return f'{checksum:02x}{seconds:04x}{len(offsets):02x}'
