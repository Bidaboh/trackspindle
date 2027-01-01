"""Maximum weight one-to-one comparison, with optional unmatched inputs."""
from collections import Counter, defaultdict
from . import album_patterns, identification_policy, disc_evidence, identifiers, matching as m


def solve(weights, omit=None):
    # Rectangular Hungarian algorithm. An extra zero-value column per file
    # lets incomplete albums and unrelated inputs remain unassigned.
    n, slots = len(weights), len(weights[0])
    width = slots+n
    owners, prev, v = [0]*(width+1), [0]*(width+1), [0]*(width+1)
    u = [0]*(n+1)
    for row in range(1,n+1):
        owners[0] = row
        slack = [float('inf')]*(width+1)
        used = set()
        j = 0
        while owners[j]:
            used.add(j)
            i = owners[j]
            step = float('inf')
            for k in range(1,width+1):
                if k in used:
                    continue
                weight = weights[i-1][k-1] if k<=slots and (i-1,k-1)!=omit else 0
                cost = -weight-u[i]-v[k]
                if cost < slack[k]:
                    slack[k],prev[k] = cost,j
                if slack[k] < step:
                    step, target = slack[k],k
            for k in range(width+1):
                if k in used:
                    u[owners[k]] += step
                    v[k] -= step
                else:
                    slack[k] -= step
            j = target
        while j:
            owners[j] = owners[prev[j]]
            j = prev[j]
    chosen = {i-1:j for j,i in enumerate(owners[1:slots+1])
              if i and (i-1,j)!=omit and weights[i-1][j]}
    return sum(weights[i][j] for i,j in chosen.items()), chosen


EDGE_REASONS = ('Conflicting source claims','Different release','Different release-track ID',
    'Peer identifiers conflict or cannot be confirmed','Peer history cannot supply independent support',
    'Recording identifier missing or different','Multiple ISRCs require a qualifying fingerprint',
    'Fingerprint supports another recording','Shared fingerprint needs independent recording evidence',
    'Conflicting or unresolved identifiers','Duration outside tolerance','Different version',
    'Another recording is supported','Insufficient position, title or audio evidence','Disc evidence conflicts',
    'No compatible tagged position found.')


def recording_strength(row, recording):
    # Older observations used 2 for both local similarity and AcoustID.
    # Both solves and cross-edition ranking must use only independent evidence.
    strength = row['recordings'].get(recording, 0)
    if strength == 2 and recording not in row.get('acoustic_ids', ()):
        return 0
    return strength


def edge(row, release, slot, tolerance, *, inspect_only=False, rejected=None):
    def reject(reason):
        if rejected is not None:
            rejected.append(reason)
        return 0
    disc, track = slot
    rec = track['recording']
    if row['ambiguous']:
        return reject('Conflicting source claims')
    if row['release'] and release['id'] != row['release']:
        return reject('Different release')
    if row['track'] and row['track'] != track['id']:
        return reject('Different release-track ID')
    if ('vote_history' in row or 'negative_legacy_ids' in row) and identifiers.peer_conflicts(row,release,track):
        return reject('Peer identifiers conflict or cannot be confirmed')
    if row.get('vote_history')=='protected' or (
            row.get('vote_history')=='committed' and row.get('retained_slot')!=track['id']):
        return reject('Peer history cannot supply independent support')
    codes=identifiers.compare(row['codes'],release,rec)
    if 'different' in codes.values() or identifiers.unresolved(row['codes'], codes):
        return reject('Conflicting or unresolved identifiers')
    if 'isrc' in row['codes'].get('multiple', []):
        # A newly eligible set must not override a competing recording tag
        # or lend another file an assignment without independent evidence.
        embedded = (row.get('tag_recording') or '').lower()
        recording_ids = [embedded] if embedded else row.get('legacy_ids')
        shared = ((row.get('shared_slot') or row.get('retained_slot')) == track['id'] == row.get('track')
                  and row.get('tag_release') == release['id'] and rec['id'] in row.get('acoustic_ids', []))
        # A missing fingerprint may be inspected independently for the UI.
        # The matrix always uses the ordinary acoustic requirement.
        missing_for_review = inspect_only and not row.get('acoustic_ids')
        if recording_ids != [rec['id']]:
            return reject('Recording identifier missing or different')
        short_focus = (row.get('short_slot') == track['id'] == row.get('track')
                       and row.get('tag_release') == release['id'] and not row.get('acoustic_ids'))
        if not shared and not short_focus and not missing_for_review and row.get('acoustic_ids') != [rec['id']]:
            if not row.get('acoustic_ids'):
                return reject('Multiple ISRCs require a qualifying fingerprint')
            if rec['id'] not in row['acoustic_ids']:
                return reject('Fingerprint supports another recording')
            return reject('Shared fingerprint needs independent recording evidence')
    delta = track.get('length') or rec.get('length')
    timed = bool(delta and row['duration'])
    if timed and abs(delta-row['duration']) > tolerance:
        return reject('Duration outside tolerance')
    relation = m.title_relation(row['title'], track.get('title') or rec['title'], row['fragment'])
    if relation == 'version difference':
        return reject('Different version')
    strength = max(recording_strength(row, rec['id']), 3 if codes.get('isrc')=='match' else 0)
    if not strength and any(value>=3 for value in row['recordings'].values()):
        return reject('Another recording is supported')
    placed = row['position'] == str(track['position']) and (
        row['disc']==str(disc) or not row['disc'] and len(release['media'])==1)
    # Correlated clues in one family contribute at most their strongest value.
    sound = max(6 if row['track'] else 0, strength)
    text = {'same':4, 'fragment':1}.get(relation,0)
    if not (sound or text or (placed and timed)):
        return reject('Insufficient position, title or audio evidence')
    evidence=disc_evidence.compare(row['disc_evidence'], next(
        medium for medium in release['media'] if medium['position']==disc))
    if 'different' in evidence.values():
        return reject('Disc evidence conflicts')
    edition = 'match' in evidence.values() or any(
        codes.get(k)=='match' for k in ('label','barcode','catalognumber'))
    return 3*int(edition) + 4*sound + 2*text + 3*int(placed) + int(timed)


def numbering_run(rows, slots, assigned, weights, tolerance):
    """Explain consecutive evidence around the focus without changing any positions."""
    anchors = {}
    for i,j in assigned.items():
        row = rows[i]
        disc, track = slots[j]
        rec = track['recording']
        source = row.get('tag_position') or ''
        length = track.get('length') or rec.get('length')
        if (not source.isdecimal() or len(source)>6 or not int(source)
                or row.get('tag_disc') not in ('',None,str(disc))
                or not length or not row.get('duration') or abs(row['duration']-length)>tolerance
                or weights[i].count(max(weights[i]))!=1 or weights[i][j]!=max(weights[i])
                or not (row.get('track')==track['id'] or row['recordings'].get(rec['id'],0)>=3)
                or m.title_relation(row.get('tag_title'),track.get('title') or rec['title'])!='same'):
            continue
        key = (disc,int(source))
        if key in anchors:
            return {}
        anchors[key] = (track['position'],i)
    for (disc,number),(target,i) in anchors.items():
        if i or number==target:
            continue
        offset = target-number
        first = last = number
        while anchors.get((disc,first-1),(None,))[0]==first-1+offset:
            first -= 1
        while anchors.get((disc,last+1),(None,))[0]==last+1+offset:
            last += 1
        if last-first>=2:
            return dict(disc=disc, first=first, last=last, start=first+offset,
                        end=last+offset, count=last-first+1)
    return {}


def pinned(row, release, slot, tolerance):
    """A copy must independently identify the same edition, slot and audio."""
    disc, track = slot
    rec = track['recording']
    duration = track.get('length') or rec.get('length')
    medium = next(m for m in release['media'] if m['position'] == disc)
    return bool(row.get('tag_release') == release['id'] and row['track'] == track['id']
        and row.get('tag_recording') == row.get('seed') == rec['id']
        and set(row.get('negative_legacy_ids', row.get('legacy_ids', ()))) <= {track['id'], rec['id']}
        and row.get('tag_position') == str(track['position'])
        and (row.get('tag_disc') or ('1' if len(release['media']) == 1 else '')) == str(disc)
        and not row.get('conflicting_totals')
        and row.get('tag_total') in ('', str(len(medium['tracks'])))
        and row.get('disc_total') in ('', str(len(release['media'])))
        and not row['ambiguous'] and not row.get('tag_conflict') and not row['codes']['invalid']
        and row.get('tag_artist') and m.compare_tag('artist', row['tag_artist'], m.artist_credit(
            track.get('artist-credit') or rec.get('artist-credit') or release.get('artist-credit'))) is True
        and row.get('tag_album') == m.discovery_text(release['title'])
        and m.title_relation(row.get('tag_title'), track.get('title') or rec['title']) == 'same'
        and not m.version_conflict({'edition_version': row.get('version_tags', [])},
                                   track.get('title') or rec['title'], rec['title'])
        and duration and row['duration'] and abs(duration-row['duration']) <= tolerance
        and (row.get('acoustic_ids') == [rec['id']] or
             identifiers.compare(row['codes'], release, rec).get('isrc') == 'match'))


def incompatible_peer(row, track, tolerance):
    # Missing evidence or a zero assignment score alone cannot clear a claim.
    rec = track['recording']
    known = track.get('length') or rec.get('length')
    other = row.get('seed')
    return bool(row.get('vote_history') in ('fresh','confirmed')
        and not row['release'] and not row['track']
        and not row['ambiguous'] and not row.get('tag_conflict')
        and not row['codes']['invalid'] and not row['codes']['multiple']
        and other and other == row.get('tag_recording') and other != rec['id']
        and row.get('acoustic_ids') == [other] and rec['id'] not in row['recordings']
        and set(row.get('negative_legacy_ids', row.get('legacy_ids', ()))) <= {other}
        and row.get('tag_title') and m.title_relation(row['tag_title'],
            track.get('title') or rec['title']) == 'different'
        and known and row['duration'] and abs(known-row['duration']) > tolerance)


def slot_claims(rows, release):
    """Index original UUIDs and numbers separately from eligibility and score."""
    by_track = {}
    by_number = defaultdict(set)
    for medium in release['media']:
        for track in medium['tracks']:
            key = (str(medium['position']), str(track['position']))
            by_track[track['id']] = key
            by_number[key[1]].add(key)
    owners = defaultdict(set)
    for row in [*rows, *rows[0].get('opposition_claims', ())]:
        # A contradictory release tag cannot erase an explicit claim on
        # this release track. Legacy IDs count only when they name a slot.
        ids = set(row.get('claimed_tracks', ())) | set(row.get('negative_legacy_ids', row.get('legacy_ids', ())))
        roles = row.get('peer_ids') or {}
        ids.update(roles.get('musicbrainz_releasetrackid', ()))
        ids.update(roles.get('musicbrainz_trackid', ()))
        ids.add(row.get('track'))
        for track_id in ids:
            if track_id in by_track:
                owners[by_track[track_id]].add(row['job'])
        # A number alone is not an edition claim from an unrelated album.
        # UUIDs above are unconditional, including contradictory editions.
        if (row.get('opposition_only') and release['id']!=row.get('tag_release')
                and release['id'] not in roles.get('musicbrainz_albumid', ())):
            continue
        if row.get('release') and row['release'] != release['id']:
            continue
        numbers = set(row.get('claimed_positions', ())) | {row.get('tag_position'), row.get('position')}
        discs = (set(row.get('claimed_discs', ())) | {row.get('tag_disc'), row.get('disc')}) - {'', None}
        for number in numbers:
            for key in by_number.get(number, ()):
                if not discs or key[0] in discs:
                    owners[key].add(row['job'])
    return owners


def tagged_slot_check(rows, slots, release, weights, tolerance, track_id, claims):
    # Inspect only the tagged focus position. No change to the matrix, assignment,
    # rank, peer observations or catalog. An unresolved recording stays unresolved.
    row = rows[0]
    if not track_id or row.get('track') != track_id or row.get('tag_release') != release['id']:
        return ''
    for j, (disc, track) in enumerate(slots):
        if track['id'] != track_id:
            continue
        if (row.get('conflicting_totals') or row.get('tag_conflict')
                or row.get('tag_position') != str(track['position'])
                or row.get('tag_disc') != str(disc) and (row.get('tag_disc') or len(release['media']) != 1)
                or not edge(dict(row,shared_slot=track_id),release,(disc,track),tolerance,inspect_only=True)):
            return 'incompatible'
        if (claims[str(disc), str(track['position'])] - {row['job']}
                or any(w[j] or (p.get('position') == str(track['position'])
                               and p.get('disc') in ('',str(disc))) for p,w in zip(rows[1:],weights[1:]))):
            return 'contested'
        return 'unopposed'
    return ''


def shape_valid(release):
    media=release['media']
    return ({d['position'] for d in media}==set(range(1,len(media)+1))
            and all({t['position'] for t in d['tracks']}==set(range(1,len(d['tracks'])+1)) for d in media))


def assess(rows, release, policy, budget, *, bases=None, inspect_track=None):
    if not shape_valid(release):
        return {'incomplete':True,'release':release['id'],'incomplete_reason':'tracklist_shape'}
    slots = sorted(((medium['position'], t) for medium in release['media'] for t in medium['tracks']),
                   key=lambda slot:(slot[0],slot[1]['position']))
    # Preserve raw opposition before interpreting numbering or excluding
    # another edition from the assignment. Only the focus can advance.
    sources = rows
    rows = [rows[0]] + [r for r in rows[1:] if not r['release'] or r['release']==release['id']]
    n = len(rows)
    budget[0] -= 2*n*n*(len(slots)+n)
    if budget[0] < 0:
        return {'incomplete':True,'release':release['id'],'incomplete_reason':'assignment_budget'}
    tolerance=identification_policy.limits(policy)['tolerance']
    claims = slot_claims(sources, release)
    rows,pattern=album_patterns.compare(rows,slots,tolerance)
    weights=album_patterns.matrix(rows,release,slots,tolerance,edge)
    slot_check = tagged_slot_check(rows,slots,release,weights,tolerance,inspect_track,claims) if inspect_track else ''
    # Inspect the explicit focus slot independently. Never change the
    # assignment matrix or let a relaxed focus become an album witness.
    inspected=''
    source=rows[0]
    if (policy.get('IDENTIFY_PROFILE')=='best_match' and source.get('track')
            and source.get('tag_release')==release['id'] and not any(weights[0])):
        codes=dict(source['codes'])
        codes.pop('label',None)
        check=tagged_slot_check([dict(source,codes=codes),*rows[1:]],slots,release,weights,
                                2500,source['track'],claims)
        if check=='unopposed':
            inspected=source['track']
    def claim(row):
        return row['disc'] or ('1' if len(release['media']) == 1 else ''), row['position']

    # Only the current job can advance. Keep independently proven copies in
    # the report but give the shared slot a single vote in both solves.
    copies = set()
    limit = min(tolerance, policy.get('IDENTIFY_DURATION_MS', 2000), 2000)
    only = [j for j,w in enumerate(weights[0]) if w]
    if len(only) == 1 and pinned(rows[0], release, slots[only[0]], limit):
        j = only[0]
        copies = {i for i in range(1,n) if weights[i][j] and claim(rows[i]) == claim(rows[0])
                  and pinned(rows[i], release, slots[j], limit)}
    if copies:
        weights = [[0]*len(slots) if i in copies else w for i,w in enumerate(weights)]
    total, assigned = solve(weights)
    focus = assigned.get(0)
    margin = total-solve(weights,(0,focus))[0] if focus is not None else 0
    numbered = Counter(claim(r) for r in rows if r['position'])
    for row in rows:
        if row['position']:
            claims[claim(row)].add(row['job'])
    # An assigned slot can also be disputed by a zero-weight input.
    for i,j in assigned.items():
        disc,track = slots[j]
        claims[str(disc), str(track['position'])].add(rows[i]['job'])
    repeated_jobs = set()
    collisions = 0
    for owners in claims.values():
        if len(owners)>1:
            collisions += 1
            repeated_jobs.update(owners)
    ties = sum(bool(max(w)) and w.count(max(w))>1 for w in weights)
    # Keep order disagreements visible even when exact audio outweighs positions.
    positions = []
    order = []
    for i,j in sorted(assigned.items()):
        row = rows[i]
        d,t = slots[j]
        rec=t['recording']
        reasons=[]
        if row['track']==t['id']:
            reasons.append('release track ID')
        source=recording_strength(row, rec['id'])
        if source:
            reasons.append({2:'acoustic match',3:'recording tag',5:'exact audio'}[source])
        if row['position']==str(t['position']) and (row['disc']==str(d) or
                not row['disc'] and len(release['media'])==1):
            reasons.append('position')
        if row['duration'] and (t.get('length') or rec.get('length')):
            reasons.append('duration')
        relation=m.title_relation(row['title'],t.get('title') or rec['title'],row['fragment'])
        if relation in ('same','fragment'):
            reasons.append('title' if relation=='same' else 'title fragment')
        reasons.extend(k for k,v in identifiers.compare(row['codes'],release,rec).items() if v=='match')
        # Position evidence references the actual recording and release track,
        # never just the coincident disc/track numbers. Provisional focus
        # allowances do not become independent recording evidence.
        scope = ('focus_provisional' if row.get('shared_slot')==t['id'] or row.get('short_slot')==t['id']
                 else 'retained_replay' if row.get('retained_slot')==t['id']
                 else 'unique_acoustic' if row.get('acoustic_complete') is True
                      and row.get('acoustic_ids')==[rec['id']]
                 else 'placement_claim')
        positions.append(dict(job=row['job'],disc=d,track=t['position'],weight=weights[i][j], reasons=reasons,
                              recording_id=rec['id'],track_id=t['id'],evidence_scope=scope))
        if rec['id'] in row.get('advisory_local', ()):
            positions[-1]['advisory_local'] = True
        disc = row['disc'] or ('1' if len(release['media'])==1 else '')
        if disc.isdecimal() and row['position'].isdecimal() and max(len(disc),len(row['position']))<10:
            order.append((int(disc),int(row['position']),j))
    order.sort()
    inversions = sum(a[2]>b[2] for a,b in zip(order,order[1:]))
    # A collision elsewhere cannot alter a source pinned by an explicit
    # release-track UUID, recording, compatible time and unique local edge.
    isolated=False
    incompatible = set()
    opposition = set()
    if focus is not None:
        d,t=slots[focus]
        key = (str(d), str(t['position']))
        if weights[0][focus] and pinned(rows[0], release, slots[focus], limit):
            incompatible = {i for i in range(1,n) if i not in copies and claim(rows[i]) == key
                            and (bases or {}).get(rows[i]['job']) == ['album']
                            and not any(weights[i]) and incompatible_peer(
                                rows[i], t, max(tolerance, policy.get('IDENTIFY_DURATION_MS', 2000)))}
        opposition = claims[key] - {rows[0]['job']} - {rows[i]['job'] for i in copies | incompatible}
        isolated=bool(rows[0]['track']==t['id'] and rows[0]['release']==release['id']
            and rows[0]['recordings'].get(t['recording']['id'],0)>=3 and margin>0
            and claim(rows[0]) == key and numbered[key] == 1 + len(copies) + len(incompatible)
            and not opposition
            and not any(w[focus] for w in weights[1:]))
    issues = []
    occupied = set(assigned.values())
    slot_numbers = {t['id']:j for j,(_,t) in enumerate(slots)}
    possible = set()
    competitors = set(opposition)
    for row in sources[0].get('opposition_claims', ()):
        if row['job'] in repeated_jobs:
            issues.append(dict(job=row['job'],disc=row.get('tag_disc'),number=row.get('tag_position'),
                repeated=True, provisional=False,
                note='Another file claims this release track or position but did not qualify for album support.'))
    for row in sources[1:]:
        if row['job'] in repeated_jobs and row.get('release') and row['release'] != release['id']:
            issues.append(dict(job=row['job'], disc=row.get('disc'), number=row.get('position'),
                repeated=True, provisional=False,
                note='Names a release track here but also claims a different edition.'))
    for i,row in enumerate(rows):
        disc, number = claim(row)
        repeated = row['job'] in repeated_jobs
        competes = bool(i and focus is not None and (weights[i][focus] or row['job'] in opposition))
        if competes:
            competitors.add(row['job'])
        if i in assigned and not repeated and not competes:
            continue
        exact = None
        if i not in assigned and not any(weights[i]):
            exact = next((slot for slot in slots if slot[1]['id']==row.get('track')),None)
            if not exact:
                exact = next((slot for slot in slots if (str(slot[0]),str(slot[1]['position']))==(disc,number)),None)
        provisional = False
        if i in copies:
            note = 'Same confirmed placement. Compare quality separately.'
        elif i in incompatible:
            note = 'Album-only peer with a different recording, title and incompatible duration.'
        elif row['job'] in opposition:
            note = 'Claims this file’s release track or position. Compare both recordings.'
        elif competes:
            note = 'Can also match this file’s position. Compare both recordings.'
        elif i in assigned:
            note = 'Assigned to track ' + str(slots[assigned[i]][1]['position'])
        elif any(weights[i]):
            note = 'Unassigned with a possible placement.'
        else:
            reasons = []
            if exact:
                edge(row,release,exact,tolerance,rejected=reasons)
                # Explain a compatible tagged slot outside the solver. Never
                # change a weight, margin, placement, collision or witness.
                d,t = exact
                j = slot_numbers[t['id']]
                provisional = bool(j not in occupied and j not in possible and not repeated
                    and claims[str(d),str(t['position'])] == {row['job']}
                    and not any(w[j] for w in weights) and row.get('tag_disc')==str(d)
                    and row.get('tag_position')==str(t['position']) and row.get('track')==t['id']
                    and row.get('tag_release')==release['id'] and not row.get('tag_conflict')
                    and not row.get('conflicting_totals') and row.get('duration') and t.get('length')
                    and reasons and reasons[0] in ('Shared fingerprint needs independent recording evidence',
                                                  'Multiple ISRCs require a qualifying fingerprint')
                    and edge(dict(row,shared_slot=t['id']),release,exact,tolerance,inspect_only=True))
                if provisional:
                    possible.add(j)
            note = reasons[0] if reasons else 'No compatible tagged position found.'
        issue = dict(job=row['job'], disc=disc, number=number, repeated=repeated, provisional=provisional, note=note)
        if i and exact:
            issue['identifier_conflicts'] = identifiers.peer_conflicts(row,release,exact[1])
        issues.append(issue)
    run = numbering_run(rows, slots, assigned, weights, tolerance) if margin>0 and not collisions and not inversions else {}
    protected = [rows[i]['job'] for i in sorted(copies | incompatible)] if isolated else []
    return dict(inspected_slot=inspected, provisional_count=len(possible), potential_coverage=100*(len(assigned)+len(possible))//len(slots),
                potential_positions=len(assigned)+len(possible), slot_check=slot_check, competitors=len(competitors), protected_jobs=protected, issues=issues, copy_count=len(copies), incompatible_count=len(incompatible),
                focus_weight=weights[0][focus] if focus is not None else 0,
                numbering_run=run,pattern=pattern,isolated=isolated,release=release['id'], total=total, positions=positions, matched=len(assigned),
                gaps=len(slots)-len(assigned), unmatched=n-len(assigned),
                coverage=100*len(assigned)//len(slots), collisions=collisions,
                tied_rows=ties, order_breaks=inversions, margin=margin,
                focus=slots[focus][1]['id'] if focus is not None else '',
                tied=focus is not None and margin==0, incomplete=False)


def rank(reports, summary):
    ordered = sorted(reports, key=lambda r:(r.get('incomplete',False),
                     bool(r.get('excluded_by')), not r.get('focus'), -r.get('matched',0), -r.get('total',0), r['release']))
    summary['incomplete'] |= any(r['incomplete'] for r in ordered)
    for index,r in enumerate(ordered):
        if r['incomplete']:
            continue
        rival = ordered[1 if index==0 else 0] if len(ordered)>1 else {}
        r['separation'] = (r['total']-rival['total'] if not rival.get('excluded_by') and rival.get('matched')==r['matched'] and rival.get('focus') and r['focus']
                           else None)
        r['rank'] = index+1
        r['competing'] = r['separation']==0
    names = {item['job']: item['name'] for item in summary.get('inputs', [])}
    numbers = {item['job']: i for i,item in enumerate(summary.get('inputs', []), 1)}
    for report in ordered:
        for field in ('positions', 'issues'):
            for entry in report.get(field, []):
                entry['input'] = numbers.get(entry['job'])
                if report.get('rank') == 1 or (field == 'issues' and entry.get('repeated')):
                    entry['name'] = names.get(entry['job'])
    summary['editions'] = ordered
    return ordered



def independent_anchor_positions(rows, release, policy, details, anchors):
    """Solve the independent exact-slot subgraph without the current focus.

    Eligibility is granted by pinned_neighbors, not this function. Retained
    replay allowances are local to this subgraph. No new witness category,
    guessed position, or dependent focus edge is introduced.
    """
    from .witness_history import permits_vote
    expected = {p['job']:p for p in details if p.get('recording')}
    by_job = {r['job']:r for r in rows[1:] if r['job'] in expected}
    slots = {(str(medium['position']),str(track['position'])):(medium['position'],track)
             for medium in release['media'] for track in medium['tracks']}
    tolerance = min(1000, identification_policy.limits(policy)['tolerance'],
                    policy.get('IDENTIFY_DURATION_MS',2000))
    edges = {}
    used_recordings = Counter()
    used_tracks = Counter()
    for job, peer in by_job.items():
        item = expected[job]
        key = (item['disc'],item['position'])
        slot = slots.get(key)
        if not slot:
            continue
        track = slot[1]
        if (track['id'] != item['track_id'] or track['recording']['id'] != item['recording_id']
                or peer.get('track') != track['id']):
            continue
        anchor = anchors.get(job)
        if not permits_vote(peer,shared=True,anchor=anchor):
            continue
        if anchor:
            if anchor.get('track') != track['id']:
                continue
            candidate = dict(peer,retained_slot=track['id'])
        elif peer.get('acoustic_complete') is True and peer.get('acoustic_ids') == [item['recording_id']]:
            candidate = peer
        else:
            continue
        if not edge(candidate,release,slot,tolerance):
            continue
        # Exact-track admission means each row has at most one edge. A
        # collision is an unresolved assignment, not a vote for either row.
        edges[job] = dict(disc=key[0],position=key[1],recording_id=item['recording_id'],
                          track_id=track['id'],basis='retained_replay' if anchor else 'unique_acoustic')
        used_recordings[item['recording_id']] += 1
        used_tracks[track['id']] += 1
    return {job:item for job,item in edges.items()
            if used_recordings[item['recording_id']]==1 and used_tracks[item['track_id']]==1}
