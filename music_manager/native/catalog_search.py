"""Search established placements, including those with no retained audio."""
from django.db.models import Q
from django.db.models.fields.json import KT
from . import local_identity, matching, identification_routes, catalog_agreement
from .models import Artwork, Track, ExternalIdentity, MetadataFact, Recording
from .album_context import mbid


def single(tags,key):
    values=tags.get(key) or []
    return values[0] if len(values)==1 else ''


def linked_recordings(keys):
    # Only the current staff link can support a local placement. Lookup,
    # superseded and dismissed evidence never constitutes a provider mapping.
    return (Recording.objects.alias(linked_mbid=KT('provenance__local_link__recording'))
            .filter(linked_mbid__in=keys).values('pk'))


def compatible(option,policy):
    # Missing timing cannot authorize a placement or eliminate an otherwise
    # matching competitor. Use the same tag comparison on both passes.
    delta=option['duration_delta_ms']
    return not option['conflicts'] and (delta is None or delta<=min(2000,policy['IDENTIFY_DURATION_MS']))


def provider_block(choice,data,policy):
    """A fallback using the same recording must not bypass a local tie."""
    if not policy['IDENTIFY_CATALOG']:
        return ''
    tags=data['tags']
    if (mbid(single(tags,'musicbrainz_albumid'))==choice['release_id']
            and mbid(single(tags,'musicbrainz_releasetrackid'))==choice['track_id']):
        # Independent, explicit placement. All ordinary provider gates remain.
        return ''
    recording=choice['recording_id']
    slots={'disc':choice['disc'],'position':choice['position']}
    for field,key in (('disc','discnumber'),('position','tracknumber')):
        value=matching.number_key(single(tags,key))
        if value.isdecimal() and len(value)<10:
            slots[field]=int(value)
    base=(Track.objects.filter(edition__album__merged_into__isnull=True,**slots)
          .select_related('edition__album_artist','recording__artist').order_by('pk'))
    rows=list(base.filter(edition__local_state__in=('draft','confirmed'),
                          recording_id__in=linked_recordings([recording]))[:33])
    if not rows:
        return ''
    if len(rows)<=32:
        canonical=ExternalIdentity.objects.filter(provider='musicbrainz',kind='recording',
            external_id=recording,entity_id__isnull=False).values('entity_id')
        rows.extend(base.filter(recording_id__in=canonical).exclude(
            pk__in=[t.pk for t in rows])[:33-len(rows)])
    if len(rows)>32:
        return 'More than 32 related placements require comparison. Search by track ID.'
    if len(rows)>1:
        mapping=local_identity.mappings(rows)
        matches=[track for track in rows if compatible(
            local_identity.candidate(track,data,'catalog_lookup',mapping=mapping),policy)]
        if len(matches)>1 and any(t.edition.local_state for t in matches):
            return 'Multiple placements fit this linked recording. Compare the editions before approval.'
    return ''


def find(data,policy,local,*,summary=None):
    tags=data['tags']
    album=single(tags,'album')
    title=single(tags,'title')
    hints=data.get('filename',{}) if policy['IDENTIFY_FILENAME_HINTS'] else {}
    rid=mbid(single(tags,'musicbrainz_albumid'))
    tid=mbid(single(tags,'musicbrainz_releasetrackid'))
    rec=mbid(single(tags,'musicbrainz_recordingid'))
    legacy=mbid(single(tags,'musicbrainz_trackid'))
    hits=identification_routes.recording_hits(policy,data)
    base=Track.objects.filter(edition__album__merged_into__isnull=True)
    def ids(kind,keys):
        return ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,
            entity_id__isnull=False,external_id__in=keys).values('entity_id')
    query=Q(pk__in=[])
    album_key=album or hints.get('album_hint','')
    title_key=title or hints.get('title_hint','')
    alternate=single(tags,'alternatealbum')
    if len(alternate)>=3:
        query |= Q(edition__title__iexact=alternate)
    for name in ('artist','albumartist'):
        credit=single(tags,name)
        if not credit or not title_key or len(title_key)<3:
            continue
        from .models import ArtistAlias
        aliases=ArtistAlias.objects.filter(normalized_name=matching.normalize(credit),
            artist__merged_into__isnull=True).values('artist_id')
        relation='recording__artist_id__in' if name=='artist' else 'edition__album_artist_id__in'
        query |= Q(title__iexact=title_key,**{relation:aliases})
    if len(album_key)>=3:
        query |= Q(edition__title__iexact=album_key)
    if len(title_key)>=3 and not album_key:
        query |= Q(title__iexact=title_key)
    for field,target in [('barcode','edition'),('isrc','recording'),('catalognumber','edition')]:
        value=data['identifiers'].get(field)
        if value:
            facts=MetadataFact.objects.filter(selected=True,field=field,values__contains=[value])
            query |= Q(**{target+'_id__in':facts.values(target+'_id')})
    if data.get('cover_hashes') and single(tags,'tracknumber'):
        query |= Q(edition_id__in=Artwork.objects.filter(sha256__in=data['cover_hashes']).values('edition_id'))
    gid=mbid(single(tags,'musicbrainz_releasegroupid'))
    tracks=base
    number=matching.number_key(single(tags,'tracknumber'))
    disc=matching.number_key(single(tags,'discnumber'))
    if number.isdecimal() and len(number)<10:
        base=base.filter(position=int(number))
    if disc.isdecimal() and len(disc)<10:
        base=base.filter(disc=int(disc))
    # Reserve the front of the same 32-placement shortlist for explicit IDs.
    # A release-track ID identifies a specific slot even when the claimed
    # position disagrees. Keep that conflict visible for manual comparison.
    rows=[]
    seen=set()
    def include(source,condition):
        remaining=33-len(rows)
        if remaining<=0:
            return
        found=source.filter(condition).exclude(pk__in=seen).select_related(
            'edition__album_artist','recording__artist').order_by('pk')[:remaining]
        for track in found:
            rows.append(track)
            seen.add(track.pk)
    if tid:
        include(tracks,Q(pk__in=ids('track',[tid])))
    if legacy and legacy!=tid:
        include(tracks,Q(pk__in=ids('track',[legacy])))
    recordings={rec,legacy}-{''}
    if rid:
        edition=Q(edition_id__in=ids('edition',[rid]))
        if recordings:
            include(base,edition & Q(recording_id__in=ids('recording',recordings)))
        include(base,edition)
    for keys in (recordings,hits-recordings):
        if keys:
            include(base,Q(recording_id__in=ids('recording',keys)))
            include(base,Q(edition__local_state__in=('draft','confirmed'),
                           recording_id__in=linked_recordings(keys)))
    if gid:
        include(base,Q(edition__album_id__in=ids('album',[gid])))
    include(base,query)
    # A tracklist copy can share a recording without sharing a literal album
    # title or alias. Enumerate *all* siblings in the claimed slot before
    # comparing tags. The same inclusive window is rebuilt under the catalog
    # lock. An extra row makes both passes advisory only.
    if rows and number and disc:
        include(base,Q(recording_id__in={t.recording_id for t in rows}))
    if summary is not None:
        summary.update(catalog_inspected=min(len(rows),32),catalog_overflow=len(rows)>32)
    options=[]
    # Exact matches keep their separate decision path. Acoustic suggestions
    # must still compete in the full catalog set, including the uniqueness check.
    exact_ids = {o['local_track_id'] for o in catalog_agreement.exact_rows(local)}
    acoustic = {o['local_track_id']: o for o in local if o['method'] == 'acoustic'}
    art=set(Artwork.objects.filter(edition_id__in=[t.edition_id for t in rows],
        sha256__in=data.get('cover_hashes',[])).values_list('edition_id',flat=True))
    selected=[t for t in rows[:32] if str(t.pk) not in exact_ids]
    mapping=local_identity.mappings(selected)
    for track in selected:
        option=local_identity.candidate(track,data,'catalog_lookup',mapping=mapping)
        if len(rows)>32:
            option['catalog_overflow']=True
        prior = acoustic.get(option['local_track_id'])
        if prior and all(prior[k] == option[k] for k in ('recording_uuid', 'edition_uuid', 'disc', 'position')):
            # Keep both sources without counting similarity as recording proof.
            option.update(acoustic_suggestion=True, similarity=prior['similarity'],
                          distinct_audio=prior.get('distinct_audio', 0))
        if track.edition_id in art:
            option['same_cover']=True
        if (not option['conflicts'] or
                tid in option['catalog_tracks'] or legacy in option['catalog_tracks']
                or option['evidence_recording_id'] in recordings or rid in option['catalog_releases'] or
                matching.title_relation(title_key,track.title)=='same' or option.get('same_cover')):
            options.append(option)
    # Candidates remain advisory unless the complete indexed set supports
    # one placement with independent audio/recording and edition evidence.
    if len(rows)>32 or exact_ids or not all(
            single(tags,k) for k in ('album','artist','title','tracknumber','discnumber')):
        return options,None
    possible=[o for o in options if compatible(o,policy)]
    if len(possible)!=1 or possible[0]['duration_delta_ms'] is None:
        return options,None
    candidate=possible[0]
    recording=candidate['evidence_recording_id']
    if not recording or not (rec==recording or hits=={recording}):
        return options,None
    if candidate['local_state']=='confirmed':
        if not (hits=={recording} and single(tags,'date')==candidate['text']['date']
                and single(tags,'date') and single(tags,'albumartist') and single(tags,'tracktotal')):
            return options,None
    elif not (rid and candidate['catalog_releases']==[rid] and tid and candidate['catalog_tracks']==[tid]):
        return options,None
    if catalog_agreement.local_block(candidate,data,policy):
        return options,None
    candidate.update(route='Established catalog placement',recording_match=True,edition_match=True)
    return options,candidate

