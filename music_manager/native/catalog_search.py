"""Search established placements, including those with no retained audio."""
from django.db.models import Q
from . import local_identity, matching, identification_routes, catalog_agreement
from .models import Artwork, Track, ExternalIdentity, MetadataFact
from .album_context import mbid


def single(tags,key):
    values=tags.get(key) or []
    return values[0] if len(values)==1 else ''


def find(data,policy,local):
    tags=data['tags']
    album=single(tags,'album')
    title=single(tags,'title')
    hints=data.get('filename',{}) if policy['IDENTIFY_FILENAME_HINTS'] else {}
    rid=mbid(single(tags,'musicbrainz_albumid'))
    tid=mbid(single(tags,'musicbrainz_releasetrackid'))
    rec=mbid(single(tags,'musicbrainz_recordingid'))
    hits=identification_routes.recording_hits(policy,data)
    base=Track.objects.filter(edition__album__merged_into__isnull=True)
    def ids(kind,keys):
        return ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,
            entity_id__isnull=False,external_id__in=keys).values('entity_id')
    query=Q(pk__in=[])
    if tid:
        query |= Q(pk__in=ids('track',[tid]))
    if rid:
        query |= Q(edition_id__in=ids('edition',[rid]))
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
    if rec or hits:
        query |= Q(recording_id__in=ids('recording',hits|({rec} if rec else set())))
    for field,target in [('barcode','edition'),('isrc','recording'),('catalognumber','edition')]:
        value=data['identifiers'].get(field)
        if value:
            facts=MetadataFact.objects.filter(selected=True,field=field,values__contains=[value])
            query |= Q(**{target+'_id__in':facts.values(target+'_id')})
    if data.get('cover_hashes') and single(tags,'tracknumber'):
        query |= Q(edition_id__in=Artwork.objects.filter(sha256__in=data['cover_hashes']).values('edition_id'))
    gid=mbid(single(tags,'musicbrainz_releasegroupid'))
    if gid:
        query |= Q(edition__album_id__in=ids('album',[gid]))
    number=matching.number_key(single(tags,'tracknumber'))
    disc=matching.number_key(single(tags,'discnumber'))
    if number.isdecimal() and len(number)<10:
        base=base.filter(position=int(number))
    if disc.isdecimal() and len(disc)<10:
        base=base.filter(disc=int(disc))
    rows=list(base.filter(query).select_related('edition','recording__artist').order_by('pk')[:33])
    options=[]
    # Exact matches keep their separate decision path. Acoustic suggestions
    # must still compete in the full catalog set, including the uniqueness check.
    exact_ids = {o['local_track_id'] for o in catalog_agreement.exact_rows(local)}
    acoustic = {o['local_track_id']: o for o in local if o['method'] == 'acoustic'}
    art=set(Artwork.objects.filter(edition_id__in=[t.edition_id for t in rows],
        sha256__in=data.get('cover_hashes',[])).values_list('edition_id',flat=True))
    for track in rows[:32]:
        if str(track.pk) in exact_ids:
            continue
        option=local_identity.candidate(track,data,'catalog_lookup')
        prior = acoustic.get(option['local_track_id'])
        if prior and all(prior[k] == option[k] for k in ('recording_uuid', 'edition_uuid', 'disc', 'position')):
            # Keep both sources without counting similarity as recording proof.
            option.update(acoustic_suggestion=True, similarity=prior['similarity'],
                          distinct_audio=prior.get('distinct_audio', 0))
        if track.edition_id in art:
            option['same_cover']=True
        if (not option['conflicts'] or
                tid in option['catalog_tracks'] or rid in option['catalog_releases'] or
                matching.title_relation(title_key,track.title)=='same' or option.get('same_cover')):
            options.append(option)
    # Candidates remain advisory unless the complete indexed set supports
    # one placement with independent audio/recording and edition evidence.
    if len(rows)>32 or exact_ids or not all(
            single(tags,k) for k in ('album','artist','title','tracknumber','discnumber')):
        return options,None
    possible=[o for o in options if not o['conflicts'] and o['duration_delta_ms'] is not None and
              o['duration_delta_ms']<=min(2000,policy['IDENTIFY_DURATION_MS'])]
    if len(possible)!=1:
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

