"""Resolve canonical catalog facts and safe inherited text for one output.

No network requests, file changes or policy side effects. The plan is built
from the actual source inventory, and the same mapping is used for writing
and read-back. Core scalar identity stays authoritative.
"""
import hashlib
import json
import os
import re
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path
from . import metadata_fields as fields, metadata_facts, metadata_policy, portable_tags, embedded_art, measurements, structured_tags

VERSION=8
REQUIRED=('title','artist','album','albumartist','tracknumber','discnumber')
IDENTIFIERS={'musicbrainz_recordingid','musicbrainz_albumid','musicbrainz_releasetrackid',
             'musicbrainz_releasegroupid','musicbrainz_artistid','musicbrainz_albumartistid',
             'musicbrainz_workid','acoustid_id'}
WORK_MAP={'workcomposer':'composer','workwriter':'writer','worklyricist':'lyricist',
          'workarranger':'arranger','worktitle':'work','workiswc':'iswc'}
ADDITIONAL={'artists':'core','albumartists':'core'}
# Guard against rights bypass via alternate representations on disk.
RELATED=(('lyrics','lyrics_detail'),('syncedlyrics','timed_lyrics'),('performer','performer_credit'))
SKIP={'artistalias','isni','ipi','artist_credit'}
WORK_DETAILS={'worktype','worklanguage','workalias'}
ORDINALS={'movementnumber','movementtotal'}
MOVEMENT={'movement',*ORDINALS}
WORK_IDENTITY={'work','musicbrainz_workid'}
MULTIPLE_WORKS='Several recorded works cannot be represented as one work/movement association in flat tags.'
WORK_MISMATCH='Work-specific information requires one linked work with the same approved output title.'


def category(key):
    if key in ADDITIONAL:return ADDITIONAL[key]
    if key in fields.FIELDS:return fields.FIELDS[key].category
    return None


def safe_value(key,v):
    # Keep whitespace within lyrics and other music text, never raw credentials.
    if not isinstance(v,str):raise ValueError('Expected text tag')
    if key=='lyrics':
        fields.safe_text(v)
        return v
    if key in IDENTIFIERS:return fields.normalized_value('uuid',v)
    if key=='website':return fields.safe_text(v,url=True)
    if key in ('date','originaldate','recordingdate'):
        return fields.normalized_value('date',v)
    if key=='isrc':
        return fields.isrc(v)
    if key=='originalyear':
        if not re.fullmatch(r'[0-9]{1,4}',v):raise ValueError('Invalid original year')
        return str(fields.original_year(int(v)))
    if key in ORDINALS or key in ('tracknumber','discnumber','tracktotal','disctotal'):
        if not re.fullmatch(r'[0-9]+',v) or int(v)<1:raise ValueError('Invalid number')
        return str(int(v))
    if key in ('compilation','showmovement'):
        if v.casefold() in ('1','true','yes'):return '1'
        if v.casefold() in ('0','false','no'):return '0'
        raise ValueError('Invalid boolean')
    if key=='lossless_check':
        if v not in ('TRUE','INCONCLUSIVE','NOT_APPLICABLE'):raise ValueError('Invalid quality marker')
        return v
    return fields.safe_text(v)


def safe_values(key,values):
    if key in (ORDINALS|{'showmovement','originalyear'}) and len(values)!=1:return []
    if key in structured_tags.KEYS:
        try:
            clean=structured_tags.normalize(key,values)
            return sorted(clean) if key in structured_tags.TEXT_KEYS else clean
        except (ValueError,TypeError,KeyError,OverflowError):return []
    try:return [safe_value(key,v) for v in values]
    except (ValueError,TypeError,KeyError,OverflowError):return []


def text_values(fact):
    spec=fields.FIELDS[fact.field]
    scope=next((s for s in metadata_facts.SUBJECTS if getattr(fact,s+'_id')),None)
    normalized=fields.normalize(fact.field,scope,fact.values)
    if fact.field in structured_tags.KEYS:return [structured_tags.encode(fact.field,v) for v in normalized]
    return ['1' if v is True else '0' if v is False else measurements.tag_value(fact.field,v) if spec.category=='analysis' else str(v) for v in normalized]


def scope_of(fact):
    return next((s for s in metadata_facts.SUBJECTS if getattr(fact,s+'_id')),None)


UNSAFE='The value is invalid or may contain private information.'
RIGHTS='Redistribution permission is missing or withheld.'
DISABLED='This category is disabled for the selected output.'
CONFLICT='Competing values disagree. No alternative was chosen.'
VERSION_ONLY='Measurements must belong to this exact audio version.'
MAPPING='This format cannot safely store the field or all of its values.'


def resolved(track,asset,policy,derivative=False,marker=None,totals=None,reasons=None,selected=None,linked=None):
    if reasons is None:reasons={}
    def omit(key,reason):
        withheld.add(key)
        reasons[key]=reason
    from .metadata import canonical
    base=canonical(track,asset,totals=totals)
    if derivative:base['lossless_check']=marker or ''
    result={}
    withheld=set()
    unsupported=set()
    # Empty authoritative core fields suppress stale inherited IDs and aliases.
    reserved=set(base)|{'musicbrainz_trackid','artists','albumartists'}
    for k,v in base.items():
        if not v:continue
        vals=safe_values(k,[v])
        if vals:result[k]=vals
        else:omit(k,UNSAFE)
    required = REQUIRED
    if track.edition.local_state and not base.get('artist'):
        # Unknown performers stay blank, including on compilation tracks.
        required = tuple(k for k in REQUIRED if k != 'artist')
    if any(k not in result for k in required):
        raise ValueError('Required core metadata is missing or not safe for portable output')
    if selected is None:selected=list(metadata_facts.selected_for(track,asset))
    if linked is None:linked=list(metadata_facts.linked_works(track.recording_id)[:2])
    # Prefer manual facts, then track placement, recording, edition/medium,
    # album, and work. Do not choose arbitrary alternatives within a scope.
    priority={'track':0,'recording':1,'edition':2,'medium':3,'album':4,'work':5,'artist':6,'asset':0}
    candidates={}
    ambiguous_work_fields=set()
    denied_work_fields=set()
    for fact in selected:
        key=fact.field
        scope=scope_of(fact)
        if key=='artist_credit':
            # Only export ordered individual artists/IDs where they reproduce
            # the authoritative display credit and no manual core override.
            if scope not in ('track','recording','edition'):continue
            if scope=='recording' and any(f.field=='artist_credit' and f.track_id for f in selected):continue
            if scope=='edition':
                target='albumartist'; names='albumartists'; ids='musicbrainz_albumartistid'
                protected='album_artist' in track.edition.manual_fields
            else:
                target='artist';names='artists';ids='musicbrainz_artistid'
                protected='artist' in track.manual_fields or 'artist' in track.recording.manual_fields
            if protected or fact.rights!='allowed':
                omit(names,'The display credit has a manual override.' if protected else RIGHTS)
                continue
            try:
                credit=fields.normalize(key,scope,fact.values)
                if ''.join(v['name']+v['joinphrase'] for v in credit)==base.get(target):
                    result[names]=[v['name'] for v in credit]
                    result[ids]=[v['artist_id'] for v in credit]
                else:omit(names,'The ordered names do not reproduce the current artist credit.')
            except (ValueError,TypeError,KeyError):omit(names,UNSAFE)
            continue
        if key in SKIP:continue
        if key=='mediumtrackcount':
            # A medium observation can explain the core count, never replace it.
            reserved.add(key)
            if fact.rights!='allowed':omit(key,RIGHTS)
            elif not metadata_policy.includes(policy,category(key),fact.manual):omit(key,DISABLED)
            elif [str(v) for v in fact.values]!=result.get('tracktotal'):
                omit(key,'The medium count differs from the edition track list. Tracks on disc uses the edition list.')
            continue
        if key=='website' and scope!='artist':
            # Picard WEBSITE/WOAR means official artist site, not a release
            # or work webpage. Keep other scoped links in the catalog.
            reasons[key]='Only a confirmed artist website can use this field.'
            unsupported.add(key);continue
        if scope=='artist':
            if key=='website':
                if fact.artist_id==track.recording.artist_id and base.get('artist')==track.recording.artist.name:
                    candidates.setdefault('website',[]).append((fact,scope))
                continue
            if key!='artistsort':continue
            if fact.artist_id==track.recording.artist_id and base.get('artist')==track.recording.artist.name:
                candidates.setdefault('artistsort',[]).append((fact,scope))
            if fact.artist_id==track.edition.album_artist_id and base.get('albumartist')==track.edition.album_artist.name:
                candidates.setdefault('albumartistsort',[]).append((fact,scope))
            continue
        elif key=='mediumtitle':key='discsubtitle'
        else:key=WORK_MAP.get(key,key)
        cat=category(key)
        if scope=='work' and len(linked)!=1:
            # Facts attached to different works cannot be flattened into
            # a recording's credits just because some names happen to agree.
            ambiguous_work_fields.add(key)
            if fact.manual and fact.rights!='allowed':denied_work_fields.add(key)
            continue
        if key in reserved or not cat:continue
        if scope=='asset' and fact.source=='local_analysis' and not fact.manual:
            # Only the matching measurement snapshot can project local
            # estimates. A historical selected fact may have lost support.
            if not derivative:omit(key,'No reliable current measurement for this audio version.')
            else:omit(key,VERSION_ONLY)
            continue
        if scope=='asset' and derivative:
            # Measurements belong to the actual version, not a transcoded
            # publication profile.
            omit(key,VERSION_ONLY);continue
        candidates.setdefault(key,[]).append((fact,scope))
    movement_sources={}
    work_projection=set()
    for key,items in candidates.items():
        reserved.add(key)
        eligible=[]
        # An explicit manual decision is authoritative even when it withholds
        # output. Never fall back to another scope or inherited private text.
        manual=[(fact,scope) for fact,scope in items if fact.manual]
        if manual:
            rank=min(priority.get(scope,9) for fact,scope in manual)
            items=[(fact,scope) for fact,scope in manual if priority.get(scope,9)==rank]
            if any(fact.rights!='allowed' for fact,scope in items):
                omit(key,RIGHTS);continue
        for fact,scope in items:
            if fact.rights!='allowed' or not metadata_policy.includes(policy,category(key),fact.manual):
                omit(key,RIGHTS if fact.rights!='allowed' else DISABLED);continue
            try:vals=safe_values(key,text_values(fact))
            except (ValueError,TypeError,KeyError,OverflowError):vals=[]
            if vals:eligible.append(((not fact.manual,priority.get(scope,9)),vals))
            else:omit(key,UNSAFE)
        if not eligible:continue
        best=min(x[0] for x in eligible)
        alternatives=[v for p,v in eligible if p==best]
        if any(v!=alternatives[0] for v in alternatives[1:]):
            omit(key,CONFLICT);continue
        result[key]=alternatives[0]
        if key in MOVEMENT:movement_sources[key]=best
        if best[1]==priority['work']:work_projection.add(key)
    if ('movementnumber' in movement_sources and 'movementtotal' in movement_sources
            and movement_sources['movementnumber']!=movement_sources['movementtotal']):
        result.pop('movementtotal',None)
        omit('movementtotal','Movement number and total come from different catalog levels or decisions.')
    if ('movement' in movement_sources and 'movementnumber' in movement_sources
            and movement_sources['movement']!=movement_sources['movementnumber']):
        weaker=({'movement'} if movement_sources['movementnumber']<movement_sources['movement'] else ORDINALS)
        for key in weaker & result.keys():
            result.pop(key)
            omit(key,'Movement name and numbering come from different catalog levels or decisions; the stronger decision is kept.')
    for group in RELATED:
        if any(f.manual and f.rights!='allowed' and f.field in group for f in selected):
            reserved.update(group);withheld.update(group)
            for k in group:
                result.pop(k,None)
                reasons[k]=RIGHTS
    # A denied manual work decision must not be bypassed by an unrelated
    # inherited alias or alternative catalog level. Otherwise independently
    # supported recording/placement facts remain independent.
    for key in ambiguous_work_fields:
        if key in denied_work_fields or key not in result:
            reserved.add(key)
            result.pop(key,None)
            omit(key,RIGHTS if key in denied_work_fields else MULTIPLE_WORKS)
    # Even a single work's own credits/aliases must belong to the approved
    # work title being projected. Work-to-work part/medley links do not make
    # those other works direct performances.
    titles=[f for f in selected if f.field=='worktitle' and f.rights=='allowed' and f.work_id in linked]
    title_match=False
    if len(linked)==len(titles)==1:
        try:title_match=result.get('work')==safe_values('work',text_values(titles[0]))
        except (ValueError,TypeError,KeyError,OverflowError):pass
    if len(linked)==1 and result.get('musicbrainz_workid'):
        external_ids=list(metadata_facts.MetadataLink.objects.filter(
            recording_id=track.recording_id,target_work_id=linked[0],role='performance'
        ).order_by('target_external').values_list('target_external',flat=True).distinct()[:2])
        if external_ids and (len(external_ids)!=1 or result['musicbrainz_workid']!=[str(external_ids[0])]):
            title_match=False
            for key in (MOVEMENT|{'musicbrainz_workid','showmovement'}) & result.keys():
                result.pop(key)
                omit(key,'Selected work ID disagrees with recorded performance evidence.')
            reserved.update(MOVEMENT|{'showmovement'})
    if not title_match:
        for key in (work_projection|WORK_DETAILS) & result.keys():
            if key=='work':continue
            result.pop(key)
            omit(key,WORK_MISMATCH)
    return result,reserved,withheld,unsupported


def plan(track,asset,inventory,output,family=None,policy=None,derivative=False,marker=None,totals=None,
         path=None,candidates=(),analysis_mode=None,measured=None,album=None,source_pictures=None):
    policy=policy or metadata_policy.for_output(output)
    family=family or inventory.family
    reasons={}
    selected=list(metadata_facts.selected_for(track,asset))
    linked=list(metadata_facts.linked_works(track.recording_id)[:2])
    tags,reserved,withheld,unsupported=resolved(track,asset,policy,derivative,marker,totals,reasons,selected,linked)
    def suppress_inherited(keys,reason):
        for key in (set(keys)&inventory.values.keys())-reserved:
            withheld.add(key)
            reasons[key]=reason
        reserved.update(keys)
    # Never combine unrelated catalog and inherited movement groups. If
    # only the work was supplied by the catalog, carry inherited movement
    # data only when both its single title and external ID corroborate the
    # same selected work. A title match by itself does not establish this.
    if reserved.intersection(MOVEMENT):
        suppress_inherited(MOVEMENT,'The catalog supplies movement information for this placement.')
        if not reserved.intersection(WORK_IDENTITY):
            suppress_inherited({'work',*WORK_DETAILS},'The catalog movement decision does not identify the inherited work.')
    elif reserved.intersection(WORK_IDENTITY):
        same_work=(len(tags.get('work',[]))==1 and tags['work']==safe_values('work',inventory.values.get('work',[]))
                   and len(tags.get('musicbrainz_workid',[]))==1
                   and tags['musicbrainz_workid']==safe_values('musicbrainz_workid',inventory.values.get('musicbrainz_workid',[])))
        if not same_work:
            suppress_inherited(MOVEMENT,'The selected work does not corroborate the earlier embedded work and ID.')
    # This flag changes the player's display, not the track title. Do not
    # enable it from a relationship or automatically copy an inherited flag.
    suppress_inherited({'showmovement'},'Work/movement display requires an explicit authorized catalog decision.')
    for key in inventory.conflicts:
        withheld.add(key)
        reasons.setdefault(key,UNSAFE if key in inventory.unsupported else CONFLICT)
    for key in inventory.unsupported:
        reasons.setdefault(key,'The source tag has an unsupported representation or invalid data.')
    if set(inventory.conflicts)&MOVEMENT:
        # An incompatible inherited group must not produce a partly guessed
        # movement relationship. Confirmed catalog decisions are unaffected.
        suppress_inherited(MOVEMENT,'Inherited movement representations disagree or contain invalid data.')
    unsupported.update(inventory.unsupported)
    # A catalog decision suppresses alternate inherited native
    # representations so a rights decision cannot be bypassed by another tag.
    for group in RELATED:
        if reserved.intersection(group):
            for key in (inventory.values.keys() & set(group)) - reserved:
                withheld.add(key)
                reasons[key]='A catalog decision takes precedence over this related embedded field.'
            reserved.update(group)
    if 'syncedlyrics' in tags:
        try:
            converted=sorted(structured_tags.encode('timed_lyrics',structured_tags.parse_lrc(v)) for v in tags.pop('syncedlyrics'))
            # A default LRC track can coexist with a translation in ID3.
            # Never let two different bodies claim the same frame key.
            combined=sorted(set(converted+tags.get('timed_lyrics',[])))
            if not structured_tags.frame_unique(structured_tags.decode('timed_lyrics',combined)):
                tags.pop('timed_lyrics',None)
                withheld.update(('syncedlyrics','timed_lyrics'))
                reasons['syncedlyrics']=reasons['timed_lyrics']='Different timed lyrics use the same language and description.'
            else:tags['timed_lyrics']=combined
        except (ValueError,TypeError,KeyError):
            unsupported.add('syncedlyrics')
            reasons['syncedlyrics']='Use timestamped lines with at most one leading offset. Times must stay nonnegative. Use one line timestamp per line with ordered inline word times.'
    if 'lyrics_detail' in tags:
        detailed=structured_tags.decode('lyrics_detail',tags['lyrics_detail'])
        default=[v for v in detailed if v['lang']=='und' and not v['description']]
        if default:
            if len(default)!=1 or ('lyrics' in tags and tags['lyrics']!=[default[0]['text']]):
                tags.pop('lyrics',None);tags.pop('lyrics_detail',None)
                withheld.update(('lyrics','lyrics_detail'))
            else:
                tags['lyrics']=[default[0]['text']]
                remain=[v for v in detailed if v not in default]
                if remain:tags['lyrics_detail']=[structured_tags.encode('lyrics_detail',v) for v in remain]
                else:del tags['lyrics_detail']
    # Inherited version-dependent measurement tags are never blindly carried
    # onto another version; actual measured catalog facts take precedence.
    for key,vals in inventory.values.items():
        if key in reserved or key in tags:continue
        cat=category(key)
        if key in WORK_DETAILS and ('work' in reserved or len(inventory.values.get('work',[]))!=1):
            reasons[key]='Inherited work details require a single inherited work title without a catalog replacement.'
            withheld.add(key)
            continue
        if not cat or cat=='core' or key in IDENTIFIERS or cat=='analysis' or key=='website':
            reasons[key]=VERSION_ONLY if cat=='analysis' else 'Requires confirmed catalog information.'
            withheld.add(key)
            continue
        if not metadata_policy.includes(policy,cat):
            reasons[key]=DISABLED
            withheld.add(key)
            continue
        if key in portable_tags.USEFUL and policy['inheritance']=='standardized':
            reasons[key]='This field is excluded by the standardized inheritance setting.'
            withheld.add(key)
            continue
        # Existing lyrics may be legitimate, but redistribution rights cannot
        # be inferred from a tag. Keep safe existing lyrics on permanent
        # master/playback copies; share requires an allowed selected fact.
        if derivative and cat=='lyrics_notes' and key in ('lyrics','syncedlyrics','lyrics_detail','timed_lyrics'):
            reasons[key]='Sharing lyrics requires an approved catalog source.'
            withheld.add(key)
            continue
        clean=safe_values(key,vals)
        if clean:tags[key]=clean
        else:
            reasons[key]=UNSAFE
            withheld.add(key)
    if len(linked)>1 or len(tags.get('work',[]))>1 or len(tags.get('musicbrainz_workid',[]))>1:
        # The catalog preserves direct performance IDs and scoped work
        # relationships. Flat lists cannot safely encode their associations.
        for key in (MOVEMENT|WORK_DETAILS|{'musicbrainz_workid','showmovement'}) & tags.keys():
            tags.pop(key)
            withheld.add(key)
            reasons[key]=MULTIPLE_WORKS
    if 'movementtotal' in tags:
        if 'movementnumber' not in tags or int(tags['movementnumber'][0])>int(tags['movementtotal'][0]):
            del tags['movementtotal']
            withheld.add('movementtotal')
            reasons['movementtotal']='Total movements requires a movement number no greater than the total.'
    if 'work' not in tags:
        for key in WORK_DETAILS.intersection(tags):
            del tags[key]
            withheld.add(key)
            reasons[key]='Work details require an eligible work title.'
    custom_count=0
    if policy['inheritance']=='all' and all(k in policy['categories'] for k in metadata_policy.CATEGORIES):
        for name,vals in inventory.unknown.items():
            clean=safe_values('custom:'+name,vals)
            if clean:
                tags['custom:'+name]=clean;custom_count+=1
    if family!='id3' and 'lyrics' in tags and 'lyrics_detail' in tags:
        # Both would occupy the same native text field. Do not choose a
        # language, overwrite the default or mislabel an inherited body.
        for key in ('lyrics','lyrics_detail'):
            del tags[key]
            unsupported.add(key)
            reasons[key]='This format has one lyric field. Default and described lyrics would overwrite each other.'
    for key in structured_tags.TEXT_KEYS:
        if key in tags:tags[key]=sorted(tags[key])
    for key,vals in list(tags.items()):
        if not portable_tags.supported(family,key,vals):
            if category(key)=='core' and key not in ('artists','albumartists'):
                raise ValueError('Required core field lacks safe mapping: '+key)
            unsupported.add(key)
            reasons[key]={
                'timed_lyrics':('Each timed lyric track needs a distinct language and description.' if family=='id3' else
                    'This format accepts one timed track.' if len(vals)>1 else
                    'LRC cannot reproduce these exact line breaks and word times.'),
                'lyrics_detail':('Each lyric track needs a distinct language and description.' if family=='id3' else
                    'This format accepts one described lyric track.'),
                'performer_credit':'The target cannot preserve these performer and role pairs.',
                'contributor_credit':'A contributor role is unrecognized or the person and role cannot be separated reliably.',
            }.get(key,MAPPING)
            del tags[key]
    if 'movementtotal' in tags and 'movementnumber' not in tags:
        tags.pop('movementtotal')
        unsupported.add('movementtotal')
        reasons['movementtotal']='The target cannot retain the movement number required by this total.'
    if tags.get('showmovement')==['1'] and (len(tags.get('work',[]))!=1 or len(tags.get('movement',[]))!=1):
        tags.pop('showmovement')
        withheld.add('showmovement')
        reasons['showmovement']='Work/movement display needs one eligible work and one eligible movement name in this format.'
    if 'performer_credit' in tags and 'performer' in tags:
        paired={v['name'] for v in structured_tags.decode('performer_credit',tags['performer_credit'])}
        names=[v for v in tags['performer'] if v not in paired]
        if names:tags['performer']=names
        else:del tags['performer']
    # Record only known field names and counts. Never echo unknown names or
    # withheld values (which could themselves contain private information).
    report={'withheld_fields':sorted(k for k in withheld if category(k)),
            'unsupported_fields':sorted(k for k in unsupported if category(k)),
            'withheld_unknown_count':inventory.discarded+len(inventory.unknown)-custom_count,
            'ancillary':inventory.ancillary}
    result={'unknown_local_credit':bool(track.edition.local_state and not track.provenance.get('track_artist_credit')),
            'tags':tags,'report':report,'manual_fields':[f.field for f in selected if f.manual and (not derivative or not f.asset_id)]}
    if path is not None:
        pictures,art_report=embedded_art.plan(path,policy,family,candidates,inventory,raw=source_pictures)
        result['pictures']=pictures
        report['artwork']=art_report
    report['field_reasons']=reasons
    if measured is not None:
        measurements.apply(result,measured,family,policy,album)
    report['text_fields']=len(tags)
    # Measurement projection may replace a withheld inherited value.
    for bucket in ('withheld_fields','unsupported_fields'):
        report[bucket]=[k for k in report[bucket] if k not in tags and category(k)]
    for key in report['unsupported_fields']:
        if category(key)=='analysis':reasons[key]=MAPPING
    report['field_reasons']={k:reasons.get(k,MAPPING if k in report['unsupported_fields'] else CONFLICT)
                             for k in report['withheld_fields']+report['unsupported_fields']}
    result['signature']=hashlib.sha256(json.dumps({'version':VERSION,'tags':tags,
        'policy':metadata_policy.signature(policy),'analysis_mode':analysis_mode,'algorithm':measurements.VERSION,
        'pictures':portable_tags.picture_signatures(result.get('pictures',[])),
        'ancillary_policy':6 if family=='mp4' else 5},
        sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    return result


def matches(path,plan):
    return portable_tags.matches(portable_tags.read(path),plan['tags']) and (
        'pictures' not in plan or embedded_art.matches(path,plan['pictures']))


def check_private(path, created, parent_inode, *, after_edit=False):
    """Bind the stage entry to the exclusive create, including after a long proof."""
    from . import retention
    with retention.open_directory(path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (os.fstat(parent).st_ino != parent_inode or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or not os.path.samestat(info, created)
                or (not after_edit and info.st_ctime_ns != created.st_ctime_ns)):
            raise ValueError('Private metadata file changed or acquired another link')
        return info


@contextmanager
def create_private(path, parent_inode):
    from . import retention
    with retention.open_directory(path.parent) as parent:
        if os.fstat(parent).st_ino != parent_inode:
            raise ValueError('Staging directory changed before file creation')
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR
        with os.fdopen(os.open(path.name, flags, 0o666, dir_fd=parent), 'w+b') as stream:
            yield stream


def private_copy(source, path, parent_inode):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as inp:
        if not stat.S_ISREG(os.fstat(inp.fileno()).st_mode):
            raise ValueError('Expected a regular audio file')
        with create_private(path, parent_inode) as stream:
            shutil.copyfileobj(inp, stream, 1024*1024)
            stream.flush()
            return os.fstat(stream.fileno())


@contextmanager
def private_edit(path, created, parent_inode):
    """Tag libraries reopen paths. Keep every reopen on the same independent inode."""
    from . import retention
    with retention.open_directory(path.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), 'rb') as stream:
            info = check_private(path, created, parent_inode)
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError('Private metadata file changed before writing')
            yield Path('/proc/self/fd') / str(stream.fileno())
            check_private(path, created, parent_inode, after_edit=True)


class OutputWriteError(ValueError):
    """Only phase labels and safe portable verification summaries."""


def write(path,plan):
    # On a private stage only. Remove/replace risky images first; text
    # writer then verifies the selected picture inventory is unchanged.
    phase='Embedded artwork installation'
    try:
        if 'pictures' in plan:portable_tags.install_pictures(path,plan['pictures'])
        phase='Portable text installation'
        portable_tags.write(path,plan['tags'])
        phase='Final portable metadata read-back'
        inv=portable_tags.read(path)
        if not portable_tags.matches(inv,plan['tags']):
            raise portable_tags.SafeMetadataError('Final text read-back failed: '+portable_tags.mismatch_reason(inv,plan['tags']))
        phase='Final embedded artwork read-back'
        if 'pictures' in plan and not embedded_art.matches(path,plan['pictures']):
            raise portable_tags.SafeMetadataError('Final artwork inventory differs from the selected images')
    except portable_tags.SafeMetadataError as exc:
        raise OutputWriteError(phase+': '+str(exc)) from None
    except (OSError,ValueError,TypeError,RuntimeError):
        # Do not propagate library exception arguments containing arbitrary
        # inherited tags or paths. The phase makes retry diagnostics useful.
        raise OutputWriteError(phase+' failed; container and tag validation did not complete') from None
