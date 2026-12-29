"""Bounded cross-recording release discovery and independent placement support."""
from . import providers, release_pages, matching, identification_routes
from .models import AlbumObservation


def remember(row,choice):
    # Called under the identity commit lock. Never turn an inference from this
    # group, a manual approval or a suggestion into a vote for the next file.
    if (choice.get('shared_resolution') or choice.get('album_supported')
            or choice.get('consensus_jobs') or choice.get('provisional_assignment')):
        return
    if choice.get('route') not in ('Embedded IDs','Complete metadata','Release ID and position',
                                   'Disc and position','Recording and edition','Recording and metadata'):
        return
    from .identification_evidence import independent_history
    if not independent_history(choice):
        return
    observation=AlbumObservation.objects.select_for_update().filter(job=row).first()
    if not observation:
        return
    observation.evidence['confirmed']=[choice['release_id'],choice['recording_id'],choice['track_id']]
    observation.save(update_fields=['evidence'])


def witnesses(rows):
    focus=rows[0]
    if not focus.get('tag_album'):
        return []
    result=[]
    seen=set(focus['recordings'])
    for peer in rows[1:]:
        if (peer['ambiguous'] or peer.get('tag_album')!=focus['tag_album']
                or not peer.get('tag_position') or not peer.get('duration')
                or peer.get('tag_conflict') or peer['codes']['invalid'] or peer['codes']['multiple']
                or (focus['artist'] and peer['artist'] and focus['artist']!=peer['artist'])):
            continue
        recording=peer.get('seed')
        if peer.get('confirmed'):
            recording=peer['confirmed'][1]
        if not recording or recording in seen:
            continue
        seen.add(recording)
        result.append((recording,peer))
    return result


def discover(config,rows,summary,budget):
    peers=witnesses(rows)
    if len(peers)<2:
        return set()
    # Deterministic sample for discovery. Every recorded witness is checked
    # against the validated tracklist before any consensus can be used.
    memberships=[]
    for recording,peer in sorted(peers,key=lambda p:p[0])[:4]:
        if peer.get('confirmed'):
            memberships.append({peer['confirmed'][0]})
            continue
        from .album_memberships import complete
        releases=complete(config,recording,summary,budget)
        memberships.append({r['id'] for r in releases
                            if matching.discovery_text(r.get('title'))==rows[0]['tag_album']})
    common=set.intersection(*memberships)
    summary.update(browsed_peers=len(memberships),common_count=len(common))
    return common


def support(rows,release,report,config):
    if report.get('incomplete') or report.get('unmatched') or report.get('collisions') or (
            report.get('tied') or report.get('order_breaks') or not report.get('focus')):
        return []
    slots={(m['position'],t['position']):t for m in release['media'] for t in m['tracks']}
    positions={p['job']:(p['disc'],p['track']) for p in report['positions']}
    focus=slots[positions[rows[0]['job']]]['recording']['id']
    proof=[]
    for recording,peer in witnesses(rows):
        position=positions.get(peer['job'])
        if not position or recording==focus:
            return []
        disc,number=position
        track=slots[position]
        known=track.get('length') or track['recording'].get('length')
        if (peer.get('tag_total') and peer['tag_total']!=str(sum(d==disc for d,p in slots))
                or peer.get('disc_total') and peer['disc_total']!=str(len(release['media']))
                or track['recording']['id']!=recording or str(number)!=peer['tag_position']
                or (peer['tag_disc'] or ('1' if len(release['media'])==1 else ''))!=str(disc)
                or not known or abs(known-peer['duration'])>min(2000,config.get('IDENTIFY_DURATION_MS',2000))
                or peer.get('confirmed') and peer['confirmed']!=[release['id'],recording,track['id']]
                or peer.get('tag_title') and matching.title_relation(
                    peer['tag_title'],track.get('title') or track['recording']['title'])!='same'):
            return []
        proof.append(peer['job'])
    return proof


def select(options,summary,common,rows):
    if (summary.get('context_limited') or len(common)!=1 or summary['incomplete'] or summary['conflicts'] or
            rows[0].get('tag_conflict') or rows[0]['codes']['invalid']):
        return None
    top=summary['editions'][0] if summary.get('editions') else {}
    if (top.get('release') not in common or top.get('competing') or not top.get('margin')
            or len(top.get('witnesses',[]))<2):
        return None
    matches=[]
    for option in options:
        if option['release_id']!=top['release'] or not identification_routes.compatible(option):
            continue
        fields=set(option['matched_fields'])
        audio,_,_=identification_routes.corroboration(option)
        neighbors={p['track'] for p in top['positions'] if p['job'] in top['witnesses']
                   and p['disc']==option['disc']}
        bracketed=({option['position']-1,option['position']+1}<=neighbors)
        if ('tracknumber' not in fields and bracketed and audio and
                {'album','title','artist'}<=fields and not option.get('filename_conflicts')
                and sum(o['recording_id']==option['recording_id'] and o['release_id']==top['release']
                        for o in options)==1):
            matches.append(option)
        elif ('album' in fields and 'tracknumber' in fields and ('discnumber' in fields or option['single_medium'])
                and (audio or {'artist','title'}<=fields) and not option.get('filename_conflicts')):
            matches.append(option)
    if len(matches)!=1 or matches[0]['track_id']!=top['focus']:
        return None
    winner=matches[0]
    winner.update(route='Album consensus',eligible=True,consensus_jobs=top['witnesses'])
    return winner


def fence(choice,rows,location_id):
    """Recheck the source generations and exact witness snapshots at commit."""
    from django.db.models import F
    from .models import Location
    witnesses = set(choice.get('consensus_jobs', []))
    required = witnesses | set(choice.get('collision_peers', []))
    expected={r['job']:r for r in rows if r['job'] in required}
    observed=AlbumObservation.objects.filter(job_id__in=expected,job__location__present=True,
        job__generation=F('job__location__generation'),job__signature=F('job__location__signature')
    ).exclude(job__state__in=('failed','cancelled','superseded'))
    locations=list(observed.values_list('job__location_id',flat=True))
    list(Location.objects.filter(pk__in=locations+[location_id])
         .order_by('pk').select_for_update().values_list('pk',flat=True))
    locked=observed.order_by('job_id').select_for_update(of=('self',)).values_list(
        'job_id','evidence','job__location__asset__sha256')
    current={str(pk):e for pk,e,sha in locked if e['file']==sha}
    if (rows[0]['job'] in required or len(witnesses)!=len(choice.get('consensus_jobs',[]))
            or current != expected or set(expected) != required or
            (choice.get('consensus_jobs') and len(witnesses) < 2) or not required):
        raise ValueError('Album evidence changed before placement. Retry identification.')


NEIGHBOR_REASONS = (
    'legacy_credit_unavailable', 'album_artist_missing', 'album_artist_conflict', 'incomplete_lookup', 'acoustic_conflict', 'other_release', 'other_disc', 'unknown_position', 'duplicate_position',
    'ambiguous_tags', 'track_id', 'totals', 'release_title', 'barcode',
    'recording_id', 'recording_repeated', 'duration', 'version', 'title',
    'artist', 'identifiers', 'competing_recording', 'shared_acoustic',
    'missing_acoustic', 'confirmed_conflict', 'independent_recording',
)


def pinned_neighbors(rows, release, target, tolerance, *, details=None, anchors=None):
    """An album claim is not a recording vote. Only independently proven peers vote."""
    from collections import Counter
    from . import identifiers
    if not rows:
        return []
    focus = rows[0]
    slots = {(str(d['position']), str(t['position'])):(d,t)
             for d in release['media'] for t in d['tracks']}
    if (focus.get('tag_release') != release['id'] or not focus.get('tag_disc')
            or focus.get('tag_conflict') or focus.get('conflicting_totals')):
        return []
    focus_key = (focus['tag_disc'], focus.get('tag_position'))
    if (focus_key not in slots or slots[focus_key][1]['recording']['id'] != target
            or focus.get('track') != slots[focus_key][1]['id']):
        return []
    claimed = Counter((p.get('tag_disc'),p.get('tag_position')) for p in rows
                      if p.get('tag_release') == release['id'])
    if claimed[focus_key] != 1:
        return []
    seen = {target}
    result = []
    for peer in rows[1:]:
        anchor = (anchors or {}).get(peer['job'],{})
        key = (peer.get('tag_disc'),peer.get('tag_position'))
        reasons = []
        album = recording = False
        rid = track_id = None
        if peer.get('tag_release') != release['id']:
            reasons.append('other_release')
        elif key[0] != focus_key[0]:
            reasons.append('other_disc')
        elif key not in slots:
            reasons.append('unknown_position')
        else:
            medium, track = slots[key]
            rec = track['recording']
            rid = rec['id']
            track_id = track['id']
            codes = peer['codes']
            evidence = identifiers.compare(codes, release, rec)
            if claimed[key] != 1: reasons.append('duplicate_position')
            if peer.get('ambiguous') or peer.get('tag_conflict') or peer.get('conflicting_totals'):
                reasons.append('ambiguous_tags')
            if peer.get('track') != track['id']: reasons.append('track_id')
            if (peer.get('tag_total') and peer['tag_total'] != str(len(medium['tracks']))
                    or peer.get('disc_total') and peer['disc_total'] != str(len(release['media']))):
                reasons.append('totals')
            if peer.get('tag_album',anchor.get('album')) != matching.discovery_text(release['title']):
                reasons.append('release_title')
            artist = peer.get('tag_albumartist',anchor.get('artist'))
            if 'tag_albumartist' not in peer and not anchor:
                reasons.append('legacy_credit_unavailable')
            if not artist:
                reasons.append('album_artist_missing')
            elif not matching.credit_matches(release.get('artist-credit'),artist):
                reasons.append('album_artist_conflict')
            if evidence.get('barcode') != 'match': reasons.append('barcode')
            if peer.get('confirmed') and peer['confirmed'] != [release['id'],rid,track['id']]:
                reasons.append('confirmed_conflict')
            if codes['invalid'] or set(codes['multiple']) - {'isrc'}:
                reasons.append('identifiers')
            album = not reasons
            # No inferred slot, partial acoustic lookup, or release-only evidence
            # can become an independent recording witness.
            if rid in seen: reasons.append('recording_repeated')
            if not peer.get('duration') or not track.get('length') or abs(peer['duration']-track['length']) > min(tolerance,1000):
                reasons.append('duration')
            if peer.get('version_tags'): reasons.append('version')
            if (matching.title_relation(peer.get('tag_title'),track.get('title')) != 'same'
                    or matching.title_relation(track.get('title'),rec['title']) != 'same'):
                reasons.append('title')
            if not matching.credit_matches(track.get('artist-credit'),peer.get('tag_artist')):
                reasons.append('artist')
            if (peer.get('tag_recording') and peer['tag_recording'].lower() != rid
                    or set(peer.get('legacy_ids',[])) - {rid,track['id']}):
                reasons.append('recording_id')
            if any(mid != rid and strength>=3 for mid,strength in peer['recordings'].items()):
                reasons.append('competing_recording')
            if evidence.get('isrc') != 'match' or any(v != 'match' for v in evidence.values()):
                if 'identifiers' not in reasons: reasons.append('identifiers')
            hits = peer.get('acoustic_ids') or []
            if hits and rid not in hits:
                reasons.append('acoustic_conflict')
            elif not anchor:
                if len(hits)>1:
                    reasons.append('shared_acoustic')
                elif hits and peer.get('acoustic_complete') is not True:
                    reasons.append('incomplete_lookup')
                elif not hits:
                    # A legacy confirmed placement with no replayed acoustic
                    # evidence is not a recording witness for a different file.
                    reasons.append('missing_acoustic')
            recording = not reasons
            if recording:
                seen.add(rid)
                result.append(peer['job'])
        if details is not None:
            details.append(dict(job=peer['job'], origin=anchor.get('origin'), disc=key[0], position=key[1],
                                basis=anchor.get('basis') or ('unique' if peer.get('acoustic_ids') else 'confirmed') if recording else 'none',
                                album=album, recording=recording, recording_id=rid, track_id=track_id,
                                reasons=reasons or ['independent_recording']))
    return result


def retained_anchors(rows, release, config, *, lock=False, audit=None, traces=None):
    """Require a direct, unrevised worker placement and matching retained PCM."""
    from .decision_checks import timing_change, measured
    from .upgrades import eligible_lossless
    from .models import Location, ExternalIdentity, MetadataFact
    from .witness_history import decisions, DIRECT_CODES
    from . import identifiers
    if not config.get('IDENTIFY_CATALOG', True) or not config.get('PRE_SHARE_DIRECTORY_PATH'):
        return {}
    peers = {p['job']:p for p in rows[1:] if p.get('tag_release') == release['id']
             and p.get('tag_disc') == rows[0].get('tag_disc') and p.get('track')
             and p.get('audio') and p['audio'] != p.get('file')}
    if not peers:
        return {}
    if audit is None:
        audit = {}
    audit.update(dict.fromkeys(peers,'no_history'))
    if traces is None:
        traces = {}
    history = decisions(peers,config,audit,lock,traces)
    if not history:
        return {}
    retained = Location.objects.filter(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],
        present=True, track_id__in=[v[0] for v in history.values()],
        asset__quality__lossless__album_eligible=True,asset__pcm_sha256__in=[p['audio'] for p in peers.values()])
    if lock:
        retained = retained.select_for_update(of=('self',),skip_locked=True)
    sources = {(loc.track_id,loc.asset.pcm_sha256):loc for loc in retained.select_related(
        'asset','track__recording','track__edition__album').order_by('pk')}
    slots = {t['id']:(d['position'],t) for d in release['media'] for t in d['tracks']}
    placements = {}
    for d in release['media']:
        for item in d['tracks']:
            placements.setdefault(item['recording']['id'],[]).append([d['position'],item['position']])
    ids = {release['id']} | {p['track'] for p in peers.values()}
    ids.update(slots[p['track']][1]['recording']['id'] for p in peers.values() if p['track'] in slots)
    mapping = {}
    for kind,external,internal in ExternalIdentity.objects.filter(provider='musicbrainz',
            external_id__in=ids).values_list('kind','external_id','entity_id'):
        mapping.setdefault((kind,external),set()).add(internal)
    reverse = {}
    entities = {v.track_id for v in sources.values()} | {v.track.recording_id for v in sources.values()} | {
        v.track.edition_id for v in sources.values()}
    for kind,internal,external in ExternalIdentity.objects.filter(provider='musicbrainz',
            entity_id__in=entities).values_list('kind','entity_id','external_id'):
        reverse.setdefault((kind,internal),set()).add(external)
    codes = {}
    for pk,values in MetadataFact.objects.filter(recording_id__in={v.track.recording_id for v in sources.values()},
            selected=True,field='isrc').values_list('recording_id','values'):
        codes.setdefault(pk,[]).append(values)
    result = {}
    for job,(tid,route,artist,proof,origin,event,album) in history.items():
        peer = peers[job]
        loc = sources.get((tid,peer['audio']))
        if not loc or peer['track'] not in slots:
            continue
        if not eligible_lossless(loc.asset):
            audit[job]='retained_quality'
            continue
        audit[job] = 'catalog_mismatch'
        disc,t = slots[peer['track']]
        rid = t['recording']['id']
        track = loc.track
        edition = track.edition
        hits = set(peer.get('acoustic_ids',[]))
        if (rid not in hits or not isinstance(artist,list) or len(artist)!=1
                or not matching.credit_matches(release.get('artist-credit'),artist[0])
                or (track.disc,track.position)!=(disc,t['position'])
                or track.manual_fields or track.recording.manual_fields or track.recording.provenance.get('local_link')
                or edition.local_state or edition.manual_fields or edition.album.manual_fields or edition.album.merged_into_id
                or track.title != t.get('title') or track.recording.title != t['recording']['title']
                or matching.discovery_text(album)!=matching.discovery_text(release.get('title'))
                or edition.title!=release.get('title') or edition.album_artist_credit!=artist[0]):
            continue
        audit[job]='catalog_mapping'
        if (mapping.get(('edition',release['id']))!={track.edition_id}
                or mapping.get(('recording',rid))!={track.recording_id}
                or mapping.get(('track',t['id']))!={tid}
                or reverse.get(('track',tid))!={t['id']}
                or reverse.get(('edition',track.edition_id))!={release['id']}
                or reverse.get(('recording',track.recording_id))!={rid}):
            continue
        if track.recording.duration_ms and (not peer.get('duration') or
                abs(track.recording.duration_ms-peer['duration'])>min(1000,config.get('IDENTIFY_DURATION_MS',2000))):
            audit[job]='duration_changed'
            continue
        if any(identifiers.recording_codes(identifiers.claimed(peer['codes'],'isrc'),v)!='Exact'
               for v in codes.get(track.recording_id,[])):
            audit[job]='catalog_codes'
            continue
        if route in DIRECT_CODES:
            if (proof.get('resolved') is not True or proof.get('issues') or proof.get('catalog_conflict')
                    or proof.get('delayed') or proof.get('target')!=rid or proof.get('release')!=release['id']
                    or proof.get('track')!=t['id'] or proof.get('over_budget') or proof.get('repeated_guest')):
                audit[job]='incomplete_proof'
                continue
            current = {mid:placements[mid] for mid in hits if mid in placements}
            if current!={rid:[[disc,t['position']]]} or proof.get('slots')!=current:
                audit[job]='changed_slots'
                continue
            rows_by_id = proof.get('rows')
            if (not 2<=len(hits)<=5 or not isinstance(rows_by_id,dict) or set(rows_by_id)!=hits
                    or any(not isinstance(v,dict) or not measured(v.get('delta')) for v in rows_by_id.values())):
                audit[job]='missing_rows'
                continue
            chosen = rows_by_id[rid]
            if chosen.get('isrc')!='Exact' or chosen.get('title_match')!='same' or chosen.get('artist_match') is not True:
                audit[job]='target_conflict'
                continue
            length = t['recording'].get('length')
            if (chosen['delta']>min(1000,config.get('IDENTIFY_DURATION_MS',2000))
                    or length and (not peer.get('duration') or abs(peer['duration']-length)!=chosen['delta'])):
                audit[job]='duration_changed'
                continue
            if route=='direct_timing' and timing_change(proof,hits,250,1000)!='Still passes timing':
                audit[job]='timing_failed'
                continue
            if route=='direct_disjoint' and any(rows_by_id[m].get('isrc')!='Disjoint' for m in hits-{rid}):
                audit[job]='codes_overlap'
                continue
        elif hits != {rid} or proof and not isinstance(proof,dict):
            audit[job]='different_basis'
            continue
        audit[job] = 'accepted'
        result[job] = dict(origin=origin, event=str(event), album=matching.discovery_text(album),
                           track=t['id'], source=str(loc.pk), generation=loc.generation, asset=str(loc.asset_id),
                           artist=artist[0], route_code=route, basis='prior_direct' if route in DIRECT_CODES else 'prior_unique')
    return result

