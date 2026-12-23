"""Maximum weight one-to-one comparison, with optional unmatched inputs."""
from collections import Counter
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


def edge(row, release, slot, tolerance):
    disc, track = slot
    rec = track['recording']
    if row['ambiguous'] or row['release'] and release['id'] != row['release']:
        return 0
    if row['track'] and row['track'] != track['id']:
        return 0
    codes=identifiers.compare(row['codes'],release,rec)
    if 'different' in codes.values():
        return 0
    delta = track.get('length') or rec.get('length')
    timed = bool(delta and row['duration'])
    if timed and abs(delta-row['duration']) > tolerance:
        return 0
    relation = m.title_relation(row['title'], track.get('title') or rec['title'], row['fragment'])
    if relation == 'version difference':
        return 0
    strength = max(row['recordings'].get(rec['id'],0), 3 if codes.get('isrc')=='match' else 0)
    if not strength and any(value>=3 for value in row['recordings'].values()):
        return 0
    placed = row['position'] == str(track['position']) and (
        row['disc']==str(disc) or not row['disc'] and len(release['media'])==1)
    # Correlated clues in one family contribute at most their strongest value.
    sound = max(6 if row['track'] else 0, strength)
    text = {'same':4, 'fragment':1}.get(relation,0)
    if not (sound or text or (placed and timed)):
        return 0
    evidence=disc_evidence.compare(row['disc_evidence'], next(
        medium for medium in release['media'] if medium['position']==disc))
    if 'different' in evidence.values():
        return 0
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


def assess(rows, release, policy, budget):
    slots = sorted(((medium['position'], t) for medium in release['media'] for t in medium['tracks']),
                   key=lambda slot:(slot[0],slot[1]['position']))
    # A file anchored to another edition cannot collide with this edition.
    # Keep the focus row so an incompatible hypothesis gets no placement.
    rows = [rows[0]] + [r for r in rows[1:] if not r['release'] or r['release']==release['id']]
    n = len(rows)
    budget[0] -= 2*n*n*(len(slots)+n)
    if (budget[0] < 0 or {d['position'] for d in release['media']}!=set(range(1,len(release['media'])+1))
            or any({t['position'] for t in d['tracks']}!=set(range(1,len(d['tracks'])+1))
                   for d in release['media'])):
        return {'incomplete':True, 'release':release['id']}
    tolerance=identification_policy.limits(policy)['tolerance']
    rows,pattern=album_patterns.compare(rows,slots,tolerance)
    weights=album_patterns.matrix(rows,release,slots,tolerance,edge)
    total, assigned = solve(weights)
    focus = assigned.get(0)
    margin = total-solve(weights,(0,focus))[0] if focus is not None else 0
    claims = Counter((r['disc'] or ('1' if len(release['media'])==1 else ''),r['position'])
                     for r in rows if r['position'])
    collisions = sum(c>1 for c in claims.values())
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
        source=row['recordings'].get(rec['id'])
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
        positions.append(dict(job=row['job'],disc=d,track=t['position'],weight=weights[i][j], reasons=reasons))
        disc = row['disc'] or ('1' if len(release['media'])==1 else '')
        if disc.isdecimal() and row['position'].isdecimal() and max(len(disc),len(row['position']))<10:
            order.append((int(disc),int(row['position']),j))
    order.sort()
    inversions = sum(a[2]>b[2] for a,b in zip(order,order[1:]))
    # A collision elsewhere cannot alter a source pinned by an explicit
    # release-track UUID, recording, compatible time and unique local edge.
    isolated=False
    if focus is not None:
        d,t=slots[focus]
        isolated=bool(rows[0]['track']==t['id'] and rows[0]['release']==release['id']
            and rows[0]['recordings'].get(t['recording']['id'],0)>=3 and margin>0
            and claims[(str(d),str(t['position']))]==1
            and not any(w[focus] for w in weights[1:]))
    run = numbering_run(rows, slots, assigned, weights, tolerance) if margin>0 and not collisions and not inversions else {}
    return dict(numbering_run=run,pattern=pattern,isolated=isolated,release=release['id'], total=total, positions=positions, matched=len(assigned),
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
    summary['editions'] = ordered
    return ordered
