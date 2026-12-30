"""Common portable text tag inventory and staged writer.

Maps deliberately distinguish release-track and recording IDs. Read-back is
of the complete supported text inventory, not just a subset of changed tags.
Pictures use a separate typed image inventory and staged writer. Never call write() on a live/source inode.
"""
from dataclasses import dataclass,field
import base64
import hashlib
from functools import wraps
from mutagen import MutagenError
import re
from pathlib import Path
from mutagen import id3
from mutagen.apev2 import APEBinaryValue
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4FreeForm, MP4Cover
from mutagen.asf import ASFUnicodeAttribute
from . import tag_adapter as legacy, metadata_fields as fields, structured_tags as structured, ancillary_tags

SUPPORTED = ('vorbis','id3','mp4','ape','asf')
PAIR = {'tracknumber':'tracktotal','discnumber':'disctotal'}
MOVEMENT_ORDINALS = {'movementnumber','movementtotal'}
MOVEMENT_FIELDS = MOVEMENT_ORDINALS | {'movement','showmovement'}
MP4_MOVEMENT_INTS = {'movementnumber':'©mvi','movementtotal':'©mvc','showmovement':'shwm'}
MP4_MOVEMENT_READ = {atom:key for key,atom in MP4_MOVEMENT_INTS.items()}
MUSIC_ALIAS = {'movementname':'movement','movement name':'movement',
               'movement number':'movementnumber','movementcount':'movementtotal',
               'movement count':'movementtotal','movement total':'movementtotal',
               'disc subtitle':'discsubtitle','mediumtitle':'discsubtitle',
               'disc subtitle sort':'discsubtitlesort','worktitle':'work',
               'work type':'worktype','work language':'worklanguage','work alias':'workalias'}
CORE_ALIAS = {**MUSIC_ALIAS,'musicbrainz_trackid':'musicbrainz_recordingid','album_artist':'albumartist',
              'totaltracks':'tracktotal','totaldiscs':'disctotal','total tracks':'tracktotal',
              'total discs':'disctotal','album artist':'albumartist'}
# Explicit standardized subset, rather than inventing freeform aliases for
# every catalog fact. Unsupported facts remain in PostgreSQL.
COMMON = ('originaldate','originalyear','titlesort','artistsort','albumartistsort','albumsort',
          'discsubtitle','media','releasetype','releasestatus','language','script','compilation',
          'label','catalognumber','barcode','copyright','phonographiccopyright','isrc','iswc',
          'composer','writer','lyricist','arranger','conductor','producer','engineer','mixer',
          'remixer','performer','work','movement','genre','style','mood','bpm','initialkey',
          'replaygain_track_gain','replaygain_track_peak','replaygain_album_gain','replaygain_album_peak','lyrics','syncedlyrics','website',
          'musicbrainz_workid','acoustid_id','artists','albumartists')
USEFUL = ('version','alternatetitle','studio','venue','instrument','vocals','ensemble',
          'musicnotes','loudness','true_peak','dynamicrange','timesignature','recordingdate')
ID3_TEXT = {**legacy.ID3_SIMPLE_FRAME,'titlesort':'TSOT','artistsort':'TSOP',
            'albumartistsort':'TSO2','albumsort':'TSOA','discsubtitle':'TSST','media':'TMED',
            'language':'TLAN','copyright':'TCOP','composer':'TCOM','lyricist':'TEXT',
            'conductor':'TPE3','remixer':'TPE4','mood':'TMOO','bpm':'TBPM','initialkey':'TKEY','compilation':'TCMP',
            'movement':'MVNM'}
ID3_PEOPLE = {'producer':'producer','engineer':'engineer','mixer':'mix','arranger':'arranger'}
MB_NAMES = {'musicbrainz_recordingid':'MusicBrainz Track Id','musicbrainz_releasetrackid':'MusicBrainz Release Track Id',
            'musicbrainz_workid':'MusicBrainz Work Id'}
ID3_USER = {**legacy.ID3_TXXX_MAP,'musicbrainz_releasetrackid':MB_NAMES['musicbrainz_releasetrackid'],
            'musicbrainz_workid':MB_NAMES['musicbrainz_workid'],'acoustid_id':'Acoustid Id',
            'barcode':'BARCODE','artists':'ARTISTS','albumartists':'ALBUMARTISTS',
            'script':'SCRIPT','work':'WORK','iswc':'ISWC',
            'writer':'WRITER','style':'STYLE','performer':'PERFORMER','movement':'MOVEMENT',
            'replaygain_track_gain':'REPLAYGAIN_TRACK_GAIN','replaygain_track_peak':'REPLAYGAIN_TRACK_PEAK','replaygain_album_gain':'REPLAYGAIN_ALBUM_GAIN','replaygain_album_peak':'REPLAYGAIN_ALBUM_PEAK'}
ID3_USER.update({k:k.upper() for k in USEFUL})
MP4_TEXT = {**legacy.MP4_ATOM_MAP,'composer':'©wrt','lyrics':'©lyr','copyright':'cprt',
            'titlesort':'sonm','artistsort':'soar','albumartistsort':'soaa','albumsort':'soal','work':'©wrk',
            'movement':'©mvn',**MP4_MOVEMENT_INTS}
MP4_USER = {**legacy.MP4_FREEFORM_MAP,'musicbrainz_workid':MB_NAMES['musicbrainz_workid'],
            'acoustid_id':'Acoustid Id'}
for _key in ('discsubtitle','media','language','script','barcode','lyricist','conductor','producer',
             'engineer','mixer','arranger','remixer','writer','style','movement','performer','phonographiccopyright','iswc','mood','initialkey','artists',
             'albumartists','replaygain_track_gain','replaygain_track_peak','replaygain_album_gain','replaygain_album_peak'):
    MP4_USER[_key]=_key.upper()
ASF = {**legacy.ASF_MAP,'artists':'ARTISTS','albumartists':'ALBUMARTISTS','performer':'PERFORMER','releasetype':'MusicBrainz/Album Type','musicbrainz_workid':'MusicBrainz/Work Id',
       'tracktotal':'TRACKTOTAL','originalyear':'WM/OriginalReleaseYear','composer':'WM/Composer',
       'lyricist':'WM/Writer','conductor':'WM/Conductor','producer':'WM/Producer',
       'engineer':'WM/Engineer','mixer':'WM/Mixer','language':'WM/Language','media':'WM/Media',
       'lyrics':'WM/Lyrics','copyright':'Copyright','mood':'WM/Mood','initialkey':'WM/InitialKey',
       'bpm':'WM/BeatsPerMinute','work':'WM/Work','website':'WM/AuthorURL','discsubtitle':'WM/SetSubTitle','titlesort':'WM/TitleSortOrder','artistsort':'WM/ArtistSortOrder',
       'albumartistsort':'WM/AlbumArtistSortOrder','albumsort':'WM/AlbumSortOrder','barcode':'WM/Barcode'}
VORBIS={**legacy.VORBIS_MAP,**{k:k.upper() for k in COMMON+USEFUL}}
VORBIS['musicbrainz_recordingid']='MUSICBRAINZ_TRACKID'
VORBIS['acoustid_id']='ACOUSTID_ID'
APE={**legacy.APE_MAP,**{k:k.upper() for k in COMMON+USEFUL if k not in legacy.APE_MAP}}
APE['musicbrainz_workid']='Musicbrainz_Workid'
APE['website']='Weblink'
APE_PICTURE_PREFIX={'image/jpeg':b'cover.jpg\0','image/png':b'cover.png\0'}
# Extended descriptors keep explicit text mappings. Native movement values
# override old text aliases on families with a supported standard mapping.
for mapping in (VORBIS,APE,ASF,MP4_USER,ID3_USER):
    for key in ('movementnumber','movementtotal','worktype','workalias','worklanguage','discsubtitlesort'):
        mapping[key]=key.upper()
# Picard-compatible name and number are distinct. Older Music Manager
# emitted the name as MOVEMENT and the number as MOVEMENTNUMBER.
for mapping in (VORBIS,APE):
    mapping.update(movement='MOVEMENTNAME',movementnumber='MOVEMENT',showmovement='SHOWMOVEMENT')
ID3_USER['showmovement']='SHOWMOVEMENT'
ASF['movement']='MOVEMENT'
for mapping in (VORBIS,APE,ASF,MP4_USER):
    mapping.pop('musicbrainz_trackid',None)
    mapping.pop('syncedlyrics',None)
# Explicit application text conventions. No serialized internal objects on disk.
LINE_TAGS={'asf':'SYNCEDLYRICS','vorbis':'SYNCEDLYRICS','ape':'SYNCEDLYRICS','mp4':'----:com.apple.iTunes:SYNCEDLYRICS'}
ROLE_FAMILIES={'vorbis','ape','mp4','asf'}


def extension(family,name):
    return '----:com.apple.iTunes:'+name if family=='mp4' else name


# One companion pair per native lyric body. Never associate parallel
# lists by index, or infer lyric language from the recording language.
LYRIC_META={'lyrics_detail':'LYRICS','timed_lyrics':'SYNCEDLYRICS'}
COMPANIONS={prefix+'_'+suffix:(key,field)
            for key,prefix in LYRIC_META.items()
            for suffix,field in (('LANGUAGE','lang'),('DESCRIPTION','description'))}


def write_text(tags,family,native,values):
    if family=='mp4' and native.startswith('----:'):
        tags[native]=[MP4FreeForm(v.encode('utf-8'),dataformat=1) for v in values]
    elif family=='asf':tags[native]=[ASFUnicodeAttribute(v) for v in values]
    elif family=='ape':tags[native]='\0'.join(values)
    else:tags[native]=values


# Raw unknown text is only carried by Preserve all, subject to conservative
# name/value filtering and all categories enabled. Never preserve binary tags.
PRIVATE_KEY=re.compile(r'(?i)(path|filename|folder|directory|download|source|origin(?:al)?[_ -]?url|'
    r'url|uri|email|account|user|owner|pass|secret|token|credential|auth|cookie|'
    r'fingerprint|hash|checksum|musicmanager|music.manager|fileflows|worker|job|'
    r'apikey|accesskey|session|device|hostname|ipaddress|location|latitude|longitude|gps|internal|private|personal|history|rating|playcount|lastplayed|'
    r'encoder|encodedby|encoding|software|application|vendor|comment|description|'
    r'musicbrainz|acoustid|replaygain|bpm|lyrics|genre|artist|album|track|disc|'
    r'copyright|publisher|label|composer|performer|producer|isrc|iswc|'
    r'bitrate|bitdepth|samplerate|length|duration|date|year|id$|version)')


@dataclass
class Inventory:
    audio: object
    family: str
    values: dict
    unknown: dict
    discarded: int
    aliases: bool
    unsupported: tuple
    ancillary: dict=field(default_factory=dict)
    conflicts: tuple=()


def strings(value):
    if isinstance(value,(tuple,list)):items=value
    elif hasattr(value,'value') and isinstance(value.value,str):items=[value.value]
    elif isinstance(value,str):items=[value]
    else:return None
    result=[]
    for item in items:
        if isinstance(item,str):v=item
        elif isinstance(item,MP4FreeForm) and item.dataformat==1:
            try:v=bytes(item).decode('utf-8')
            except UnicodeDecodeError:return None
        elif isinstance(item,ASFUnicodeAttribute):v=item.value
        elif isinstance(item,id3.ID3TimeStamp):v=str(item)
        else:return None
        if v:result.append(v)
    return result


RESERVED_NAMES={re.sub(r'[ _.-]+','',k.casefold()) for k in (*fields.FIELDS,*CORE_ALIAS,*COMMON,*USEFUL,*COMPANIONS,'INVOLVEDPEOPLE')}


def custom_name(key):
    if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9 _.-]{0,79}',key) or PRIVATE_KEY.search(re.sub(r'[ _.-]+','',key)):
        return None
    bare=re.sub(r"[ _.-]+","",key.casefold())
    if bare in RESERVED_NAMES:return None
    return key.upper()


def picture_key(family,key,value):
    if family=='id3':return value.FrameID=='APIC'
    if family=='vorbis':return key.casefold() in ('metadata_block_picture','coverart','coverartmime')
    if family=='mp4':return key=='covr'
    if family=='ape':return key.casefold().startswith('cover art (')
    if family=='asf':return key.casefold()=='wm/picture'
    return False


def ape_picture_info(value):
    """Classify the image without returning or decoding its private filename."""
    if not isinstance(value,APEBinaryValue):
        raise legacy.TagAdapterError('Expected binary APE picture')
    data=value.value
    offset=data.find(b'\0')+1
    if not offset or offset==len(data):
        raise legacy.TagAdapterError('Malformed APE picture')
    mime=('image/jpeg' if data.startswith(b'\xff\xd8',offset) else
          'image/png' if data.startswith(b'\x89PNG\r\n\x1a\n',offset) else None)
    canonical=mime is not None and data.startswith(APE_PICTURE_PREFIX[mime])
    return offset,mime,canonical


def native_map(family):
    if family=='vorbis':return VORBIS
    if family=='ape':return APE
    if family=='asf':return ASF
    if family=='mp4':return {**{k:'----:com.apple.iTunes:'+v for k,v in MP4_USER.items()},**MP4_TEXT}
    return {}


class SafeMetadataError(legacy.TagAdapterError):
    """Fixed messages or recognized field names only; safe for job diagnostics."""


def safe_io(function):
    @wraps(function)
    def wrapped(*args,**kwargs):
        try:return function(*args,**kwargs)
        except legacy.TagAdapterError:raise
        except (OSError,ValueError,TypeError,RuntimeError,MutagenError,OverflowError,KeyError,EOFError) as exc:
            # Library errors may include arbitrary inherited values.
            raise SafeMetadataError('Portable '+function.__name__.replace('_',' ')+' failed ('+type(exc).__name__+')') from None
    return wrapped


@safe_io
def read(path):
    audio=legacy.open_audio(path)
    family=legacy.format_family(audio,path)
    if family not in SUPPORTED:raise legacy.TagAdapterError('No supported portable text adapter')
    tags=audio.tags if audio.tags is not None else {}
    values={};unknown={};discarded=0;aliases=False;unsupported=set();conflicting=set()
    if isinstance(audio,legacy.MP3):
        # Mutagen's ID3 reader merges legacy ID3v1 into ID3v2. Force a
        # staged rewrite to remove the secondary legacy tag. Secondary
        # APE trailers are inventoried and removed only from staged output.
        with Path(path).open('rb') as source:
            if source.seek(0,2)>=128:
                source.seek(-128,2)
                if source.read(3)==b'TAG':aliases=True
        # Secondary APEv2 is inventoried separately and removed only on private stages.
    def reject(k):
        nonlocal discarded
        values.pop(k,None);conflicting.add(k);unsupported.add(k);discarded+=1

    def put(k,v):
        nonlocal discarded,aliases
        if k in conflicting:return
        if not v:
            if k in MOVEMENT_FIELDS:reject(k)
            return
        if k in MOVEMENT_ORDINALS:
            # Normalize padded ordinals before checking competing aliases.
            if len(v)!=1 or not re.fullmatch(r'[0-9]+',v[0]) or not v[0].strip('0'):
                reject(k);return
            if v[0].startswith('0'):aliases=True
            v=[v[0].lstrip('0')]
        if k=='showmovement':
            if len(v)!=1 or v[0].casefold() not in ('0','1','true','false','yes','no'):
                reject(k);return
            normalized='1' if v[0].casefold() in ('1','true','yes') else '0'
            if v!=[normalized]:aliases=True
            v=[normalized]
        if k in values:
            aliases=True
            if values[k]!=v:
                # Do not choose between competing inherited aliases.
                values.pop(k);conflicting.add(k);discarded+=1
        else:values[k]=v
    def custom(k,v):
        nonlocal discarded
        name=custom_name(k)
        if name and v and name not in unknown:unknown[name]=v
        else:discarded+=1
    def pair(k,v):
        nonlocal discarded
        if not v or len(v)!=1:discarded+=1;return
        n,t=legacy._split_pair(v[0]);put(k,[n] if n else [])
        put(PAIR[k],[t] if t else [])
    def structured_item(key,value):
        nonlocal discarded
        try:return structured.encode(key,value)
        except (ValueError,KeyError,TypeError,OverflowError):
            discarded+=1;unsupported.add(key);return None
    if family=='id3':
        native_lyrics=[];native_timed=[];native_performers=[];native_contributors=[]
        rev={v:k for k,v in ID3_TEXT.items()}
        user={v.casefold():k for k,v in ID3_USER.items()}
        people={v:k for k,v in ID3_PEOPLE.items()}
        for key,frame in tags.items():
            typ=frame.FrameID
            if picture_key(family,key,frame):continue
            if typ in rev:put(rev[typ],strings(frame.text))
            elif typ in ('TRCK','TPOS'):pair('tracknumber' if typ=='TRCK' else 'discnumber',strings(frame.text))
            elif typ=='UFID' and frame.owner in ('http://musicbrainz.org','https://musicbrainz.org'):
                try:put('musicbrainz_recordingid',[frame.data.decode('ascii')])
                except UnicodeDecodeError:discarded+=1
                if frame.owner!='http://musicbrainz.org':aliases=True
            elif typ=='MVIN':
                parts=strings(frame.text)
                if parts and len(parts)==1 and re.fullmatch(r'[0-9]+(/[0-9]+)?',parts[0]):
                    number,_,total=parts[0].partition('/')
                    put('movementnumber',[number])
                    if total:put('movementtotal',[total])
                else:
                    reject('movementnumber');reject('movementtotal')
            elif typ=='TXXX':
                desc=frame.desc.casefold()
                k=user.get(desc)
                if not k and desc in MUSIC_ALIAS:
                    k=MUSIC_ALIAS[desc];aliases=True
                if not k:
                    k={'musicbrainz track id':'musicbrainz_releasetrackid','musicbrainz recording id':'musicbrainz_recordingid',
                       'musicbrainz_recordingid':'musicbrainz_recordingid','musicbrainz_releasetrackid':'musicbrainz_releasetrackid'}.get(desc)
                    if k:aliases=True
                if not k and desc=='syncedlyrics':
                    aliases=True
                    for val in strings(frame.text) or []:
                        try:native_timed.append(structured.encode('timed_lyrics',structured.parse_lrc(val)))
                        except (ValueError,TypeError,KeyError,OverflowError):discarded+=1;unsupported.add('timed_lyrics')
                    continue
                if not k and desc in fields.FIELDS:
                    if desc in ID3_TEXT or desc in ID3_USER or desc in ID3_PEOPLE or desc=='lyrics':
                        k=desc;aliases=True
                    else:
                        unsupported.add(desc);discarded+=1;continue
                if k:
                    if k in MOVEMENT_FIELDS-{'showmovement'}:aliases=True
                    put(k,strings(frame.text))
                else:custom(frame.desc,strings(frame.text))
            elif typ in ('TIPL','IPLS'):
                if typ=='IPLS':aliases=True
                grouped={}
                for role,name in frame.people:
                    k=people.get(role.casefold())
                    if k:grouped.setdefault(k,[]).append(name)
                    elif role.casefold() in structured.INVOLVEMENT_ROLES:
                        val=structured_item('contributor_credit',{'name':name,'role':role})
                        if val:native_contributors.append(val)
                    else:discarded+=1;unsupported.add('contributor_credit')
                for k,v in grouped.items():put(k,v)
            elif typ=='USLT':
                if frame.lang.lower()=='und' and frame.desc=='':
                    if frame.text:put('lyrics',[frame.text])
                else:
                    val=structured_item('lyrics_detail',{'lang':frame.lang,'description':frame.desc,'text':frame.text})
                    if val:native_lyrics.append(val)
            elif typ=='WOAR':
                put('website',[frame.url])
            elif typ=='SYLT':
                # SYLT format 2 uses absolute milliseconds. Other timebases
                # or content types cannot be converted without guessing.
                if frame.format!=2 or frame.type!=1:
                    unsupported.add('timed_lyrics');discarded+=1;continue
                val=structured_item('timed_lyrics',{'lang':frame.lang,'description':frame.desc,
                    'entries':[{'ms':ms,'text':lyric} for lyric,ms in frame.text]})
                if val:native_timed.append(val)
            elif typ=='TMCL':
                for role,name in frame.people:
                    val=structured_item('performer_credit',{'name':name,'role':role})
                    if val:native_performers.append(val)
            else:discarded+=1
        if native_lyrics:put('lyrics_detail',sorted(native_lyrics))
        if native_timed:put('timed_lyrics',sorted(native_timed))
        if native_performers:put('performer_credit',native_performers)
        if native_contributors:put('contributor_credit',native_contributors)
        discarded+=len(getattr(tags,'unknown_frames',[]))
    else:
        mapping=native_map(family)
        companions={extension(family,k).casefold():v for k,v in COMPANIONS.items()}
        metadata={}
        invalid=set()
        rev={v.casefold():k for k,v in mapping.items()}
        if family=='ape':rev.pop('track',None);rev.pop('disc',None)
        if family=='asf':rev.pop('wm/partofset',None)
        for key,value in tags.items():
            lower=key.casefold()
            if picture_key(family,key,value):
                if family=='ape' and not ape_picture_info(value)[2]:
                    aliases=True
                continue
            if family=='mp4' and key in ('trkn','disk'):
                k='tracknumber' if key=='trkn' else 'discnumber'
                try:
                    n,t=value[0]
                    if n:put(k,[str(n)])
                    if t:put(PAIR[k],[str(t)])
                except (ValueError,IndexError,TypeError):discarded+=1
                continue
            if family=='ape' and lower in ('track','disc'):
                pair('tracknumber' if lower=='track' else 'discnumber',legacy.ape_text_values(value));continue
            if family=='asf' and lower=='wm/partofset':
                pair('discnumber',strings(value));continue
            if family=='mp4' and key=='cpil':
                if value==[True] or value is True:put('compilation',['1'])
                elif value==[False] or value is False:put('compilation',['0'])
                else:discarded+=1
                continue
            if family=='mp4' and key in MP4_MOVEMENT_READ:
                name=MP4_MOVEMENT_READ[key]
                if isinstance(value,list) and len(value)==1 and type(value[0]) is int:
                    put(name,[str(value[0])])
                else:reject(name)
                continue
            if family=='mp4' and key=='tmpo':
                if isinstance(value,list) and len(value)==1 and type(value[0]) is int:put('bpm',[str(value[0])])
                else:discarded+=1
                continue
            k=rev.get(lower)
            items=value
            if family=='ape':items=legacy.ape_text_values(value)
            v=strings(items) if items is not None else None
            if family in ('vorbis','ape') and lower=='movement':
                # The standardized ordinal is decimal. A legacy nonnumeric
                # MOVEMENT can be a name; never turn Roman text into a number.
                # Mixed or malformed numeric representations are not a basis
                # for guessing which work or movement was intended.
                if v and len(v)==1 and re.fullmatch(r'[0-9]+',v[0]):
                    put('movementnumber',v)
                elif v and len(v)==1 and re.fullmatch(r'[0-9]+/[0-9]+',v[0]):
                    aliases=True
                    number,total=v[0].split('/')
                    put('movementnumber',[number]);put('movementtotal',[total])
                elif v and not any(re.fullmatch(r'[+-]?[0-9]+(?:/[0-9]+)?',item) for item in v):
                    aliases=True
                    put('movement',v)
                else:
                    reject('movementnumber')
                    reject('movement')
                continue
            if lower in companions:
                target,field=companions[lower]
                details=metadata.setdefault(target,{})
                multiple=isinstance(items,(list,tuple)) and len(items)!=1
                if not v or len(v)!=1 or field in details or multiple:
                    invalid.add(target)
                else:details[field]=v[0]
                continue
            if lower==extension(family,'INVOLVEDPEOPLE').casefold():
                credits=[]
                for item in v or []:
                    try:
                        pair_value=structured.parse_performer(item)
                        if not pair_value or pair_value['role'].casefold() not in structured.INVOLVEMENT_ROLES:
                            raise ValueError('Unrecognized involvement role')
                        credits.append(structured.encode('contributor_credit',pair_value))
                    except (TypeError,ValueError,KeyError):
                        discarded+=1;unsupported.add('contributor_credit')
                if not v:discarded+=1;unsupported.add('contributor_credit')
                if credits:put('contributor_credit',credits)
                continue
            if family in LINE_TAGS and lower==LINE_TAGS[family].casefold():
                timed=[]
                for val in v or []:
                    try:timed.append(structured.encode('timed_lyrics',structured.parse_lrc(val)))
                    except (ValueError,TypeError,KeyError,OverflowError):discarded+=1;unsupported.add('timed_lyrics')
                if not v:discarded+=1;unsupported.add('timed_lyrics')
                if timed:put('timed_lyrics',sorted(timed))
                continue
            if family in ROLE_FAMILIES and k=='performer':
                plain=[];paired=[]
                for val in v or []:
                    try:
                        parsed=structured.parse_performer(val)
                        if parsed:paired.append(structured.encode('performer_credit',parsed))
                        else:plain.append(val)
                    except (ValueError,TypeError,KeyError):discarded+=1;unsupported.add('performer_credit')
                if v is None:discarded+=1
                if plain:put('performer',plain)
                if paired:put('performer_credit',paired)
                continue
            if not k:
                # Accept known old aliases as inputs only, not output spelling.
                bare=lower.removeprefix('----:com.apple.itunes:')
                candidate=CORE_ALIAS.get(bare,bare)
                if candidate in mapping:
                    k=candidate;aliases=True
                elif candidate in fields.FIELDS:
                    unsupported.add(candidate);discarded+=1;continue
            if k:
                if v is None and k not in MOVEMENT_FIELDS:discarded+=1
                else:put(k,v)
            else:
                custom(key.removeprefix('----:com.apple.iTunes:') if family=='mp4' else key,v)
        for target,details in metadata.items():
            body='lyrics' if target=='lyrics_detail' else target
            content=values.pop(body,[])
            try:
                if target in invalid or len(content)!=1 or target in unsupported or body in conflicting:
                    raise ValueError('Unpaired lyric metadata')
                if target=='lyrics_detail':
                    record={'lang':'und','description':'','text':content[0]}
                else:
                    record=structured.decode(target,content)[0]
                record.update(details)
                if record['lang'].lower()=='und' and not record['description']:
                    aliases=True
                    put(body,content)
                else:put(target,[structured.encode(target,record)])
            except (ValueError,KeyError,TypeError,OverflowError):
                discarded+=1;unsupported.add(target)
    ancillary=ancillary_tags.inspect(path,audio,family)
    if family=='mp4' and getattr(tags,'_failed_atoms',{}):
        # The library can save failed atoms again outside tags.items().
        ancillary['blocked'].append('Unparsed MP4 tag data requires manual resolution')
    return Inventory(audio,family,{k:v for k,v in values.items() if v},unknown,discarded,aliases,tuple(sorted(unsupported)),ancillary,tuple(sorted(conflicting)))


def supported(family,key,values):
    if family=='ape' and any(not isinstance(v,str) or '\0' in v for v in values):return False
    if key in MOVEMENT_ORDINALS:
        if len(values)!=1 or not re.fullmatch(r'[1-9][0-9]*',values[0]):return False
        # Mutagen renders signed integers with a minimum of two bytes for
        # the native MP4 movement atoms, expanding up to signed 64-bit.
        if family=='mp4':
            try:return int(values[0])<=2**63-1
            except ValueError:return False
        return family in SUPPORTED
    if key=='showmovement':return family in ('vorbis','ape','id3','mp4') and values in (['0'],['1'])
    if key in structured.KEYS:
        try:
            parsed=structured.decode(key,values)
            if key=='lyrics_detail':
                if any(v['lang']=='und' and not v['description'] for v in parsed):return False
                if family=='id3':return structured.frame_unique(parsed)
                return family in ROLE_FAMILIES and len(parsed)==1 and 'lyrics' in native_map(family)
            if key=='timed_lyrics':
                if family=='id3':return structured.frame_unique(parsed)
                if family in LINE_TAGS and len(parsed)==1:
                    structured.lrc(parsed[0]);return True
                return False
            if key=='contributor_credit' and any(v['role'].casefold() not in structured.INVOLVEMENT_ROLES for v in parsed):
                return False
            if key in ('performer_credit','contributor_credit'):
                if family=='id3':return True
                if family in ROLE_FAMILIES:
                    for v in parsed:structured.performer_text(v)
                    return True
                return False
        except (ValueError,KeyError,TypeError,OverflowError):return False
    if key=='performer' and family in ROLE_FAMILIES:
        # A value that decodes as a named role belongs to the structured key.
        try:
            if any(structured.parse_performer(v) for v in values):return False
        except ValueError:return False
    if key=='syncedlyrics':return False
    if key.startswith('custom:'):return family in SUPPORTED and custom_name(key[7:])==key[7:]
    if family=='id3':
        if key in ID3_TEXT or key in ID3_USER or key in ID3_PEOPLE:return True
        if key in PAIR or key in PAIR.values():return len(values)==1
        if key=='musicbrainz_recordingid':return len(values)==1
        if key=='lyrics':return len(values)==1
        if key=='website':return len(values)==1
        return False
    if family=='mp4':
        if key in PAIR or key in PAIR.values():
            return len(values)==1 and values[0].isdigit() and int(values[0])<=65535
        if key=='compilation':return values in (['0'],['1'])
        if key=='bpm':return len(values)==1 and values[0].isdigit() and int(values[0])<=65535
        return key in native_map(family)
    if family in ('ape','asf') and key in set(PAIR)|set(PAIR.values()):return len(values)==1
    return key in native_map(family)


def snapshot_art(inv):
    audio=inv.audio
    result=legacy._unrelated_snapshot(audio,inv.family,
        lambda key,value:not picture_key(inv.family,key,value))
    # Unknown ID3 frames are deliberately removed, not picture metadata.
    result.pop('@unknown_frames',None)
    return result


def matches(inv,desired):
    actual={**inv.values,**{'custom:'+k:v for k,v in inv.unknown.items()}}
    return not inv.discarded and not inv.aliases and not inv.ancillary.get('removable') and not inv.ancillary.get('blocked') and actual==desired


def mismatch_reason(inv,desired):
    """Explain the complete text comparison without emitting tag values or custom names."""
    actual={**inv.values,**{'custom:'+k:v for k,v in inv.unknown.items()}}
    changed=[k for k in actual.keys()|desired.keys() if actual.get(k)!=desired.get(k)]
    known=sorted(k for k in changed if k in fields.FIELDS or k in ('artists','albumartists'))
    issues=[]
    if inv.ancillary.get('blocked'):issues.append('unsupported container layout')
    if inv.ancillary.get('removable'):issues.append('remaining removable container metadata or padding')
    if inv.discarded:issues.append('remaining unsupported or conflicting tags')
    if inv.aliases:issues.append('noncanonical tag representation')
    if known:
        issues.append('different, missing or unexpected fields: '+', '.join(known[:12])+
                      (f' and {len(known)-12} more' if len(known)>12 else ''))
    if len(changed)>len(known):issues.append(f'{len(changed)-len(known)} other field differences')
    return '; '.join(issues) or 'unexpected metadata representation'


def check_chapters(expected,inventory):
    if expected is None:return
    ancillary_tags.require_supported(inventory.ancillary)
    if inventory.ancillary.get('chapter_timing')!=expected or inventory.ancillary.get('removable'):
        raise legacy.TagAdapterError('MP4 chapter timing or title cleanup failed read-back')


@safe_io
def write(path,desired):
    inv=read(path)
    if inv.family!='id3' and 'lyrics' in desired and 'lyrics_detail' in desired:
        raise legacy.TagAdapterError('Competing lyric bodies for a single text field')
    if any(not supported(inv.family,k,v) for k,v in desired.items()):
        raise legacy.TagAdapterError('Requested value has no safe portable mapping')
    if 'movementtotal' in desired and ('movementnumber' not in desired
            or int(desired['movementnumber'][0])>int(desired['movementtotal'][0])):
        raise legacy.TagAdapterError('Movement total requires a matching positive movement number')
    if desired.get('showmovement')==['1'] and (len(desired.get('work',[]))!=1 or len(desired.get('movement',[]))!=1):
        raise legacy.TagAdapterError('Work/movement display requires one work and one movement name')
    ancillary_tags.require_supported(inv.ancillary)
    if matches(inv,desired):return
    timing=inv.ancillary.get("chapter_timing")
    # Remove recognized non-tag payloads from the private stage. Reopen
    # after structural changes before writing the tag library's projection.
    ancillary_tags.scrub_before_write(path,inv.audio,inv.family,inv.ancillary)
    inv=read(path)
    check_chapters(timing,inv)
    art=snapshot_art(inv)
    audio=inv.audio
    if audio.tags is None:audio.add_tags()
    tags=audio.tags
    for key,value in list(tags.items()):
        if not picture_key(inv.family,key,value):del tags[key]
    if inv.family=='id3':
        # ID3 unknown frames and legacy ID3v1 must not bypass the policy.
        tags.unknown_frames=[]
        people=[]
        for key,vals in desired.items():
            if key in PAIR.values():continue
            if key in PAIR:
                total=desired.get(PAIR[key],[])
                frame='TRCK' if key=='tracknumber' else 'TPOS'
                tags.add(getattr(id3,frame)(encoding=3,text=[vals[0]+('/'+total[0] if total else '')]))
            elif key in MOVEMENT_ORDINALS:
                if key=='movementnumber':
                    total=desired.get('movementtotal',[])
                    tags.add(id3.MVIN(encoding=3,text=[vals[0]+('/'+total[0] if total else '')]))
            elif key=='musicbrainz_recordingid':tags.add(id3.UFID(owner='http://musicbrainz.org',data=vals[0].encode('ascii')))
            elif key in ID3_TEXT:tags.add(getattr(id3,ID3_TEXT[key])(encoding=3,text=vals))
            elif key in ID3_PEOPLE:people.extend([[ID3_PEOPLE[key],v] for v in vals])
            elif key=='lyrics':tags.add(id3.USLT(encoding=3,lang='und',desc='',text=vals[0]))
            elif key=='lyrics_detail':
                for v in structured.decode(key,vals):
                    tags.add(id3.USLT(encoding=3,lang=v['lang'],desc=v['description'],text=v['text']))
            elif key=='timed_lyrics':
                for v in structured.decode(key,vals):
                    tags.add(id3.SYLT(encoding=3,lang=v['lang'],desc=v['description'],format=2,type=1,
                        text=[(e['text'],e['ms']) for e in v['entries']]))
            elif key=='contributor_credit':people.extend([[v['role'],v['name']] for v in structured.decode(key,vals)])
            elif key=='performer_credit':
                tags.add(id3.TMCL(encoding=3,people=[[v['role'],v['name']] for v in structured.decode(key,vals)]))
            elif key=='website':tags.add(id3.WOAR(url=vals[0]))
            else:tags.add(id3.TXXX(encoding=3,desc=key[7:] if key.startswith('custom:') else ID3_USER[key],text=vals))
        if people:tags.add(id3.TIPL(encoding=3,people=people))
        ancillary_tags.scrub_audio(audio,inv.family)
        ancillary_tags.save_audio(audio,inv.family)
    else:
        family=inv.family;mapping=native_map(family)
        for key,vals in desired.items():
            if family in ROLE_FAMILIES and key in ('performer','performer_credit'):
                continue
            if key=='contributor_credit':
                credits=[structured.performer_text(v) for v in structured.decode(key,vals)]
                write_text(tags,family,extension(family,'INVOLVEDPEOPLE'),credits)
                continue
            if key in LYRIC_META:
                record=structured.decode(key,vals)[0]
                if key=='timed_lyrics':
                    write_text(tags,family,LINE_TAGS[family],[structured.lrc(record)])
                else:
                    write_text(tags,family,mapping['lyrics'],[record['text']])
                for suffix,field in (('_LANGUAGE','lang'),('_DESCRIPTION','description')):
                    if record[field] and (field!='lang' or record[field]!='und'):
                        write_text(tags,family,extension(family,LYRIC_META[key]+suffix),[record[field]])
                continue
            if key in PAIR or key in PAIR.values():
                if family in ('ape','mp4') or (family=='asf' and key in ('discnumber','disctotal')):
                    if key in PAIR.values():continue
                    total=desired.get(PAIR[key],[])
                    if family=='mp4':tags['trkn' if key=='tracknumber' else 'disk']=[(int(vals[0]),int(total[0]) if total else 0)]
                    elif family=='ape':tags['Track' if key=='tracknumber' else 'Disc']=vals[0]+('/'+total[0] if total else '')
                    else:tags['WM/PartOfSet']=[ASFUnicodeAttribute(vals[0]+('/'+total[0] if total else ''))]
                    continue
            if family=='mp4' and key in MP4_MOVEMENT_INTS:
                tags[MP4_MOVEMENT_INTS[key]]=[int(vals[0])]
                continue
            if family=='mp4' and key in ('compilation','bpm'):
                tags['cpil' if key=='compilation' else 'tmpo']=bool(int(vals[0])) if key=='compilation' else [int(vals[0])]
                continue
            native=key[7:] if key.startswith('custom:') else mapping[key]
            if family=='mp4' and key.startswith('custom:'):native='----:com.apple.iTunes:'+native
            write_text(tags,family,native,vals)
        if family in ROLE_FAMILIES:
            performers=list(desired.get('performer',[]))
            if desired.get('performer_credit'):
                performers.extend(structured.performer_text(v) for v in structured.decode('performer_credit',desired['performer_credit']))
            if performers:write_text(tags,family,mapping['performer'],performers)
        ancillary_tags.scrub_audio(audio,inv.family)
        ancillary_tags.save_audio(audio,inv.family)
    reopened=read(path)
    check_chapters(timing,reopened)
    if not matches(reopened,desired):
        raise SafeMetadataError('Portable text read-back failed: '+mismatch_reason(reopened,desired))
    if snapshot_art(reopened)!=art:
        raise SafeMetadataError('Text write changed the selected embedded artwork')


@safe_io
def pictures(path,inventory=None):
    """Extract original artwork for conversion, without reading unrelated text."""
    inv=inventory or read(path);audio=inv.audio;result=[]
    def add(data,mime,typ,desc,width=0,height=0,depth=0,colors=0):
        if not data:
            raise legacy.TagAdapterError('Unsupported inherited picture representation')
        result.append(dict(data=bytes(data),mime=mime,type=int(typ),desc=desc,width=width,height=height,depth=depth,colors=colors))
    def flac_pic(q):add(q.data,q.mime,q.type,q.desc,q.width,q.height,q.depth,q.colors)
    if isinstance(audio,FLAC):
        for q in audio.pictures:flac_pic(q)
    if inv.family=='vorbis' and audio.tags:
        # Legacy COVERART has no role or reliable MIME information. Keep
        # all entries untyped and let the bounded image decoder identify them.
        legacy_images=audio.tags.get('coverart',[])
        hints=audio.tags.get('coverartmime',[])
        if hints and len(hints)!=len(legacy_images):
            raise legacy.TagAdapterError('Legacy artwork and MIME counts disagree')
        for encoded in legacy_images:
            if len(encoded)>36*1024*1024:
                raise legacy.TagAdapterError('Legacy artwork exceeds decoding budget')
            data=base64.b64decode(encoded,validate=True)
            add(data,'',0,'')
            result[-1]['legacy']=True
    for key,value in (audio.tags or {}).items():
        if not picture_key(inv.family,key,value):continue
        if inv.family=='id3':add(value.data,value.mime,value.type,value.desc)
        elif inv.family=='vorbis':
            if key.casefold()!='metadata_block_picture':continue
            for v in value:
                if len(v)>36*1024*1024:
                    raise legacy.TagAdapterError('Picture block exceeds decoding budget')
                flac_pic(Picture(base64.b64decode(v,validate=True)))
                if isinstance(audio,FLAC):result[-1]['legacy']=True
        elif inv.family=='mp4':
            for q in value:
                add(q,{MP4Cover.FORMAT_JPEG:'image/jpeg',MP4Cover.FORMAT_PNG:'image/png'}.get(q.imageformat),3,'')
        elif inv.family=='ape':
            offset,mime,canonical=ape_picture_info(value)
            typ=3 if key.casefold()=='cover art (front)' else 4 if key.casefold()=='cover art (back)' else 0
            add(value.value[offset:],mime,typ,'')
            # Force a private staged rewrite even if the raster already
            # matches. The same check runs again after both writer passes.
            if not canonical:result[-1]['legacy']=True
        elif inv.family=='asf':
            from .conversion import asf_picture
            result.extend(asf_picture(v) for v in value)
    return result


def picture_signatures(pics):
    return sorted((str(q.get('mime') or ''),q['type'],str(q.get('desc') or ''),hashlib.sha256(q['data']).hexdigest()) for q in pics)


def pictures_match(path,pics):
    current=pictures(path)
    return not any(q.get('legacy') for q in current) and picture_signatures(current)==picture_signatures(pics)


@safe_io
def install_pictures(path,pics):
    """Replace the entire picture inventory, including deliberate empty sets."""
    inv=read(path);audio=inv.audio
    ancillary_tags.require_supported(inv.ancillary)
    timing=inv.ancillary.get("chapter_timing")
    if pictures_match(path,pics) and not (timing and inv.ancillary.get('removable')):return
    # WAV and AIFF can contain recognized non-audio metadata chunks.
    # Clean the private RIFF/FORM stage before the first library save, not
    # only before the later text rewrite. Reopen using the new chunk offsets.
    if inv.ancillary.get('removable') and (isinstance(audio,(FLAC,legacy.WAVE,legacy.AIFF)) or inv.family=='mp4'):
        ancillary_tags.scrub_before_write(path,audio,inv.family,inv.ancillary)
        inv=read(path)
        ancillary_tags.require_supported(inv.ancillary)
        check_chapters(timing,inv)
        audio=inv.audio
    if audio.tags is None and pics:audio.add_tags()
    tags=audio.tags
    if tags is not None:
        for key,value in list(tags.items()):
            if picture_key(inv.family,key,value):del tags[key]
    def flac_pic(q):
        pic=Picture()
        for k,v in q.items():setattr(pic,k,v)
        return pic
    if isinstance(audio,FLAC):
        audio.clear_pictures()
        for q in pics:audio.add_picture(flac_pic(q))
    elif inv.family=='vorbis':
        if pics:tags['metadata_block_picture']=[base64.b64encode(flac_pic(q).write()).decode('ascii') for q in pics]
    elif inv.family=='id3':
        for q in pics:tags.add(id3.APIC(encoding=3,mime=q['mime'],type=q['type'],desc=q['desc'],data=q['data']))
    elif inv.family=='mp4':
        if pics:tags['covr']=[MP4Cover(q['data'],imageformat=MP4Cover.FORMAT_JPEG if q['mime']=='image/jpeg' else MP4Cover.FORMAT_PNG) for q in pics]
    elif inv.family=='ape':
        for q in pics:tags['Cover Art (Front)' if q['type']==3 else 'Cover Art (Back)']=APEBinaryValue(
            APE_PICTURE_PREFIX[q['mime']]+q['data'])
    elif inv.family=='asf':
        from mutagen.asf import ASFByteArrayAttribute
        if pics:tags['WM/Picture']=[ASFByteArrayAttribute(bytes([q['type']])+len(q['data']).to_bytes(4,'little')+
            (q['mime']+'\0'+q['desc']+'\0').encode('utf-16le')+q['data']) for q in pics]
    else:raise legacy.TagAdapterError('No safe picture writer for this format')
    if inv.family=='id3':
        if isinstance(audio,legacy.MP3):audio.save(v2_version=4,v1=0)
        else:audio.save(v2_version=4)
    else:audio.save()
    if timing is not None:check_chapters(timing,read(path))
    if not pictures_match(path,pics):
        raise SafeMetadataError('Selected embedded artwork failed read-back')
