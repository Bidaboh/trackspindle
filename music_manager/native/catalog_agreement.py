"""Separate an exact recording match from its possibly many release placements."""
from . import credit_comparison, local_identity, matching, identification_routes, identifiers
from .catalog_manifest import recording_duration
from .identification_evidence import digest
from .models import Artist, ExternalIdentity, Track


TRACK_ISRC_CONFLICT = 'The selected track ISRC differs from the file. Compare the track and recording values.'


def exact_rows(options):
    return [o for o in options if o['method'] in ('exact_bytes','exact_pcm')]


def recording(options):
    rows=exact_rows(options)
    if not rows or any(o['local_state'] or o.get('exact_overflow') for o in rows):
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


def authorized(rows,data,policy,recording_id, *, resolved=False):
    if any(o.get('exact_overflow') for o in rows):
        return False
    hits=identification_routes.recording_hits(policy,data)
    if hits and hits!={recording_id} and not (resolved and recording_id in hits):
        return False
    if any(v.casefold()!=recording_id for v in data['tags'].get('musicbrainz_recordingid',[])):
        return False
    return any(local_identity.exact_enabled(o,policy) for o in rows)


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
    from .catalog_search import provider_block
    rows=exact_rows(options)
    # Absence is part of the decision too. A later exact conflict must not
    # escape the locked check simply because the original set was empty.
    choice['catalog_basis']=sorted(o['local_track_id'] for o in rows)
    conflict=provider_block(choice,data,policy)
    if conflict:
        choice['catalog_block']=conflict
        return False
    if not rows:
        return True
    rid=recording(rows)
    if (not rid or rid!=choice['recording_id'] or not authorized(rows,data,policy,rid, resolved=bool(choice.get('shared_resolution') or choice.get('best_match')))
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
    choice['catalog_agreement']='Same placement' if same else 'Same recording, independently identified edition'
    return True


def catalog_proof(options, choice):
    """Bind exact placements and the selected local proof, excluding UI ranking."""
    fields = ('local_track_id','recording_uuid','edition_uuid','method','exact_bytes',
              'catalog_tracks','catalog_releases','evidence_recording_id','local_state',
              'text','version_recording_title','version_conflict','duration_delta_ms',
              'conflicts','catalog_revision')
    rows = {o['local_track_id']:[o[k] for k in fields] for o in exact_rows(options)}
    selected = None
    if choice.get('local_track_id'):
        selected = {k:choice.get(k) for k in fields + (
            'assessment','title_relation','filename_conflicts','folder_year_match',
            'identifiers','identifier_values','provider_link','compared_facts')}
        if choice.get('copy_proof'):
            selected['copy_proof']=choice['copy_proof']
    return digest([rows,any(o.get('exact_overflow') for o in options),selected])


def recheck(choice,asset,location_id,data,policy,*,config=None):
    """Recreate the proposal under the catalog lock without altering saved proof."""
    from . import catalog_search, identification_policy
    expected=choice.get('catalog_basis') or []
    if not choice.get('copy_proof') and choice.get('method') in ('exact_bytes','exact_pcm'):
        expected=[choice['local_track_id']]
    fresh=local_identity.matches(asset,data,location_id,expected=expected)
    if fresh is None:
        return False
    if not choice.get('local_track_id'):
        current=dict(choice)
        return (catalog_proof(fresh,current)==choice.get('catalog_proof')
                and reconcile(fresh,current,data,policy)
                and current['catalog_basis']==choice.get('catalog_basis')
                and current.get('catalog_agreement')==choice.get('catalog_agreement'))
    if choice.get('copy_proof'):
        from . import accepted_copy
        current=config and accepted_copy.propose(asset,data,policy,config,fresh,{},lock=True)
        return bool(current and current['copy_proof']==choice['copy_proof']
                    and catalog_proof(fresh,current)==choice['catalog_proof'])
    if choice['method']=='catalog_lookup':
        _,current=catalog_search.find(data,policy,fresh)
    elif choice['method']=='catalog_consensus':
        current=local(fresh,data,policy)
    elif choice['method'] in ('exact_bytes','exact_pcm'):
        current=local_identity.choose(fresh,data)
        if current and not local_identity.exact_enabled(current,policy):
            return False
    else:
        return False
    if not current or current.get('catalog_basis')!=choice.get('catalog_basis'):
        return False
    identification_policy.assess_local([current],data,policy)
    return catalog_proof(fresh,current)==choice.get('catalog_proof') and not local_block(current,data,policy)


def credit_agrees(track,tags,role):
    """Check the ordered identities of the displayed role, never a split name."""
    supplied=tags.get('musicbrainz_'+role+'id') or []
    if not supplied:
        return True
    ids=[credit_comparison.artist_id(v) for v in supplied]
    if '' in ids or len(set(ids))!=len(ids):
        return False
    if role=='albumartist':
        owner=track.edition
        if 'album_artist' in owner.manual_fields:
            return False
        text=owner.album_artist_credit
        artist=owner.album_artist
        members=owner.provenance.get('album_credit_members')
    else:
        if 'artist' in track.manual_fields or 'artist' in track.recording.manual_fields:
            return False
        text=local_identity.track_artist(track)
        artist=track.recording.artist
        if artist and (artist.manual_fields or artist.merged_into_id):
            return False
        owner=track.recording
        members=owner.provenance.get('recording_credit_members')
        if track.provenance.get('track_artist_credit'):
            track_members=track.provenance.get('track_credit_members')
            if track_members is not None:
                # The track credit can intentionally differ from the performer
                # on the recording. There is no track-level artist FK.
                if track_members!=members or not artist or artist.name!=text:
                    artist=None
                owner=track
                members=track_members
            elif len(ids)>1 or not artist or text!=artist.name:
                return False
    if artist and (artist.manual_fields or artist.merged_into_id):
        return False
    if not artist and owner is not track:
        return False
    if artist and artist.provenance.get('credit') is not None:
        credit=artist.provenance['credit']
        if (artist.name!=text or not isinstance(credit,list)
                or any(not isinstance(v,dict) or not isinstance(v.get('artist'),dict)
                       or not isinstance(v.get('name') or v['artist'].get('name'),str)
                       or not isinstance(v.get('joinphrase',''),str) for v in credit)):
            return False
        preserved=credit_comparison.members(credit)
        if members is None:
            members=preserved
        elif preserved!=members:
            return False
    if members is None:
        # A legacy solo artist can still be checked by its unambiguous
        # catalog mapping. Never infer a collaboration from that mapping.
        return bool(artist and len(ids)==1 and mapped('artist',ids[0])==str(artist.pk))
    if (owner.provenance.get('provider')!='musicbrainz' or not isinstance(members,list)
            or len(members)!=len(ids) or any(not isinstance(v,dict)
                or not isinstance(v.get('name'),str) or not isinstance(v.get('join'),str)
                or not credit_comparison.key(v['name']) for v in members)
            or [v.get('id') for v in members]!=ids
            or len({credit_comparison.key(v['name']) for v in members})!=len(ids)
            or members[-1]['join'].strip() or any(not v['join'].strip() for v in members[:-1])
            or ''.join(v['name']+v['join'] for v in members).strip()!=text):
        return False
    names=tags.get(role) or []
    if len(ids)>1 and names and (len(names)!=1 or
            credit_comparison.key(names[0])!=credit_comparison.key(text)):
        return False
    if artist:
        if len(ids)==1:
            return mapped('artist',ids[0])==str(artist.pk)
        if not artist.provenance.get('credit'):
            return False
    # A validated collaboration need not have individual local artist rows.
    # If such links exist, reject ambiguous, merged or protected members.
    pairs=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind='artist',
        external_id__in=ids,entity_id__isnull=False).values_list('external_id','entity_id')
        .distinct()[:len(ids)+1])
    entities={pk for _,pk in pairs}
    if (len({mid for mid,_ in pairs})!=len(pairs) or len(entities)!=len(pairs)
            or artist and artist.pk in entities):
        return False
    return Artist.objects.filter(pk__in=entities,merged_into__isnull=True,
                                 manual_fields=[]).count()==len(entities)


def local_block(choice,data,policy):
    if choice.get('track_isrc_conflict'):
        return TRACK_ISRC_CONFLICT
    if choice.get('version_conflict') or choice.get('title_relation')=='version difference':
        return 'Source, track and recording versions require comparison'
    if choice.get('conflicts') or choice.get('local_state')=='draft':
        return 'Unconfirmed edition or conflicting catalog evidence'
    track=Track.objects.select_related('edition__album_artist','recording__artist').get(pk=choice['local_track_id'])
    group=data['tags'].get('musicbrainz_releasegroupid',[])
    if group and (len(group)!=1 or mapped('album',group[0].lower())!=str(track.edition.album_id)):
        return 'Release group requires comparison'
    for role in ('artist','albumartist'):
        if not credit_agrees(track,data['tags'],role):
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
    if len(hits)>1 and not local_identity.exact_enabled(choice,policy):
        return 'Multiple acoustic recordings qualify. Compare the unresolved alternatives.'
    # Only selected catalog facts for this exact recording and edition
    # can stand in for a new comparison. Require paired release evidence
    # from the provider when both a label and a catalog number are supplied.
    disc=data['disc_evidence']
    codes=data['identifiers']
    if (disc['ids'] or any('offsets' in c and c.get('crc')!='differ' for c in disc['claims'])
            or codes['invalid'] and not (policy.get('IDENTIFY_PROFILE')=='best_match'
                and (choice.get('copy_proof') or {}).get('malformed') and codes['invalid']==['catalognumber'])
            or codes['multiple'] or codes.get('label') and codes.get('catalognumber')):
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


def annotate_placements(options, data, policy):
    """Batch local review projections. Keep local and provider decision IDs separate."""
    from .models import MetadataFact
    from . import edition_evidence
    from collections import defaultdict
    linked = [o for o in options if not o.get('local_state') and o.get('evidence_recording_id')
              and len(o.get('catalog_tracks', [])) == len(o.get('catalog_releases', [])) == 1]
    if not linked:
        return
    expected = [('edition','catalog_releases','edition_uuid'), ('track','catalog_tracks','local_track_id'),
                ('recording','evidence_recording_id','recording_uuid')]
    mappings = defaultdict(set)
    for kind, field, key in expected:
        ids = list({o[field] if kind == 'recording' else o[field][0] for o in linked})
        for start in range(0, len(ids), 500):
            pairs = ExternalIdentity.objects.filter(provider='musicbrainz', kind=kind,
                external_id__in=ids[start:start+500], entity_id__isnull=False).values_list('external_id','entity_id')
            for public, internal in pairs:
                mappings[kind, public].add(str(internal))
    verified = []
    for o in linked:
        rid, tid, mid = o['catalog_releases'][0], o['catalog_tracks'][0], o['evidence_recording_id']
        if any(mappings[kind, public] != {o[key]} for (kind, field, key), public in zip(expected, (rid,tid,mid))):
            continue
        o['provider_link'] = dict(release_id=rid, track_id=tid, recording_id=mid)
        verified.append(o)
    hints = data.get('filename') or {}
    if not policy.get('IDENTIFY_FILENAME_HINTS', True) or not hints.get('year_hint'):
        return
    facts = defaultdict(list)
    ids = list({o['edition_uuid'] for o in verified})
    for start in range(0, len(ids), 500):
        rows = MetadataFact.objects.filter(album__edition__pk__in=ids[start:start+500],
            field='originaldate', selected=True, source='musicbrainz', manual=False
            ).values_list('album__edition__pk','source_entity','values')
        for eid, group, values in rows:
            if len(values) == 1 and group:
                facts[str(eid)].append((group, values[0]))
    for o in verified:
        values = facts[o['edition_uuid']]
        if len(values) != 1:
            continue
        group, original = values[0]
        if [v.lower() for v in data['tags'].get('musicbrainz_releasegroupid', [])] != [group]:
            continue
        release = {'date':o['text']['date'], 'release-group':{'first-release-date':original}}
        kind = edition_evidence.folder_year(hints, data['tags'], release)
        if kind:
            o.update(folder_year_match=kind, folder_year=hints['year_hint'])
            o['filename_conflicts'] = [k for k in o.get('filename_conflicts', []) if k != 'date']


def shared_catalog_safe(choice, data, policy, summary):
    """Recheck the proposal before and under the catalog lock. Never merge mappings."""
    from .models import Edition, Recording, MetadataFact
    if not identification_routes.shared_placement(choice, summary, data['tags'], policy):
        return False
    proof = summary['acoustic_comparison']
    hits = identification_routes.recording_hits(policy, data)
    if set(proof['rows']) != hits or len(hits) < 2:
        return False
    mappings = {}
    for kind in ('edition', 'recording', 'track'):
        key = 'release_id' if kind == 'edition' else kind + '_id'
        external = choice[key]
        ids = set(ExternalIdentity.objects.filter(provider='musicbrainz', kind=kind,
            external_id=external, entity_id__isnull=False).values_list('entity_id', flat=True).distinct()[:2])
        if len(ids) > 1:
            return False
        mappings[kind] = next(iter(ids), None)
    rid, eid, tid = (mappings[k] for k in ('recording','edition','track'))
    rivals = hits - {choice['recording_id']}
    known = {}
    for external, pk in ExternalIdentity.objects.filter(provider='musicbrainz', kind='recording',
            external_id__in=list(rivals), entity_id__isnull=False).values_list('external_id', 'entity_id'):
        if pk == rid or known.setdefault(external, pk) != pk:
            return False
    if known:
        facts = MetadataFact.objects.filter(recording_id__in=list(known.values()), selected=True,
                                             field='isrc').values_list('values', flat=True)
        wanted = identifiers.claimed(data['identifiers'], 'isrc')
        if any(identifiers.recording_codes(wanted, codes) not in ('Missing', 'Disjoint') for codes in facts):
            return False
        if eid:
            for mid,pk in known.items():
                slots = set(Track.objects.filter(edition_id=eid,recording_id=pk).values_list('disc','position'))
                if slots and (proof.get('basis') not in ('slot_disjoint','slot_mixed')
                        or not proof['rows'].get(mid,{}).get('slot_excluded')
                        or slots!={tuple(pair) for pair in proof['slots'].get(mid,[])}
                        or (choice['disc'],choice['position']) in slots):
                    return False
    if rid:
        recording = Recording.objects.select_related('artist').filter(pk=rid).first()
        known_duration = recording_duration(recording) if recording else 0
        if proof.get('repeated_guest') and not identification_routes.saved_guest(
                data['tags'],choice['text'],recording,proof.get('guest_credit')):
            return False
        if (not recording or recording.manual_fields or recording.provenance.get('local_link')
                or not recording.artist_id or matching.compare_tag(
                    'artist', recording.artist.name, choice['text']['artist']) is not True
                or (known_duration and abs(known_duration -
                    (data['technical'].get('duration_ms') or 0)) > min(1000, policy['IDENTIFY_DURATION_MS']))
                or (matching.title_relation(recording.title, choice['text']['title']) != 'same'
                    and not proof.get('repeated_guest')
                    and not (choice.get('remix_exception') and proof.get('title_equivalence')
                        and recording.title == choice.get('version_recording_title')
                        and matching.remix_relation(choice['text']['artist'],choice['text']['title'],
                            recording.title,data['tags'].get('remixer')) == proof['title_equivalence']))
                or ExternalIdentity.objects.filter(provider='musicbrainz', kind='recording',
                    entity_id=rid).exclude(external_id=choice['recording_id']).exists()):
            return False
        for values in MetadataFact.objects.filter(recording_id=rid, field='isrc',
                                                   selected=True).values_list('values', flat=True):
            if identifiers.recording_codes(identifiers.claimed(data['identifiers'], 'isrc'), values) != 'Exact':
                return False
    if eid:
        edition = Edition.objects.select_related('album').filter(pk=eid).first()
        if (not edition or edition.local_state or edition.manual_fields or edition.album.manual_fields
                or edition.album.merged_into_id or edition.date != choice['text']['date']
                or edition.album_artist_credit != choice['text']['albumartist']
                or edition.title != choice['text']['album'] or edition.country != choice['text']['releasecountry']):
            return False
        track = Track.objects.filter(edition_id=eid, disc=choice['disc'], position=choice['position']).first()
        if track:
            if (track.pk != tid or track.recording_id != rid or track.manual_fields
                    or track.provenance.get('track_artist_credit', choice['text']['artist']) != choice['text']['artist']
                    or track.title != choice['text']['title']):
                return False
            if proof.get('repeated_guest') and (not rid or not identification_routes.saved_guest(
                    data['tags'],choice['text'],recording,proof['guest_credit'],track)):
                return False
        elif tid:
            return False
    elif tid:
        return False
    return True


def prerequisite_reason(choice,data,policy,summary):
    if choice.get('local_track_id'):
        blocked=local_block(choice,data,policy)
        if blocked:
            return blocked
    elif choice.get('track_isrc_conflict'):
        return TRACK_ISRC_CONFLICT
    elif data['identifiers']['invalid']:
        return 'Invalid source identifiers in ' + ', '.join(data['identifiers']['invalid'])
    elif (not choice.get('eligible') or not identification_routes.compatible(choice)
          or identifiers.unresolved(data['identifiers'], choice.get('identifiers', {}))
          or data['identifiers']['invalid']):
        return 'Recording, edition or placement evidence needs comparison'
    elif len(identification_routes.recording_hits(policy,data))>1 and not choice.get('shared_resolution'):
        return 'Multiple acoustic recordings qualify. Compare the unresolved alternatives.'
    elif 'isrc' in data['identifiers'].get('multiple', []):
        # Check the original claims again at the registration boundary. A
        # catalog match or a saved status string cannot establish set equality.
        raw = choice.get('identifier_values', {}).get('isrc', [])
        known = {identifiers.canonical('isrc', v) for v in raw}
        if (not choice.get('isrc_set_match') or '' in known or len(known) < 2
                or known != identifiers.claimed(data['identifiers'], 'isrc')):
            return 'The complete ISRC set needs confirmation on one recording'
    if choice.get('album_member_exception') or choice.get('album_hint_colon'):
        original = dict(choice, mismatches=choice.get('original_mismatches') or [])
        hints = (data.get('filename') or {}) if policy.get('IDENTIFY_FILENAME_HINTS', True) else {}
        if ((data.get('acoustid') or {}).get('status') != 'complete'
                or identification_routes.recording_hits(policy,data) != {choice['recording_id']}):
            return 'Album comparison requires a unique current acoustic recording'
        if choice.get('album_member_exception'):
            if not identification_routes.verified_album_member(original,data['tags'],summary,policy,hints):
                return 'Album credit evidence changed'
        elif ('album' in hints.get('conflicts',[]) or not hints.get('album_hint')
              or identification_routes.descriptive_route(original,data['tags'],summary,data['identifiers'],policy) != 'album'
              or not identification_routes.description_hint('album', hints['album_hint'],original,data['tags'])):
            return 'Album description evidence changed'
    if choice.get('structured_version_exception') and not identification_routes.verified_structured_version(
            choice,data['tags'],summary,policy):
        return 'Structured version evidence is incomplete'
    if choice.get('short_track_exact'):
        if not identification_routes.short_track_placement(choice,summary):
            return 'Short-track placement proof is incomplete'
        from .models import MetadataFact
        # Existing selected catalog ISRCs must not contradict the new proof.
        ids=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind='recording',
            external_id=choice['recording_id'],entity_id__isnull=False).values_list('entity_id',flat=True).distinct()[:2])
        if len(ids)>1 or any(identifiers.recording_codes(identifiers.claimed(data['identifiers'],'isrc'),v)!='Exact'
                for v in MetadataFact.objects.filter(recording_id__in=ids,selected=True,field='isrc').values_list('values',flat=True)):
            return 'Short-track catalog recording evidence disagrees'
    if choice.get('shared_resolution') and not shared_catalog_safe(choice, data, policy, summary):
        return 'Shared acoustic evidence needs an unambiguous, unprotected catalog placement.'
    return ''


def final_reason(choice,data,policy,summary, *, observe=False):
    from .identification_policy import review_reason
    if choice.get('best_match'):
        from .best_match import block
        reason = block(choice,data,policy,summary)
        if observe:
            summary['replay_stage'] = 'prerequisite' if reason else 'passed'
            from .diagnostics import position
            summary['replay_position'] = position(choice)
        return reason
    prerequisite = prerequisite_reason(choice,data,policy,summary)
    block = prerequisite or review_reason(policy,choice,data,summary)
    if observe:
        from .diagnostics import position
        summary['replay_stage'] = 'prerequisite' if prerequisite else 'profile' if block else 'passed'
        summary['replay_position'] = position(choice)
    return block

