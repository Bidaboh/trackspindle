"""Local audio evidence and conservative internal release placement candidates."""
from pathlib import Path
import re
from django.db.models import Q
from . import matching as m
from .models import Location, ExternalIdentity, Track

def filename(path):
    path=Path(path)
    title=path.stem
    result={'filename':path.name,'parent':path.parent.name,'title_hint':title}
    flat=re.fullmatch(r'(.+?) - \((\d{4})\) (.+?) - (?:(\d+)[.-])?(\d+) - (.+)',title)
    if flat:
        result.update(artist_hint=flat[1],year_hint=flat[2],album_hint=flat[3],disc_hint=flat[4] or '',track_hint=flat[5],title_hint=flat[6])
        return result
    prefix=re.fullmatch(r'(?:(\d+)[.-])?(\d+)\s*[-.]\s*(.+)',title)
    if prefix:
        result.update(title_hint=prefix[3],track_hint=prefix[2],disc_hint=prefix[1] or '')
    parent=path.parent
    disc=re.fullmatch(r'(?:cd|disc|disk)\s*[- ]?(\d+)',parent.name,re.I)
    if disc:
        result['disc_hint']=result.get('disc_hint') or disc[1]
        parent=parent.parent
    after=re.fullmatch(r'(.+) \((\d{4})\)',parent.name)
    before=re.fullmatch(r'\((\d{4})\) (.+)',parent.name)
    if after:
        result.update(album_hint=after[1],year_hint=after[2],albumartist_hint=parent.parent.name)
    elif before:
        result.update(album_hint=before[2],year_hint=before[1],albumartist_hint=parent.parent.name)
    return result

def track_artist(track):
    if 'artist' in track.manual_fields and 'track_artist_credit' in track.provenance:
        return track.provenance['track_artist_credit']
    if 'artist' not in track.recording.manual_fields and track.provenance.get('track_artist_credit'):
        return track.provenance['track_artist_credit']
    return track.recording.artist.name if track.recording.artist else ''

def text_for(track):
    edition=track.edition
    return {'title':track.title,'artist':track_artist(track),
            'album':edition.title,'albumartist':edition.album_artist_credit,'date':edition.date,
            'discnumber':str(track.disc),'tracknumber':str(track.position),'releasecountry':edition.country}

def candidate(track,data,method,similarity=None):
    text=text_for(track)
    tags=data['tags']
    conflicts=[k for k,v in text.items() if tags.get(k) and (len(set(tags[k]))!=1 or m.compare_tag(k,tags[k][0],v) is not True)]
    keys=[('musicbrainz_albumid','edition',track.edition_id),('musicbrainz_recordingid','recording',track.recording_id),
          ('musicbrainz_releasetrackid','track',track.pk),('musicbrainz_trackid','recording',track.recording_id),
          ('musicbrainz_trackid','track',track.pk)]
    entities={pk for _,_,pk in keys}
    mapping={}
    for kind,pk,external in ExternalIdentity.objects.filter(provider='musicbrainz',entity_id__in=entities).values_list('kind','entity_id','external_id'):
        mapping.setdefault((kind,pk),set()).add(external.casefold())
    link = track.recording.provenance.get("local_link")
    if track.edition.local_state and link:
        mapping.setdefault(("recording", track.recording_id), set()).add(link["recording"])
    expected={}
    for field,kind,pk in keys:
        expected.setdefault(field,set()).update(mapping.get((kind,pk),set()))
    for field,values in expected.items():
        if tags.get(field) and not {str(v).casefold() for v in tags[field]}<=values:
            conflicts.append(field)
    duration=data['technical'].get('duration_ms') or 0
    known=track.recording.duration_ms
    recordings=mapping.get(('recording',track.recording_id),set())
    return {'local_track_id':str(track.pk),'method':method,
            'edition_uuid':str(track.edition_id), 'local_state':track.edition.local_state,
            'recording_uuid':str(track.recording_id),
            'evidence_recording_id':next(iter(recordings)) if len(recordings)==1 else None,'text':text,'disc':track.disc,'position':track.position,
            'exact_bytes':method=='exact_bytes','conflicts':conflicts,'mismatches':conflicts,
            'id_conflict':any(k.startswith('musicbrainz_') for k in conflicts),
            'duration_delta_ms':abs(duration-known) if duration and known else None,
            'similarity':similarity,'score':(100 if method=='exact_bytes' else 90 if method=='exact_pcm' else 60)-10*len(conflicts)}

def matches(asset,data,location_id,acoustic_matches=()):
    # Distinct track placements, not one row per derivative or hardlink.
    exact=Q(asset=asset)
    pcm=Q(asset__pcm_sha256=asset.pcm_sha256) if asset.pcm_sha256 else Q(pk__in=[])
    acoustic_ids={v['asset_id']:v['similarity'] for v in acoustic_matches}
    rows=Location.objects.filter(exact|pcm|Q(asset_id__in=acoustic_ids),role__in=['pre-share','jellyfin','share'],
        present=True,track__isnull=False).exclude(pk=location_id)
    options={}
    for row in rows.select_related('asset','track__edition','track__recording__artist').iterator(chunk_size=500):
        method='exact_bytes' if row.asset_id==asset.pk else 'exact_pcm' if asset.pcm_sha256 and row.asset.pcm_sha256==asset.pcm_sha256 else 'acoustic'
        priority={'exact_bytes':3,'exact_pcm':2,'acoustic':1}
        current=options.get(row.track_id)
        if current and priority[current['method']]>=priority[method]:
            continue
        options[row.track_id]=candidate(row.track,data,method,acoustic_ids.get(str(row.asset_id)))
    return sorted(options.values(),key=lambda v:(-v['score'],v['local_track_id']))

def choose(options,data):
    exact=[v for v in options if v['method'] in ('exact_bytes','exact_pcm')]
    if len(exact)!=1 or exact[0]['conflicts']:
        return None
    choice=exact[0]
    # Another intended placement may have no retained audio yet.
    if choice.get('recording_uuid') and Track.objects.filter(
            recording_id=choice['recording_uuid']).exclude(pk=choice['local_track_id']).exists():
        return None
    tags=data['tags']
    # Acoustic evidence is never an automatic release placement. Even exact
    # PCM needs independent edition evidence; a conflicting edition is review.
    if choice['exact_bytes'] or (all(tags.get(k) for k in ('album','tracknumber','title','artist','date','albumartist'))
        and choice['duration_delta_ms'] is not None and choice['duration_delta_ms']<=2000):
        return choice
    return None
