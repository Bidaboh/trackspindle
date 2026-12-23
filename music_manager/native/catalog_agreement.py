"""Separate an exact recording match from its possibly many release placements."""
from . import local_identity, matching, identification_routes
from .models import ExternalIdentity, Track


def exact_rows(options):
    return [o for o in options if o['method'] in ('exact_bytes','exact_pcm')]


def recording(options):
    rows=exact_rows(options)
    if not rows or any(o['local_state'] for o in rows):
        return None
    keys={(o['recording_uuid'],o['evidence_recording_id']) for o in rows}
    if len(keys)==1:
        internal,external=keys.pop()
        if external and mapped('recording',external)==internal:
            return external
    return None


def mapped(kind,value):
    ids=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,
        external_id=value,entity_id__isnull=False).values_list('entity_id',flat=True).distinct()[:2])
    return str(ids[0]) if len(ids)==1 else None


def authorized(rows,data,policy,recording_id):
    hits=identification_routes.recording_hits(policy,data)
    if hits and hits!={recording_id}:
        return False
    if any(v.casefold()!=recording_id for v in data['tags'].get('musicbrainz_recordingid',[])):
        return False
    return any((o['exact_bytes'] and policy['IDENTIFY_EXACT_BYTES']) or
               (o['method']=='exact_pcm' and policy['IDENTIFY_EXACT_PCM']
                and o['duration_delta_ms'] is not None
                and o['duration_delta_ms']<=min(policy['IDENTIFY_DURATION_MS'],2000))
               for o in rows)


def local(options,data,policy):
    """Disambiguate established catalog placements even without retained audio on the target."""
    rows=exact_rows(options)
    tags=data['tags']
    ids=tags.get('musicbrainz_albumid') or []
    if len(ids)!=1 or not rows or not all(len(tags.get(k) or [])==1 for k in
            ('artist','title','album','tracknumber','discnumber')):
        return None
    # Supplementary release claims require a provider comparison.
    if (any(data['identifiers'].values()) or data['disc_evidence']['ids']
            or any('offsets' in c for c in data['disc_evidence']['claims'])):
        return None
    rid=recording(rows)
    if not rid or not authorized(rows,data,policy,rid):
        return None
    edition=mapped('edition',ids[0].casefold())
    if not edition:
        return None
    disc,number=[matching.number_key(tags[k][0]) for k in ('discnumber','tracknumber')]
    if not all(n.isdecimal() and len(n)<=9 and int(n)>0 for n in (disc,number)):
        return None
    track=Track.objects.select_related('edition','recording__artist').filter(
        recording_id=rows[0]['recording_uuid'],edition_id=edition,disc=int(disc),position=int(number)).first()
    if not track or track.edition.local_state:
        return None
    choice=local_identity.candidate(track,data,'catalog_consensus')
    if (choice['conflicts'] or choice['evidence_recording_id']!=rid
            or choice['catalog_releases']!=[ids[0].casefold()] or len(choice['catalog_tracks'])!=1
            or mapped('track',choice['catalog_tracks'][0])!=str(track.pk)
            or choice['duration_delta_ms'] is None
            or choice['duration_delta_ms']>min(2000,policy['IDENTIFY_DURATION_MS'])
            or not totals_agree(track,tags)):
        return None
    choice.update(route='Catalog consensus', recording_match=True, edition_match=True,
                  catalog_basis=sorted(o['local_track_id'] for o in rows))
    return choice


def totals_agree(track,tags):
    if tags.get('tracktotal') or tags.get('disctotal'):
        slots=Track.objects.filter(edition_id=track.edition_id)
        for key,n in (('tracktotal',slots.filter(disc=track.disc).count()),
                      ('disctotal',slots.values('disc').distinct().count())):
            if any(matching.number_key(v)!=str(n) for v in tags.get(key,[])):
                return False
    return True


def reconcile(options,choice,data,policy):
    rows=exact_rows(options)
    if not rows:
        return True
    rid=recording(rows)
    if (not rid or rid!=choice['recording_id'] or not authorized(rows,data,policy,rid)
            or choice.get('recording_conflict') or choice.get('code_conflict')):
        return False
    same=[o for o in rows if choice['release_id'] in o['catalog_releases']]
    target=mapped('track',choice['track_id'])
    edition=mapped('edition',choice['release_id'])
    if same:
        compatible=[o for o in same if o['local_track_id']==target and o['edition_uuid']==edition
                    and o['catalog_tracks']==[choice['track_id']] and not o['conflicts']
                    and (o['disc'],o['position'])==(choice['disc'],choice['position'])]
        if len(compatible)!=1:
            return False
    elif not (choice['edition_match'] and (choice['placement_match'] or
              {'tracknumber','title','album','artist'}<=set(choice['matched_fields']))):
        return False
    if not target and ExternalIdentity.objects.filter(provider='musicbrainz',kind='track',
            external_id=choice['track_id'],entity_id__isnull=False).exists():
        return False
    if not edition and ExternalIdentity.objects.filter(provider='musicbrainz',kind='edition',
            external_id=choice['release_id'],entity_id__isnull=False).exists():
        return False
    if target:
        track=Track.objects.select_related('edition','recording__artist').filter(pk=target,
            recording_id=rows[0]['recording_uuid'],edition_id=edition,
            disc=choice['disc'],position=choice['position']).first()
        if (not track or track.edition.local_state or
                local_identity.candidate(track,data,'catalog_consensus')['conflicts']):
            return False
    choice['catalog_basis']=sorted(o['local_track_id'] for o in rows)
    choice['catalog_agreement']='Same placement' if same else 'Same recording, independently identified edition'
    return True


def recheck(choice,asset,location_id,data,policy):
    """Repeat indexed exact lookup after provider I/O, before registration."""
    fresh=local_identity.matches(asset,data,location_id)
    if sorted(o['local_track_id'] for o in fresh)!=choice['catalog_basis']:
        raise ValueError('Catalog audio placements changed during identification')
    if choice.get('local_track_id'):
        current=local(fresh,data,policy)
        if current and all(current[k]==choice[k] for k in (
                'local_track_id','text','catalog_tracks','catalog_releases','evidence_recording_id')):
            return
    elif reconcile(fresh,choice,data,policy):
        return
    raise ValueError('Catalog mapping changed during identification')


def local_block(choice,data,policy):
    if choice.get('conflicts') or choice.get('local_state')=='draft':
        return 'Unconfirmed edition or conflicting catalog evidence'
    track=Track.objects.select_related('edition','recording').get(pk=choice['local_track_id'])
    group=data['tags'].get('musicbrainz_releasegroupid',[])
    if group and (len(group)!=1 or mapped('album',group[0].lower())!=str(track.edition.album_id)):
        return 'Release group requires comparison'
    for field,artist in [('musicbrainz_artistid',track.recording.artist_id),
                         ('musicbrainz_albumartistid',track.edition.album_artist_id)]:
        if any(mapped('artist',v.lower())!=str(artist) for v in data['tags'].get(field,[])):
            return 'Artist identifiers require comparison'
    if not totals_agree(track,data['tags']):
        return 'Track or disc totals differ'
    for key,kind,pk in [('catalog_releases','edition',track.edition_id),
                        ('catalog_tracks','track',track.pk)]:
        if any(mapped(kind,value)!=str(pk) for value in choice[key]):
            return 'Competing external catalog mappings'
    rid=choice.get('evidence_recording_id')
    if rid and not track.edition.local_state and mapped('recording',rid)!=str(track.recording_id):
        return 'Competing recording mappings'
    hits=identification_routes.recording_hits(policy,data)
    if hits and (not rid or rid not in hits):
        return 'Recording evidence needs comparison'
    # Only selected catalog facts for this exact recording and edition
    # can stand in for a new comparison. Require paired release evidence
    # from the provider when both a label and a catalog number are supplied.
    disc=data['disc_evidence']
    codes=data['identifiers']
    if (disc['ids'] or any('offsets' in c and c.get('crc')!='differ' for c in disc['claims'])
            or codes['invalid'] or codes['multiple'] or codes.get('label') and codes.get('catalognumber')):
        return 'Additional disc or identifier evidence requires comparison'
    from .identifiers import canonical
    for field in ('isrc','barcode','label','catalognumber'):
        if field not in codes:
            continue
        subject=track.recording if field=='isrc' else track.edition
        values=subject.metadata_facts.filter(selected=True,field=field).values_list('values',flat=True).first()
        accepted={canonical(field,v) for v in values or []}
        if field=='barcode':
            accepted={v.zfill(13) for v in accepted if v}
        if codes[field] not in accepted:
            return 'Catalog identifier needs provider comparison'
    return ''


def final_reason(choice,data,policy,summary):
    from .identification_policy import review_reason
    if choice.get('local_track_id'):
        blocked=local_block(choice,data,policy)
        if blocked:
            return blocked
    elif (not choice.get('eligible') or not identification_routes.compatible(choice)
          or data['identifiers']['multiple'] or data['identifiers']['invalid']):
        return 'Recording, edition or placement evidence needs comparison'
    return review_reason(policy,choice,data,summary)
