"""Local audio evidence and conservative internal release placement candidates."""
from django.db.models import Case, Count, FloatField, Max, Value, When
from . import matching as m
from .catalog_manifest import recording_duration
from .identification_evidence import digest
from .models import AudioAsset, MetadataCopy, Location, ExternalIdentity, Track

# Limits apply to evidence displayed for one lookup. An overflow is always
# ambiguous and cannot prove either recording agreement or a unique placement.
EXACT_WINDOW=64
ACOUSTIC_WINDOW=64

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

def mappings(tracks):
    entities=sorted({pk for t in tracks for pk in (t.pk,t.edition_id,t.recording_id)})
    result={}
    for start in range(0,len(entities),500):
        rows=ExternalIdentity.objects.filter(provider='musicbrainz',kind__in=('edition','track','recording'),
            entity_id__in=entities[start:start+500]).values_list('kind','entity_id','external_id')
        for kind,pk,external in rows.iterator(chunk_size=500):
            result.setdefault((kind,pk),set()).add(external.casefold())
    return result


def comparison_states(evidence, tags, *, compared=None):
    """Explain unresolved file claims without weakening any worker checks.

    Older records kept only a unique recording ID. Its absence cannot tell us
    whether there were zero or several mappings at the time of the comparison.
    """
    text=evidence.get('text') or {}
    states={}
    for key,proposed in text.items():
        source=tags.get(key)
        if not source:
            continue
        if not proposed:
            states[key]='missing'
        elif len(set(source))!=1:
            states[key]='unverified'
        else:
            result=compared[key] if compared is not None else m.compare_tag(key,source[0],proposed)
            if result is not True:
                states[key]='different' if result is False else 'unverified'
    recordings=evidence.get('catalog_recordings')
    if recordings is None and evidence.get('evidence_recording_id'):
        recordings=[evidence['evidence_recording_id']]
    tracks=evidence.get('catalog_tracks')
    for key,sets in (
            ('musicbrainz_albumid',[evidence.get('catalog_releases')]),
            ('musicbrainz_recordingid',[recordings]),
            ('musicbrainz_releasetrackid',[tracks]),
            ('musicbrainz_trackid',[tracks,recordings])):
        if not tags.get(key):
            continue
        known={v.casefold() for values in sets if isinstance(values,list)
               for v in values if isinstance(v,str) and v}
        claimed={str(v).casefold() for v in tags[key]}
        if claimed<=known:
            continue
        # Picard's track ID can describe a recording or a release track.
        # A partial mapping cannot disprove the other interpretation.
        if any(not isinstance(values,list) for values in sets):
            states[key]='unverified'
        elif not known:
            states[key]='missing'
        elif not all(sets) or len(claimed)!=1:
            states[key]='unverified'
        else:
            from .identity import valid_external_id
            states[key]='different' if all(map(valid_external_id,known|claimed)) else 'unverified'
    return states


def candidate(track,data,method,similarity=None,*,mapping=None):
    text=text_for(track)
    tags=data['tags']
    compared={k:m.compare_tag(k,tags[k][0],v) if len(set(tags[k]))==1 else None
              for k,v in text.items() if tags.get(k)}
    conflicts=[k for k,result in compared.items() if result is not True]
    keys=[('musicbrainz_albumid','edition',track.edition_id),('musicbrainz_recordingid','recording',track.recording_id),
          ('musicbrainz_releasetrackid','track',track.pk),('musicbrainz_trackid','recording',track.recording_id),
          ('musicbrainz_trackid','track',track.pk)]
    if mapping is None:
        mapping=mappings([track])
    releases=sorted(mapping.get(('edition',track.edition_id),set()))
    link = track.recording.provenance.get("local_link")
    recordings=set(mapping.get(('recording',track.recording_id),()))
    if track.edition.local_state and link:
        recordings.add(link["recording"])
    expected={}
    for field,kind,pk in keys:
        expected.setdefault(field,set()).update(recordings if kind=='recording' else mapping.get((kind,pk),()))
    for field,values in expected.items():
        if tags.get(field) and not {str(v).casefold() for v in tags[field]}<=values:
            conflicts.append(field)
    duration=data['technical'].get('duration_ms') or 0
    known=recording_duration(track.recording)
    recording_title = track.recording.title
    version_conflict = (m.version_conflict(tags, text['title'], recording_title)
                        or m.title_relation(text['title'], recording_title)=='version difference'
                        or any(m.title_relation(title, recording_title)=='version difference'
                               for title in tags.get('title', [])))
    # Include facts that can change without changing the displayed track text
    # or the absolute duration delta. Do not retain unrelated catalog metadata.
    basis=[str(track.edition.album_id), str(track.edition.album_artist_id),
           str(track.recording.artist_id), known, track.manual_fields,
           track.recording.manual_fields, track.edition.manual_fields,
           sorted(recordings), link]
    # Older approvals did not bind member evidence. Reopen only the roles
    # for which the source actually supplies individual identifiers.
    def artist_evidence(artist):
        return ([artist.name,artist.manual_fields,str(artist.merged_into_id),
                 artist.provenance.get('credit')] if artist else None)
    if tags.get('musicbrainz_artistid'):
        basis.append(dict(track=track.provenance.get('track_credit_members'),
                          performer=artist_evidence(track.recording.artist),
                          recording=track.recording.provenance.get('recording_credit_members')))
    if tags.get('musicbrainz_albumartistid'):
        basis.append(dict(album=track.edition.provenance.get('album_credit_members'),
                          performer=artist_evidence(track.edition.album_artist)))
    revision=digest(basis)
    option={'local_track_id':str(track.pk),'method':method,
            'catalog_recordings':sorted(recordings),
            'catalog_tracks':sorted(mapping.get(('track',track.pk),set())),
            'catalog_releases':releases,'edition_uuid':str(track.edition_id), 'local_state':track.edition.local_state,
            'recording_uuid':str(track.recording_id),
            'evidence_recording_id':next(iter(recordings)) if len(recordings)==1 else None,'text':text,'disc':track.disc,'position':track.position,
            'version_conflict':version_conflict,'version_recording_title':recording_title,
            'catalog_revision':revision,
            'exact_bytes':method=='exact_bytes','conflicts':conflicts,'mismatches':conflicts,
            'id_conflict':any(k.startswith('musicbrainz_') for k in conflicts),
            'duration_delta_ms':abs(duration-known) if duration and known else None,
            'similarity':similarity,'score':(100 if method=='exact_bytes' else 90 if method=='exact_pcm' else 60)-10*len(conflicts)}
    option['local_comparison']=comparison_states(option,tags,compared=compared)
    return option

def current_approval(choice, fresh, data):
    """Use identical placement and fact evidence at approval and consumption."""
    from .identification_policy import facts_current
    fields=('local_track_id','edition_uuid','recording_uuid','disc','position','local_state',
            'catalog_revision','catalog_tracks','catalog_releases','catalog_recordings',
            'text','version_recording_title','evidence_recording_id','conflicts')
    return (all(key in choice and choice[key]==fresh.get(key) for key in fields)
            and facts_current(choice,fresh,data))


def matches(asset,data,location_id,acoustic_matches=(),*,expected=None):
    """Deduplicate in SQL before enriching. Under lock stop at the first extra placement."""
    rows=Location.objects.filter(role__in=['pre-share','jellyfin','share'],
        present=True,track__isnull=False).exclude(pk=location_id)
    from .placement_proof import independent_locations
    rows=independent_locations(rows)
    limit=EXACT_WINDOW if expected is None else len(expected)
    if limit>EXACT_WINDOW:
        return None
    methods={}
    exact_assets=AudioAsset.objects.filter(pcm_sha256=asset.pcm_sha256) if asset.pcm_sha256 else None
    def include(query,method):
        remaining=limit+1-len(methods)
        placements=query.order_by('track_id').values_list('track_id',flat=True).distinct()[:remaining]
        methods.update((pk,method) for pk in placements)
    include(rows.filter(asset_id=asset.pk),'exact_bytes')
    if len(methods)<=limit and exact_assets is not None:
        include(rows.filter(asset_id__in=exact_assets.values('pk')).exclude(track_id__in=list(methods)),
                'exact_pcm')
    if expected is not None and {str(pk) for pk in methods}!=set(expected):
        return None
    exact_overflow=len(methods)>limit
    if exact_overflow:
        methods.popitem()
        # Preserve the explicitly named slot for review even if many earlier
        # placements share these samples. A byte hit still outranks PCM on it.
        from .album_context import mbid
        claimed=data['tags'].get('musicbrainz_releasetrackid') or []
        tid=mbid(claimed[0]) if len(claimed)==1 else ''
        if tid:
            links=ExternalIdentity.objects.filter(provider='musicbrainz',kind='track',
                external_id=tid,entity_id__isnull=False).values('entity_id')
            named=rows.filter(track_id__in=links).order_by('track_id').values_list('track_id',flat=True)
            preferred=named.filter(asset_id=asset.pk).first()
            method='exact_bytes'
            if preferred is None and exact_assets is not None:
                preferred=named.filter(asset_id__in=exact_assets.values('pk')).first()
                method='exact_pcm'
            if preferred and preferred not in methods:
                methods.popitem()
                methods[preferred]=method
    exact_ids=set(methods)
    similarities={}
    acoustic_overflow=False
    scores={}
    for hit in acoustic_matches:
        key=hit['asset_id']
        scores[key]=max(scores.get(key,0),hit['similarity'])
    if scores:
        # Omitted exact rows may never re-enter the shortlist at lower strength.
        other=rows.filter(asset_id__in=scores).exclude(asset_id=asset.pk)
        if exact_assets is not None:
            other=other.exclude(asset_id__in=exact_assets.values('pk'))
        if exact_overflow:
            exact_rows=rows.filter(asset_id=asset.pk)
            if exact_assets is not None:
                exact_rows=exact_rows | rows.filter(asset_id__in=exact_assets.values('pk'))
            other=other.exclude(track_id__in=exact_rows.values('track_id'))
        else:
            other=other.exclude(track_id__in=exact_ids)
        similarity=Case(*(When(asset_id=key,then=Value(value)) for key,value in scores.items()),
                        output_field=FloatField())
        ranked=list(other.values('track_id').annotate(best=Max(similarity))
                    .order_by('-best','track_id')[:ACOUSTIC_WINDOW+1])
        acoustic_overflow=len(ranked)>ACOUSTIC_WINDOW
        similarities={row['track_id']:row['best'] for row in ranked[:ACOUSTIC_WINDOW]}
        methods.update((pk,'acoustic') for pk in similarities)
    tracks=list(Track.objects.filter(pk__in=methods).select_related('edition__album_artist','recording__artist'))
    if exact_ids-{t.pk for t in tracks}:
        # A disappeared placement is not evidence that the others are unique.
        if expected is not None:
            return None
        raise ValueError('Catalog placements changed during local lookup.')
    mapping=mappings(tracks)
    families={}
    if similarities:
        # Count all independent source families of the displayed recordings,
        # including evidence attached to another placement of the same recording.
        outputs=MetadataCopy.objects.filter(output_id__in=scores).values('output_id')
        candidates=AudioAsset.objects.filter(pk__in=scores).exclude(pk__in=outputs).exclude(pcm_sha256='')
        independent=[pk for pk,quality in candidates.values_list('pk','quality')
                     if pk!=asset.pk and not quality.get('publication_derivative')]
        recordings={t.recording_id for t in tracks if t.pk in similarities}
        support=rows.filter(managed=False,asset_id__in=independent,track__recording_id__in=recordings)
        if exact_assets is not None:
            support=support.exclude(asset_id__in=exact_assets.values('pk'))
        families=dict(support.values('track__recording_id').annotate(n=Count('asset__pcm_sha256',distinct=True))
                      .values_list('track__recording_id','n'))
    options=[]
    for track in tracks:
        item=candidate(track,data,methods[track.pk],similarities.get(track.pk),mapping=mapping)
        if item['method']=='acoustic':
            item['distinct_audio']=families.get(track.recording_id,0)
            if acoustic_overflow:
                item['acoustic_overflow']=True
        elif exact_overflow:
            item['exact_overflow']=True
        options.append(item)
    return sorted(options,key=lambda v:(-v['score'],v['local_track_id']))

def choose(options,data):
    exact=[v for v in options if v['method'] in ('exact_bytes','exact_pcm')]
    if len(exact)!=1 or exact[0].get('exact_overflow') or exact[0]['conflicts'] or exact[0].get('version_conflict'):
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


def exact_enabled(choice, policy):
    """Apply the same method switch and timing ceiling at ranking and commit."""
    if choice['method']=='exact_bytes':
        return choice['exact_bytes'] and policy['IDENTIFY_EXACT_BYTES']
    return (choice['method']=='exact_pcm' and not choice['exact_bytes']
            and policy['IDENTIFY_EXACT_PCM'] and choice['duration_delta_ms'] is not None
            and choice['duration_delta_ms'] <= min(2000, policy['IDENTIFY_DURATION_MS']))
