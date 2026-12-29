"""Prospective group discovery. No peer can approve a placement."""
from hashlib import sha256
import json
import uuid

from django.db import transaction
from django.db.models import F, Q, Case, When, Value, IntegerField
from . import matching as m, queue
from .metadata_fields import safe_display
from .models import AlbumObservation, MetadataCopy
from .path_hints import album_directory

WINDOW = 160


def digest(*parts):
    return sha256(json.dumps(parts).encode()).hexdigest()


def mbid(value):
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return ''


def describe(job, asset, data, local, policy):
    tags = data['tags']
    hints = data['filename'] if policy['IDENTIFY_FILENAME_HINTS'] else {}
    ambiguous = []
    def field(key, hint=None):
        values = tags.get(key) or []
        if len(values) > 1:
            ambiguous.append(key)
            return ''
        return values[0] if values else hints.get((hint or key)+'_hint','')

    album = m.discovery_text(field('album') or hints.get('folder_album_hint'))
    artist = m.discovery_text(field('albumartist') or hints.get('folder_artist_hint'))
    tagged = mbid(field('musicbrainz_albumid'))
    exact = [v for v in local if v['method'] in ('exact_pcm','exact_bytes')]
    anchors = {mbid(r) for v in exact for r in v['catalog_releases']} - {''}
    if len(anchors | ({tagged} if tagged else set())) > 1:
        # An independently tagged release may be another placement of the
        # same recording. The worker rechecks the complete catalog mapping.
        if not tagged or not exact or any(not v['evidence_recording_id'] or v['local_state'] for v in exact) or len({
                (v['recording_uuid'],v['evidence_recording_id']) for v in exact})!=1:
            ambiguous.append('edition')
    release = tagged or (next(iter(anchors)) if len(anchors)==1 else '')
    recordings = {}
    def support(value, strength):
        rid = mbid(value)
        if rid:
            recordings[rid] = max(strength, recordings.get(rid,0))
    for option in local:
        support(option.get('evidence_recording_id'), 5 if option in exact else 2)
    if policy['IDENTIFY_ACOUSTID']:
        for hit in data.get('acoustid',{}).get('matches',[]):
            if hit['score']*100 >= policy['IDENTIFY_ACOUSTID_MIN']:
                support(hit['recording_id'], 2)
    support(field('musicbrainz_recordingid'), 3)
    loc = job.location
    scope = (loc.role, loc.root)
    folder = str(album_directory(loc.relative_path))
    barcode = data['identifiers'].get('barcode','')
    keys = dict(folder=digest(scope,folder) if hints and folder!='.' else '',
                album=digest(scope,album,artist) if album and artist else '',
                release=digest(scope,release) if release else '',
                barcode=digest(scope,barcode.zfill(13)) if barcode else '')
    lineage=set(MetadataCopy.objects.filter(output=asset).values_list('source__sha256',flat=True).distinct()[:2])
    roots={asset.sha256,asset.pcm_sha256} - {'',None}
    roots.update(lineage)
    if len(exact)==1:
        roots.add('placement/'+exact[0]['local_track_id'])
    row = dict(roots=sorted(roots),job=str(job.pk), audio=asset.pcm_sha256 or asset.sha256, file=asset.sha256,
               album=album, artist=artist, release=release, barcode=barcode,
               disc=m.number_key(field('discnumber','disc')), position=m.number_key(field('tracknumber','track')),
               title=field('title'), fragment=hints.get('fragment_hint',''),
               duration=data['technical'].get('duration_ms'), recordings=recordings,
               track=mbid(field('musicbrainz_releasetrackid')), ambiguous=ambiguous,
               path_enabled=bool(hints), sidecars=policy['IDENTIFY_SIDECARS'], codes=data['identifiers'],
               acoustic_policy=[policy[k] for k in ('IDENTIFY_ACOUSTID','IDENTIFY_ACOUSTID_MIN',
                                                     'IDENTIFY_LOCAL_ACOUSTIC','IDENTIFY_SECTIONS','IDENTIFY_LOCAL_SIMILARITY')])
    positions = {str(c['position']) for c in data['disc_evidence']['claims']
                 if c.get('structured') or (c.get('offsets') and c.get('crc')!='differ')}
    if any(c.get('image') for c in data['disc_evidence']['claims']):
        ambiguous.append('multi-track disc image')
    if row['position']:
        positions.add(row['position'])
    if len(positions)==1:
        row['position']=positions.pop()
    elif positions:
        ambiguous.append('sidecar position')
    def single(key):
        values=tags.get(key) or []
        return values[0] if len(values)==1 else ''
    seeds=set()
    if policy['IDENTIFY_ACOUSTID']:
        seeds.update(v['recording_id'] for v in data.get('acoustid',{}).get('matches',[])
                     if v['score']*100>=policy['IDENTIFY_ACOUSTID_MIN'])
    acoustic_ids = sorted(seeds)
    seeds.update(key for key,value in recordings.items() if value>=3)
    # Preserve the distinction between embedded IDs, inferred catalog
    # anchors and independent acoustic evidence for later peer decisions.
    row.update(tag_release=tagged, acoustic_ids=acoustic_ids,
        tag_albumartist=(tags.get('albumartist') or [''])[0] if len(tags.get('albumartist') or [])==1 else '',
        acoustic_complete=(data.get('acoustid') or {}).get('status') == 'complete',
        legacy_ids=sorted({mbid(v) for v in tags.get('musicbrainz_trackid', [])}),
        conflicting_totals=any(len(tags.get(k) or []) > 1 for k in ('tracktotal','disctotal')),
        version_tags=tags.get('edition_version', []))
    row.update(path_title=hints.get('title_hint',''),tag_artist=single('artist'),tag_recording=single('musicbrainz_recordingid'),
               compilation=m.discovery_text(single('albumartist')) in ('various','various artists','va') or
                   single('compilation').lower() in ('1','yes','true'),
               packed=hints.get('packed_hint',''),side=hints.get('side_hint',''),tag_album=m.discovery_text(single('album')),tag_title=single('title'),
               tag_position=m.number_key(single('tracknumber')),tag_disc=m.number_key(single('discnumber')),
               tag_conflict=any(len(tags.get(k) or [])>1 for k in
                   ('artist','title','album','albumartist','date','musicbrainz_recordingid','musicbrainz_albumid')),
               seed=next(iter(seeds)) if len(seeds)==1 else '',
               tag_total=m.number_key(single('tracktotal')),disc_total=m.number_key(single('disctotal')),
               disc_evidence=data['disc_evidence'])
    return keys, row


def collect(job, asset, data, local, policy):
    keys, focus = describe(job,asset,data,local,policy)
    with transaction.atomic():
        queue.owned(job)
        AlbumObservation.objects.update_or_create(job=job, defaults={**keys,'evidence':focus})
    scope = Q(pk__in=[])
    for name, key in keys.items():
        if key:
            scope |= Q(**{name:key})
    priority=Case(*(When(**{k:v},then=Value(rank)) for rank,k in enumerate(
        ('release','barcode','album','folder')) if (v:=keys[k])),default=Value(5),output_field=IntegerField())
    peers = AlbumObservation.objects.filter(
        scope, job__location__present=True, job__generation=F('job__location__generation'),
        job__signature=F('job__location__signature')).exclude(job=job).exclude(
        job__state__in=('failed','cancelled','superseded')).filter(
            evidence__path_enabled=focus['path_enabled'],evidence__sidecars=focus['sidecars'],
            evidence__acoustic_policy=focus['acoustic_policy']).order_by(priority,'job_id').values(
            *keys, 'evidence','job__location__asset__sha256','job__location__relative_path')[:WINDOW*3+1]
    rows = [focus]
    summary = dict(duplicates=0, excluded=0, incomplete=False, bases={}, conflicts=[])
    summary['inputs'] = []
    def describe_input(row, path, bases, kind):
        name = safe_display(path.rsplit('/', 1)[-1]) if path else None
        summary['inputs'].append(dict(job=row['job'], name=name or 'Filename withheld',
            disc=row['disc'], number=row['position'], bases=bases, kind=kind))
    describe_input(focus, job.location.relative_path, [], 'This file')
    seen = set(focus['roots'])
    for i, entry in enumerate(peers):
        if i==WINDOW*3:
            summary['context_limited']=True
            break
        other = entry['evidence']
        bases = [key for key,value in keys.items() if value and value == entry[key]]
        anchored = 'release' in bases or 'barcode' in bases
        disagree = any(focus[k] and other[k] and focus[k]!=other[k] for k in ('album','artist'))
        if (other['file'] != entry['job__location__asset__sha256'] or
                other['path_enabled'] != focus['path_enabled'] or other.get('sidecars') != focus['sidecars'] or
                other['acoustic_policy'] != focus['acoustic_policy'] or
                (not anchored and (disagree or ('folder' in bases and
                 not (focus['album'] and other['album']) and not (focus['position'] and other['position']))))):
            summary['excluded'] += 1
            continue
        if seen.intersection(other.get('roots',[other['audio'],other['file']])):
            summary['duplicates'] += 1
            if any(other[k] and focus[k] and other[k]!=focus[k] for k in ('release','disc','position')) and (
                    focus['audio']==other['audio'] or focus['file']==other['file']):
                summary['conflicts'].append('Duplicate audio has different placement claims')
            continue
        if len(rows)>WINDOW:
            summary['context_limited']=True
            break
        seen.update(other.get('roots',[other['audio'],other['file']]))
        kind = ('Shared release' if 'release' in bases else 'Shared barcode' if anchored
                else 'Shared folder' if 'folder' in bases else 'Album and artist only')
        describe_input(other, entry['job__location__relative_path'], bases, kind)
        rows.append(other)
        summary['bases'][other['job']] = bases
    if focus['ambiguous']:
        summary['conflicts'].append('Conflicting source claims for '+', '.join(focus['ambiguous']))
    from .album_patterns import issues
    summary['patterns']=issues(rows)
    summary['members'] = len(rows)
    return rows, summary
