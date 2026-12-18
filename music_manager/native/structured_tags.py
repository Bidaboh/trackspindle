"""Lossless intermediate representations for portable native music fields.

JSON is an internal transport between the planner and adapter, never an
invented serialized tag format. Native writer mappings decide portability.
"""
import json
import re
from . import metadata_fields as fields

KEYS={'lyrics_detail','timed_lyrics','performer_credit','contributor_credit'}
INVOLVEMENT_ROLES={'mastering','mastering engineer','recording engineer','mixing engineer','assistant engineer',
                   'executive producer','dj-mix','dj mix','art direction','sound engineer','editing','mix engineer',
                   'co-producer','assistant producer','vocal producer','additional producer',
                   'orchestration','programming','sound design','assistant mixer','mix assistant',
                   'audio engineer','balance engineer','mixing','mastering technician',
                   'recording producer','production assistant','vocal engineer','vocal arranger',
                   'string arranger','orchestrator','drum programming','synthesizer programming'}
TEXT_KEYS={'lyrics_detail','timed_lyrics'}


def encode(key,value):
    return json.dumps(fields.normalized_value(fields.FIELDS[key].kind,value),ensure_ascii=False,
                      sort_keys=True,separators=(',',':'))


def decode(key,values):
    if key not in KEYS or not isinstance(values,(list,tuple)) or not values:
        raise ValueError('Invalid structured tag')
    return [fields.normalized_value(fields.FIELDS[key].kind,json.loads(v)) for v in values]


def normalize(key,values):
    return [encode(key,v) for v in decode(key,values)]


def display(key,values):
    return fields.display_values(key,decode(key,values))


def frame_unique(values):
    # Mutagen identifies native lyrics by their language/description.
    keys=[(v['lang'].lower(),v['description']) for v in values]
    return len(keys)==len(set(keys))


STAMP=re.compile(r'\[([0-9]{1,5}):([0-5][0-9])(?:\.([0-9]{1,3}))?\]')
OFFSET=re.compile(r'\[offset:([+-]?[0-9]{1,10})\]',re.I)
WORD=re.compile(r'<([0-9]{1,5}):([0-5][0-9])(?:\.([0-9]{1,3}))?>')
INLINE=re.compile(r'<[0-9]+:|\[(?:offset:|[0-9]+:)',re.I)


def milliseconds(match,offset):
    mins,secs,frac=match.groups()
    return (int(mins)*60+int(secs))*1000+int((frac or '').ljust(3,'0'))-offset


def parse_lrc(value):
    """Absolute line and word clocks. Positive offset means earlier."""
    if not isinstance(value,str):raise ValueError('Expected timed lyric text')
    entries=[]
    expanded=offset=0
    enhanced=bool(WORD.search(value))
    for index,line in enumerate(value.replace('\r\n','\n').removesuffix('\n').split('\n')):
        if index==0 and (directive:=OFFSET.fullmatch(line)):
            offset=int(directive[1])
            continue
        times=[]
        pos=0
        while match:=STAMP.match(line,pos):
            times.append(milliseconds(match,offset))
            pos=match.end()
        if not times or '\r' in line:
            raise ValueError('Expected a timestamped lyric line')
        if enhanced:
            if len(times)!=1:raise ValueError('Repeated line times conflict with absolute word times')
            ms=times[0]
            for match in WORD.finditer(line,pos):
                fragment=line[pos:match.start()]
                if INLINE.search(fragment):raise ValueError('Malformed word timing')
                entries.append({'ms':ms,'text':fragment})
                ms=milliseconds(match,offset)
                pos=match.end()
            tail=line[pos:]
            if INLINE.search(tail):raise ValueError('Malformed word timing')
            # In a word-timed stream each final segment carries a line
            # terminator, including the final line. SYLT retains it verbatim.
            entries.append({'ms':ms,'text':tail+'\n'})
        else:
            lyric=line[pos:]
            if INLINE.search(lyric):raise ValueError('Unsupported LRC syntax')
            expanded+=len(times)*len(lyric)
            if expanded>max(8*len(value),1024*1024):
                raise ValueError('Excessive repeated lyric expansion')
            entries.extend({'ms':ms,'text':lyric} for ms in times)
    if not enhanced:entries.sort(key=lambda item:item['ms'])
    return fields.normalized_value('timed_lyrics',{'lang':'und','description':'','entries':entries})


def lrc(value):
    # Only emit a representation that reconstructs every segment exactly.
    pieces=[]
    at_start=True
    entries=value['entries']
    enhanced=any('\n' in e['text'] for e in entries)
    for item in entries:
        ms=item['ms'];text=item['text']
        if '\r' in text or '\n' in text.removesuffix('\n') or INLINE.search(text):
            raise ValueError('Ambiguous timed lyric segment')
        minutes,remain=divmod(ms,60000)
        seconds,frac=divmod(remain,1000)
        fraction=f'{frac:03d}' if frac%10 else f'{frac//10:02d}'
        clock=f'{minutes:02d}:{seconds:02d}.{fraction}'
        pieces.append((f'[{clock}]' if at_start else f'<{clock}>')+text)
        at_start=not enhanced or text.endswith('\n')
    body=''.join(pieces) if enhanced else '\n'.join(pieces)
    if parse_lrc(body)['entries']!=entries:
        raise ValueError('The target cannot preserve all line and word boundaries')
    return body.removesuffix('\n')


def performer_text(value):
    text=value['name']+' ('+value['role']+')'
    if parse_performer(text)!=value:
        raise ValueError('Performer role cannot be represented unambiguously')
    return text


def parse_performer(value):
    # Match the outermost final role, retaining qualifiers and artist parentheses.
    if not value.endswith(')'):return None
    depth=0
    for i in range(len(value)-1,-1,-1):
        if value[i]==')':depth+=1
        elif value[i]=='(':
            depth-=1
            if not depth:
                if i<2 or value[i-1]!=' ':return None
                return fields.normalized_value('performer_credit',{'name':value[:i-1],'role':value[i+1:-1]})
    return None
