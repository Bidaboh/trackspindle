"""Prospective group discovery. No peer can approve a placement."""
from hashlib import sha256
import json
import uuid

from django.db import transaction
from django.db.models import F, Q, Case, When, Value, IntegerField
from . import acoustid, identifiers, matching as m, queue
from .metadata_fields import safe_display
from .models import AlbumObservation, Job, Location, MetadataCopy
from .path_hints import album_directory

WINDOW = 160
LINEAGE_WINDOW = 32
SCOPE_KEYS = ('release', 'barcode', 'album', 'folder')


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
    if any(v.get('exact_overflow') for v in exact):
        ambiguous.append('incomplete exact placements')
        exact=[]
    anchors = {mbid(r) for v in exact for r in v['catalog_releases']} - {''}
    if len(anchors | ({tagged} if tagged else set())) > 1:
        # An independently tagged release may be another placement of the
        # same recording. The worker rechecks the complete catalog mapping.
        if not tagged or not exact or any(not v['evidence_recording_id'] or v['local_state'] for v in exact) or len({
                (v['recording_uuid'],v['evidence_recording_id']) for v in exact})!=1:
            ambiguous.append('edition')
    enabled_exact = [v for v in exact if
        (v['method']=='exact_bytes' and policy['IDENTIFY_EXACT_BYTES']) or
        (v['method']=='exact_pcm' and policy['IDENTIFY_EXACT_PCM']
         and v.get('duration_delta_ms') is not None
         and v['duration_delta_ms']<=min(2000,policy['IDENTIFY_DURATION_MS']))]
    permitted = {mbid(r) for v in enabled_exact for r in v['catalog_releases']} - {''}
    release = tagged or (next(iter(permitted)) if len(permitted)==1 else '')
    recordings = {}
    def support(value, strength):
        rid = mbid(value)
        if rid:
            recordings[rid] = max(strength, recordings.get(rid,0))
    for option in enabled_exact:
        support(option.get('evidence_recording_id'), 5)
    advisory = {mbid(v.get('evidence_recording_id')) for v in local if v['method']=='acoustic'} - {''}
    hits = acoustid.competition(data.get('acoustid'), policy)['hits']
    for recording in hits:
        support(recording, 2)
    support(field('musicbrainz_recordingid'), 3)
    loc = job.location
    scope = (loc.role, loc.root)
    folder = str(album_directory(loc.relative_path))
    barcode = data['identifiers'].get('barcode','')
    keys = dict(folder=digest(scope,folder) if hints and folder!='.' else '',
                album=digest(scope,album,artist) if album and artist else '',
                release=digest(scope,release) if release else '',
                barcode=digest(scope,barcode.zfill(13)) if barcode else '')
    lineage=list(MetadataCopy.objects.filter(output=asset).order_by('source__sha256')
                 .values_list('source__sha256',flat=True).distinct()[:LINEAGE_WINDOW+1])
    if len(lineage)>LINEAGE_WINDOW:
        ambiguous.append('incomplete audio lineage')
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
               advisory_local=sorted(advisory), peer_ids=identifiers.peer_ids(tags),
               # Old snapshots combined local suggestions with qualifying hits
               # and rounded the minimum differently. Never reuse those votes.
               acoustic_policy=[2]+[policy[k] for k in ('IDENTIFY_ACOUSTID','IDENTIFY_ACOUSTID_MIN',
                   'IDENTIFY_LOCAL_ACOUSTIC','IDENTIFY_SECTIONS','IDENTIFY_LOCAL_SIMILARITY',
                   'IDENTIFY_EXACT_BYTES','IDENTIFY_EXACT_PCM','IDENTIFY_DURATION_MS')])
    positions = {str(c['position']) for c in data['disc_evidence']['claims']
                 if c.get('structured') or (c.get('offsets') and c.get('crc')!='differ')}
    if any(c.get('image') for c in data['disc_evidence']['claims']):
        ambiguous.append('multi-track disc image')
    if row['position']:
        positions.add(row['position'])
    def numbers(field):
        return {number for v in tags.get(field,[]) if (number:=m.number_key(v)).isdecimal()
                and len(number)<10 and int(number)>0}
    row['claimed_tracks'] = sorted({mbid(v) for v in tags.get('musicbrainz_releasetrackid',[])} - {''})
    row['claimed_positions'] = sorted(numbers('tracknumber') | positions)
    row['claimed_discs'] = sorted(numbers('discnumber') | ({row['disc']} if row['disc'] else set()))
    if len(positions)==1:
        row['position']=positions.pop()
    elif positions:
        ambiguous.append('sidecar position')
    def single(key):
        values=tags.get(key) or []
        return values[0] if len(values)==1 else ''
    seeds=set(hits)
    acoustic_ids = sorted(seeds)
    seeds.update(key for key,value in recordings.items() if value>=3)
    # Preserve the distinction between embedded IDs, inferred catalog
    # anchors and independent acoustic evidence for later peer decisions.
    row.update(tag_release=tagged, acoustic_ids=acoustic_ids,tag_date=single('date'),
        strong_pair=sorted(k for k,v in hits.items() if v>=.98 and v==max(hits.values())) if len(hits)==2 else [],
        tag_albumartist=(tags.get('albumartist') or [''])[0] if len(tags.get('albumartist') or [])==1 else '',
        acoustic_complete=bool(policy['IDENTIFY_ACOUSTID'] and (data.get('acoustid') or {}).get('status') == 'complete'),
        legacy_ids=sorted({mbid(v) for v in tags.get('musicbrainz_trackid', [])}),
        conflicting_totals=any(len(tags.get(k) or []) > 1 for k in ('tracktotal','disctotal')),
        version_tags=tags.get('edition_version', []))
    if row['acoustic_complete']:
        row['acoustic_binding']=data['acoustid'].get('binding')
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


def lock_scopes(*scopes):
    """Order group locks before job, observation and catalog rows on every writer."""
    from .identity import lock_key
    for key in sorted({v for scope in scopes for v in scope.values() if v}):
        lock_key('album-observation/' + key)


def _peers(job, keys, focus):
    scope = Q(pk__in=[])
    for name, key in keys.items():
        if key:
            scope |= Q(**{name:key})
    priority=Case(*(When(**{k:v},then=Value(rank)) for rank,k in enumerate(
        SCOPE_KEYS) if (v:=keys[k])),default=Value(5),output_field=IntegerField())
    return AlbumObservation.objects.filter(
        scope, job__location__present=True, job__generation=F('job__location__generation'),
        job__signature=F('job__location__signature')).exclude(job=job).exclude(
        job__state__in=('failed','cancelled','superseded')).filter(
            evidence__path_enabled=focus['path_enabled'],evidence__sidecars=focus['sidecars'],
            evidence__acoustic_policy=focus['acoustic_policy']).order_by(priority,'job_id')[:WINDOW*3+1]


def _snapshot(peers, *, lock=False):
    from . import witness_history
    snapshot=list(peers.values(*SCOPE_KEYS, 'job_id', 'job__generation', 'job__signature',
        'job__state','job__step',
        'job__location_id','job__location__asset__sha256','job__location__relative_path','evidence'))
    witness_history.annotate(snapshot)
    # Engine 80 recorded the original year in analysis but not the peer
    # projection. Only recover it for the same live, bound source bytes.
    earlier={entry['job_id']:entry['evidence'] for entry in snapshot
             if entry['evidence'].get('remaster_bound') and 'tag_date' not in entry['evidence']}
    if earlier:
        for job,digest,dates in Job.objects.filter(pk__in=earlier).values_list(
                'pk','result__analysis__sha256','result__analysis__tags__date'):
            if (digest and digest==earlier[job]['file'] and isinstance(dates,list)
                    and len(dates)==1 and isinstance(dates[0],str)):
                earlier[job]['tag_date']=dates[0]
    # Engine 81 stored the hit set but not which recording led. Recover
    # only from a matching stamped response, then check live bindings below.
    pairs={entry['job_id']:entry['evidence'] for entry in snapshot
           if 'strong_pair' not in entry['evidence'] and len(entry['evidence'].get('acoustic_ids') or [])==2
           and 'remaster' in (entry['evidence'].get('tag_title') or '').casefold()}
    if pairs:
        for job,matches in Job.objects.filter(pk__in=pairs).values_list('pk','result__analysis__acoustid__matches'):
            peer=pairs[job]
            if isinstance(matches,list) and acoustid.digest(matches)==(peer.get('acoustic_binding') or {}).get('matches_digest'):
                scores=acoustid.evidence(dict(matches=matches))['scores']
                peer['strong_pair']=sorted(k for k in peer['acoustic_ids']
                    if scores.get(k,0)>=.98 and scores[k]==max(scores.values()))
    # Reuse older observations only when the complete tag projection can
    # be recovered from the same bytes. Missing proof still allows opposition.
    legacy = {e['job_id']:e['evidence'] for e in snapshot if 'peer_ids' not in e['evidence']}
    if legacy:
        fields = ['result__analysis__tags__'+key for key in identifiers.PEER_ROLES]
        for job,digest,*values in Job.objects.filter(pk__in=legacy,result__analysis__tags__has_key='album').values_list(
                'pk','result__analysis__sha256',*fields):
            if digest==legacy[job]['file'] and all(v is None or isinstance(v,list) for v in values):
                tags = {key:v or [] for key,v in zip(identifiers.PEER_ROLES,values)}
                legacy[job]['peer_ids'] = identifiers.peer_ids(tags)
    # Preserve the observation on disk. Recompute which peers may supply
    # live AcoustID evidence, both before ranking and at the commit boundary.
    bindings={}
    for entry in snapshot:
        peer=entry['evidence']
        binding=peer.get('acoustic_binding')
        if (peer.get('acoustic_complete') and isinstance(binding,dict)
                and binding.get('source')==peer['file']==entry['job__location__asset__sha256']
                and binding.get('duration_ms')==peer.get('duration')):
            bindings[peer['job']]=binding
    current=acoustid.current_bindings(bindings,lock=lock) if bindings else set()
    for entry in snapshot:
        peer=entry['evidence']
        if peer['job'] in current or not (peer.get('acoustic_complete') or peer.get('acoustic_ids')):
            continue
        # Strip just the expired lookup. Keep IDs, exact audio, placement
        # opposition and independent history for the ordinary conflict checks.
        strong={mid:value for mid,value in peer['recordings'].items() if value>=3}
        peer.update(acoustic_complete=False,acoustic_ids=[],recordings=strong,
                    seed=next(iter(strong)) if len(strong)==1 else '',acoustic_stale=True)
    return snapshot


def _revision(snapshot):
    # Column order and the JSONB round trip do not change the musical facts.
    return sha256(json.dumps(snapshot, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def check_inputs(job, rows, summary):
    """Called after lock_scopes. Include discarded copies and the overflow sentinel."""
    keys = summary['peer_scope']
    own = AlbumObservation.objects.filter(job=job, **keys).values_list('evidence',flat=True).first()
    if not own:
        raise queue.AlbumContention('source_changed')
    peers = _peers(job, keys, own)
    dependencies = list(peers.values_list('job_id', 'job__location_id'))
    # Never wait on another worker holding a job, location or control row.
    # Query the whole bounded window again after these locks to catch phantoms.
    job_ids = {jid for jid,_ in dependencies}
    states = dict(Job.objects.filter(pk__in=job_ids).order_by('pk')
        .select_for_update(skip_locked=True).values_list('pk','state'))
    locations = {lid for _,lid in dependencies} | {job.location_id}
    locked = set(Location.objects.filter(pk__in=locations).order_by('pk')
        .select_for_update(skip_locked=True).values_list('pk',flat=True))
    if states.keys()!=job_ids or locations!=locked:
        raise queue.AlbumContention('busy')
    current = _snapshot(peers,lock=True)
    if dependencies != [(e['job_id'], e['job__location_id']) for e in current]:
        raise queue.AlbumContention('inputs_changed')
    if _revision([own, current]) != summary.get('peer_revision'):
        raise queue.AlbumContention('evidence_changed')
    if _revision(rows) != summary.get('assignment_revision'):
        # In-memory mutation is not a peer race. Do not retry it forever.
        raise ValueError('Album comparison inputs changed in memory before registration.')
    return {str(key):value for key,value in states.items()}


def _families(inputs):
    """Union intersecting byte, decoded-audio, derivative and placement roots."""
    parent = list(range(len(inputs)))
    def find(i):
        while parent[i]!=i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    seen = {}
    for i,(row, _, _, _) in enumerate(inputs):
        for root in row['roots']:
            a, b = find(i), find(seen.setdefault(root,i))
            parent[max(a,b)] = min(a,b)
    result = {}
    for i, item in enumerate(inputs):
        result.setdefault(find(i), []).append(item)
    return result.values()


def _representative(family, summary):
    # A discarded copy can contradict an assignment, never strengthen it.
    primary = next((entry for entry in family if entry[3]), None)
    if not primary:
        return None
    row, path, bases, _ = primary
    if len(family)==1:
        return row, path, bases
    copies = [item[0] for item in family]
    summary['duplicates'] += len(copies)-1
    fields = ('claimed_tracks','claimed_discs','claimed_positions')
    merged = {name:sorted({v for item in copies for v in item[name]}) for name in fields}
    disputed = any(len(values)>1 for values in merged.values())
    merged['negative_legacy_ids'] = sorted({v for item in copies for v in item['legacy_ids'] if v})
    if all(item.get('peer_ids') for item in copies):
        merged['peer_ids'] = {key:sorted({v for item in copies for v in item['peer_ids'][key]})
                              for key in identifiers.PEER_ROLES}
    else:
        merged['peer_ids'] = None
    if 'vote_history' in row and any(item.get('vote_history')=='protected' for item in copies):
        merged['vote_history'] = 'protected'
        merged['independent_raw'] = False
    for name in ('release','tag_recording','tag_total','disc_total','seed'):
        if len({item[name].lower() for item in copies if item.get(name)})>1:
            disputed = True
    if any(item.get('ambiguous') or item.get('tag_conflict') or item.get('conflicting_totals')
           for item in copies):
        disputed = True
    claims = ('job', 'release', 'tag_release','tag_recording','tag_total','disc_total','legacy_ids',
              'seed','acoustic_ids','ambiguous','peer_ids','vote_history', *fields)
    summary.setdefault('duplicate_claims', []).append(dict(disputed=disputed,
        representative=row['job'], members=[{key:item.get(key) for key in claims} for item in copies]))
    row = dict(row, **merged, roots=sorted({v for item in copies for v in item['roots']}))
    if disputed:
        row['ambiguous'] = [*row['ambiguous'],'duplicate placement']
        summary['conflicts'].append('Duplicate audio has different placement claims')
    return row, path, bases


def independent_raw(peer, *, remaster=False):
    """Replay source tags and current acoustic evidence without placement votes.

    The recorded assignment, local catalog matches, path hints and inferred
    release must not help another file choose an edition.
    """
    hits = peer.get('acoustic_ids') or []
    shared=bool(remaster and peer.get('remaster_bound') and len(hits)==2)
    if (not peer.get('original_raw') or peer.get('acoustic_complete') is not True
            or (len(hits)!=1 and not shared) or not peer.get('acoustic_binding')
            or not all(peer.get(k) for k in ('tag_title','tag_album','tag_position','tag_artist','duration'))
            or peer.get('ambiguous') or peer.get('tag_conflict') or peer.get('conflicting_totals')
            or peer.get('tag_recording') and mbid(peer['tag_recording']) not in hits):
        return None
    keys = ('job','audio','file','barcode','duration','track','ambiguous','sidecars','codes','peer_ids',
            'acoustic_policy','claimed_tracks','claimed_positions','claimed_discs','tag_release','acoustic_ids',
            'tag_albumartist','acoustic_complete','legacy_ids','conflicting_totals','version_tags','acoustic_binding',
            'tag_artist','tag_recording','compilation','tag_album','tag_title','tag_position','tag_disc',
            'tag_conflict','tag_total','disc_total','dependent_placement','tag_date','strong_pair')
    source = {key:peer[key] for key in keys if key in peer}
    source.update(independent_raw=True, vote_history='raw', seed=hits[0],
        recordings={hits[0]:3 if source.get('tag_recording') else 2},
        release=peer.get('tag_release') or '', title=peer['tag_title'],
        album=peer['tag_album'], artist=m.discovery_text(peer.get('tag_albumartist') or ''),
        position=peer['tag_position'], disc=peer.get('tag_disc') or '',
        roots=sorted({peer['file'], peer['audio']} - {'', None}),
        fragment='', packed='', side='', path_title='', path_enabled=False, disc_evidence={'claims':[], 'ids':[]})
    if remaster and peer.get('remaster_bound'):
        source['remaster_bound']=peer['remaster_bound']
        if shared:
            # No general acoustic seed, recording preference or vote.
            source.update(remaster_hits=hits,acoustic_ids=[],seed='',recordings={})
    return source


def collect(job, asset, data, local, policy):
    keys, focus = describe(job,asset,data,local,policy)
    with transaction.atomic():
        previous = AlbumObservation.objects.filter(job=job).values(*SCOPE_KEYS).first() or {}
        lock_scopes(previous, keys)
        queue.owned(job)
        AlbumObservation.objects.update_or_create(job=job, defaults={**keys,'evidence':focus})
    peers = _snapshot(_peers(job, keys, focus))
    summary = dict(duplicates=0, excluded=0, incomplete=False, bases={}, conflicts=[], inputs=[],
                   peer_scope=keys, peer_revision=_revision([focus, peers]))
    if len(peers)>WINDOW*3:
        summary['context_limited']=True
    inputs = [(focus, job.location.relative_path, [], True)]
    opposition = {}
    for index,entry in enumerate(peers):
        other = entry['evidence']
        if (other['job'] != str(entry['job_id']) or
                other['file'] != entry['job__location__asset__sha256']):
            summary['excluded'] += 1
            continue
        # Project claims before comparing album/artist text. A matching
        # UUID remains material even if this file cannot join the solve.
        opposition[other['job']] = {k:other[k] for k in (
            'job','tag_release','track','claimed_tracks','legacy_ids','peer_ids',
            'tag_position','tag_disc','claimed_positions','claimed_discs') if k in other}
        opposition[other['job']]['opposition_only'] = True
        if index>=WINDOW*3:
            continue
        bases = [key for key,value in keys.items() if value and value == entry[key]]
        if other.get('dependent_placement') and policy.get('IDENTIFY_PROFILE') == 'best_match':
            raw = independent_raw(other,remaster=bool(focus.get('tag_album','').endswith(' remastered')
                and focus['tag_album']==other.get('tag_album') and 'remaster' in focus.get('tag_title','').casefold()))
            if raw:
                other = raw
                # The group may have been found through a local release ID.
                if 'release' in bases and not raw['release']:
                    bases.remove('release')
        anchored = 'release' in bases or 'barcode' in bases
        disagree = any(focus[k] and other[k] and focus[k]!=other[k] for k in ('album','artist'))
        relevant = anchored or not (disagree or ('folder' in bases and
            not (focus['album'] and other['album']) and not (focus['position'] and other['position'])))
        # Keep conflicting identifiers and positions as opposition. An
        # inferred or challenged placement cannot seed or fill another set.
        if not bases or other.get('dependent_placement') and not other.get('independent_raw'):
            relevant = False
        if not relevant:
            summary['excluded'] += 1
        inputs.append((other, entry['job__location__relative_path'], bases, relevant))
    rows = []
    for family in _families(inputs):
        representative = _representative(family, summary)
        if not representative:
            continue
        row, path, bases = representative
        if 'incomplete audio lineage' in row['ambiguous']:
            summary['conflicts'].append('Incomplete audio lineage')
        if len(rows)>WINDOW:
            summary['context_limited']=True
            continue
        kind = ('This file' if not rows else 'Shared release' if 'release' in bases
                else 'Shared barcode' if 'barcode' in bases else 'Shared folder' if 'folder' in bases
                else 'Album and artist only')
        name = safe_display(path.rsplit('/', 1)[-1]) if path else None
        summary['inputs'].append(dict(job=row['job'],name=name or 'Filename withheld',
            disc=row['disc'],number=row['position'],bases=bases,kind=kind))
        if rows:
            summary['bases'][row['job']] = bases
        rows.append(row)
        # The merged representative already carries its whole family's
        # negative claims. Never count one audio lineage as two claimants.
        for member, *_ in family:
            opposition.pop(member['job'], None)
    if opposition:
        rows[0] = dict(rows[0], opposition_claims=list(opposition.values()))
        summary['opposition_count'] = len(opposition)
    if rows[0]['ambiguous']:
        summary['conflicts'].append('Conflicting source claims for '+', '.join(rows[0]['ambiguous']))
    from .album_patterns import issues
    summary['patterns']=issues(rows)
    summary['members'] = len(rows)
    summary['assignment_revision'] = _revision(rows)
    return rows, summary
