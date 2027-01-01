"""Corroborate narrowly defined album-wide title and credit conventions."""
import re
from .identification_evidence import digest
from . import credit_comparison, disc_evidence, identifiers, matching, track_assignment


def _live(title):
    match = re.fullmatch(r'(.+?)\s+(?:\(live\)|\[live\])(?:\s+live)?', (title or '').strip(), re.I)
    return match[1] if match else ''


def _title(title):
    return matching.discovery_text(re.sub(r'\s+[&+/]\s+', ' and ', (title or '').replace('×', 'x')))


def score_title(data, selected):
    titles = data['tags'].get('title') or []
    proposed = selected.get('title')
    return bool(len(titles)==1 and proposed and proposed!='Withheld'
                and not matching.versions(proposed) and not matching.versions(titles[0])
                and _title(proposed) and _title(titles[0])==_title(proposed))


def _neutral(credit):
    """Bind names to distinct IDs without splitting free text or discarding roles."""
    members = credit_comparison.members(credit)
    if (not members or members[-1]['join'].strip()
            or any(credit_comparison.key(m['join']) not in ('&','+','/',',','and')
                   for m in members[:-1])):
        return {}
    names = {m['id']:credit_comparison.key(m['name']) for m in members}
    if len(names)!=len(members) or len(set(names.values()))!=len(members):
        return {}
    return names


def credit_signature(credit):
    names = _neutral(credit)
    return digest(names) if names else ''


def _score_signature(track):
    # The complete composer and ensemble from the source track must occur
    # on the nested recording. Only an extra choir may be added, and its ID
    # and name must also be corroborated on the standalone recording.
    named = _neutral(track.get('artist-credit'))
    recorded = _neutral(track['recording'].get('artist-credit'))
    if not named or not named.items() <= recorded.items():
        return ''
    extras = recorded.keys() - named.keys()
    if len(extras)>1 or any(not re.search(r'\b(?:choir|chorus|voices|chorale)\b',recorded[k]) for k in extras):
        return ''
    return digest(recorded)


def score_credit(observed, selected):
    signature = observed.get('album_support',{}).get('score_credit')
    return bool(signature and signature==selected.get('credit_signature')
                and selected.get('duration_source')=='recording_detail')


def _ensemble(credit):
    # Match roles only on actual credit members, never infer an ensemble
    # by splitting an arbitrary source string at an ampersand.
    return any(re.search(r'\b(?:orchestra|orchester|orchestre|filharmonisch|philharmonic|'
                         r'choir|chorus|ensemble|symphony|quartet|quintet|sinfonia)\b',
                         matching.discovery_text(member['name'])) for member in credit[1:])


def _convention(row, release, track):
    recording = track['recording']
    credit = track.get('artist-credit') or recording.get('artist-credit')
    hint = row.get('path_title')
    if (matching.versions(hint) and matching.versions(hint)!=matching.versions(row.get('tag_title'))
            or not matching.credit_matches(credit, row.get('tag_artist'))
            or row.get('tag_artist') != row.get('tag_albumartist')):
        return ''
    album = matching.discovery_text(release.get('title'))
    source = row.get('tag_title')
    titles = (track.get('title'), recording.get('title'))
    base = _live(source)
    if (album and base and row.get('tag_album') == album+' live'
            and matching.credit_matches(release.get('artist-credit'), row['tag_albumartist'])
            and _title(base) and all(_title(_live(v) or v)==_title(base) for v in titles)
            and not any(matching.versions(_live(v) or v) for v in (*titles,base))
            and all(matching.discovery_text(v)=='live' for v in row.get('version_tags',[]))):
        return 'live'
    # A composer-only album credit may be paired with a complete track
    # credit. Require provider identities for both, never split free text.
    if (album and row.get('tag_album') == album and _title(source)
            and not row.get('version_tags') and not matching.versions(source)
            and all(_title(v) == _title(source) and not matching.versions(v) for v in titles)):
        lead = credit_comparison.members(release.get('artist-credit'))
        names = credit_comparison.members(credit)
        if (len(lead)==1 and len(names)>1 and names[0]['id']==lead[0]['id']
                and _ensemble(names) and len({m['id'] for m in names})==len(names)
                and credit_comparison.key(lead[0]['name'])==credit_comparison.key(names[0]['name'])
                and all(credit_comparison.key(m['join']) in ('&','+','/','and',',') for m in names[:-1])
                and not names[-1]['join'].strip()):
            return 'score'
    return ''


def _slot(row, release, medium, tracks, claims):
    number = row.get('tag_position')
    track = tracks.get(number)
    if (not track or row.get('acoustic_complete') is not True
            or row.get('tag_conflict') or row.get('ambiguous') or row.get('conflicting_totals')
            or row.get('tag_disc') not in ('','1') or row.get('disc_total') not in ('','1')
            or row.get('tag_total') not in ('',str(len(tracks)))
            or claims.get(('1',number)) != {row['job']}
            or row.get('release') and row['release']!=release['id']
            or row.get('track') and row['track']!=track['id']
            or identifiers.peer_conflicts(row,release,track)
            or not row.get('duration') or not track.get('length')
            or abs(row['duration']-track['length'])>1000):
        return None
    codes = row['codes']
    if (codes.get('invalid') or codes.get('multiple')
            or any(status!='match' and (k,status)!=('isrc','missing')
                   for k,status in identifiers.compare(codes,release,track['recording']).items())
            or 'different' in disc_evidence.compare(row['disc_evidence'],medium).values()):
        return None
    return track


def observe(report, rows, release):
    """Keep the solver unchanged. Compare actual independent tagged slots."""
    if (len(rows)<4 or len(release['media'])!=1 or report.get('collisions')
            or report.get('order_breaks') or report.get('tied') or report.get('excluded_by')):
        return
    medium = release['media'][0]
    if medium['position']!=1:
        return
    tracks = {str(t['position']):t for t in medium['tracks']}
    focus = tracks.get(rows[0].get('tag_position'))
    if not focus:
        return
    mode = _convention(rows[0],release,focus)
    if not mode:
        return
    claims = track_assignment.slot_claims(rows,release)
    target = _slot(rows[0],release,medium,tracks,claims)
    if not target:
        return
    recording = target['recording']['id']
    if (report.get('focus') not in ('',target['id'])
            or mode=='live' and rows[0].get('acoustic_ids')!=[recording]
            or mode=='score' and report.get('focus')!=target['id']):
        return
    roots = set(rows[0].get('roots',[]))
    assigned = {p['job']:p['track_id'] for p in report.get('positions',[])}
    witnesses = {}
    for peer in rows[1:]:
        if (peer.get('tag_artist')!=rows[0].get('tag_artist')
                or peer.get('vote_history') not in ('fresh','confirmed','raw')
                or not peer.get('roots') or roots.intersection(peer['roots'])):
            continue
        track = _slot(peer,release,medium,tracks,claims)
        if (not track or _convention(peer,release,track)!=mode
                or assigned.get(peer['job'],track['id'])!=track['id']):
            continue
        rid = track['recording']['id']
        if rid==recording or rid in witnesses or peer.get('acoustic_ids')!=[rid]:
            continue
        roots.update(peer['roots'])
        witnesses[rid] = peer['job']
    # Three independent positions suffice for a fully bracketed soundtrack
    # slot. Compare assigned positions only, never merely adjacent filenames.
    positions = {p['track'] for p in report.get('positions',[])
                 if witnesses.get(p['recording_id'])==p['job'] and p['disc']==1}
    flanked = {target['position']-1,target['position']+1} <= positions
    if len(witnesses)>=(4 if mode=='score' and not flanked else 3):
        report['best_match_inputs']['album_support'] = dict(
            kind=mode, track=target['id'], recording=recording, peers=witnesses)
        if mode=='score':
            report['best_match_inputs']['album_support'].update(
                score_credit=_score_signature(target),flanked=flanked)


def kind(option, report):
    proof = report.get('best_match_inputs',{}).get('album_support') or {}
    if (proof.get('track')!=option.get('track_id') or proof.get('recording')!=option.get('recording_id')
            or len(proof.get('peers',{}))<3 or option.get('outside_tolerance') or option.get('version_conflict')
            or not {'artist','tracknumber'}<=set(option['matched_fields'])):
        return ''
    if proof.get('kind')=='live' and option.get('unique_acoustic'):
        return 'live'
    if (proof.get('kind')=='score' and (len(proof['peers'])>=4 or
            proof.get('flanked') and proof.get('score_credit') and option.get('release_track_delta_ms') is not None
            and option['release_track_delta_ms']<=250)
            and option.get('album_credit_overlap') and option.get('joint_assignment')
            and option.get('identifiers',{}).get('isrc')=='match'):
        return 'score'
    return ''


def peers(option, report):
    if kind(option, report):
        return report['best_match_inputs']['album_support']['peers']
    return {}


REMASTER_CHECKS = ('too_few_sources','multiple_media','assignment_conflict','missing_year',
                   'focus_rejected','insufficient_peers','positions_verified','candidate_mismatch',
                   'source_year','missing_sibling','family_verified')
REMASTER_REJECTIONS = ('slot','title_year','source_date','lineage','album_total','credit','timing','version',
                       'acoustic','previous_placement','history','rival','source_unavailable')


def _roster_rival(row, track, tracks, other, claims):
    # Only release-bound facts are available on a peer. Require both timings
    # and complete credits, never infer a difference from a missing field.
    from .match_support import rival_separated
    selected=track['recording']
    slots=[t for t in tracks.values() if t['recording']['id']==other]
    result=dict(recording=other,kind='same_edition',separated=False)
    if len(slots)!=1 or sum(t['recording']['id']==selected['id'] for t in tracks.values())!=1:
        return result
    rival=slots[0]
    rec=rival['recording']
    def delta(item):
        length=item.get('length')
        return abs(row['duration']-length) if type(length) is int and length>0 else None
    def different(item):
        credit=item.get('artist-credit')
        return bool(isinstance(credit,list) and credit and all(isinstance(v,dict)
            and isinstance(v.get('artist'),dict) and v['artist'].get('id')
            and v['artist'].get('name') for v in credit)
            and not matching.credit_matches(credit,row['tag_artist']))
    result.update(position=rival['position'],track_delta=delta(rival),recording_delta=delta(rec),
        credit_differs=different(rec) and different(rival),
        title_differs=all(matching.title_relation(selected['title'],item.get('title'))=='different'
                          for item in (rival,rec)))
    result['separated']=bool(row.get('acoustic_binding') and selected['id'] in row.get('strong_pair',())
        and not claims.get(('1',str(rival['position']))) and not rec.get('isrcs')
        and not row['codes'].get('isrc') and delta(selected) in range(501)
        and matching.credit_matches(selected.get('artist-credit'),row['tag_artist'])
        and result['title_differs'] and not matching.versions(rec['title']) and not matching.versions(rival['title'])
        and rival_separated(track['position'],rival['position'],result['track_delta'],
                            result['recording_delta'],not result['credit_differs']))
    return result


def remaster(report,rows,release):
    """Require three distinct, exactly timed source positions with the same year suffix."""
    if not rows or 'remaster' not in (rows[0].get('tag_title') or '').casefold():
        return
    rejected={}
    details=[]
    audit=report['remaster_check']=dict(sources=len(rows),rejected=rejected,replayed=0,peers=0,details=details)
    def reject(code,detail):
        rejected[code]=rejected.get(code,0)+1
        detail['rejection']=code
    if len(rows)<3:
        audit['check']='too_few_sources'
        return
    if len(release['media'])!=1:
        audit['check']='multiple_media'
        return
    if any(report.get(k) for k in ('collisions','order_breaks','tied','excluded_by','incomplete','competitors')):
        audit['check']='assignment_conflict'
        return
    medium = release['media'][0]
    tracks = {str(t['position']):t for t in medium['tracks']}
    claims = track_assignment.slot_claims(rows,release)
    year = (release.get('date') or '')[:4]
    if not re.fullmatch(r'[12][0-9]{3}',year):
        audit['check']='missing_year'
        return
    album = matching.discovery_text(release.get('title'))
    # A previously accepted placement may corroborate the earlier source
    # year only via fresh inspection of the original tags and audio.
    source_date=rows[0].get('tag_date')
    witnesses, roots, comparisons = {}, set(), {}
    roster = {t['recording']['id'] for t in tracks.values()}
    assigned = {p['job']:p['track_id'] for p in report.get('positions',[])}
    # Keep the focus first and use a stable peer order for both passes.
    for row in [rows[0],*sorted(rows[1:],key=lambda r:(r.get('tag_position') or '',r['job']))]:
        detail=dict(job=row['job'],focus=row is rows[0],rejection='none')
        details.append(detail)
        title = re.fullmatch(r'(.{1,420}) \(([12][0-9]{3}) (?:digital )?remaster(?:ed)?\)',
                             (row.get('tag_title') or '')[:512],re.I)
        if not row.get('acoustic_complete'):
            reject('source_unavailable',detail)
            continue
        track = _slot(row,release,medium,tracks,claims)
        if not track or assigned.get(row['job'],track['id'])!=track['id']:
            reject('slot',detail)
            continue
        detail.update(track=track['id'],position=track['position'],recording=track['recording']['id'])
        if source_date and row.get('tag_date',source_date)!=source_date:
            reject('source_date',detail)
            continue
        if not title or title[2]!=year:
            reject('title_year',detail)
            continue
        if not row.get('roots') or roots.intersection(row['roots']):
            reject('lineage',detail)
            continue
        if row.get('tag_total')!=str(len(tracks)) or row.get('tag_album')!=album+' remastered':
            reject('album_total',detail)
            continue
        if row.get('duration')!=track.get('length'):
            reject('timing',detail)
            continue
        if (row.get('tag_artist')!=row.get('tag_albumartist') or not row.get('tag_artist')
                or not matching.credit_matches(release.get('artist-credit'),row['tag_artist'])
                or not matching.credit_matches(track.get('artist-credit'),row['tag_artist'])):
            reject('credit',detail)
            continue
        if (row.get('version_tags') or row.get('path_title') and matching.versions(row['path_title'])
                    and matching.title_relation(row['tag_title'],row['path_title'])!='same'
                or matching.versions(title[1]) or not all(
                    matching.title_relation(title[1],v)=='same'
                    for v in (track.get('title'),track['recording'].get('title')))):
            reject('version',detail)
            continue
        rid = track['recording']['id']
        replay = (row is not rows[0] and row.get('independent_raw') is True
                  and row.get('vote_history')=='raw' and row.get('acoustic_binding')
                  and source_date and row.get('tag_date')==source_date
                  and row.get('remaster_bound')==[release['id'],rid,track['id']])
        hits = (row.get('remaster_hits') if replay and row.get('remaster_hits') else row.get('acoustic_ids')) or []
        separated=False
        if len(hits)==2 and rid in hits:
            detail['rival']=dict(kind='outside_edition',recording=next((k for k in hits if k!=rid),None))
        if len(hits)==2 and rid in hits and len(roster.intersection(hits))==2:
            rival=_roster_rival(row,track,tracks,next(k for k in hits if k!=rid),claims)
            detail['rival']=rival
            comparisons[row['job']]=rival
            separated=rival['separated']
            if not separated:
                reject('rival',detail)
                continue
        if (rid not in hits or rid in witnesses or (row.get('dependent_placement') and not replay)
                or row is not rows[0] and (row.get('vote_history') not in ('fresh','confirmed','raw')
                    or len(hits)>1 and (len(hits)!=2 or not replay and row.get('vote_history')!='fresh'
                        or (roster.intersection(hits)!={rid} and not separated) or row.get('tag_recording')
                        and row['tag_recording'].lower()!=rid))):
            code=('previous_placement' if row.get('dependent_placement') and not replay else
                  'acoustic' if rid not in hits or rid in witnesses else
                  'rival' if len(hits)>1 and roster.intersection(hits)!={rid} else 'history')
            reject(code,detail)
            continue
        audit['replayed']+=int(bool(replay))
        witnesses[rid] = row['job']
        roots.update(row['roots'])
    target = tracks.get(rows[0].get('tag_position'))
    audit['peers']=sum(key!=rows[0]['job'] for key in witnesses.values())
    if not target or witnesses.pop(target['recording']['id'],None)!=rows[0]['job']:
        audit['check']='focus_rejected'
        return
    if len(witnesses)<2:
        audit['check']='insufficient_peers'
        return
    audit['check']='positions_verified'
    report['best_match_inputs']['remaster'] = dict(track=target['id'],year=year,peers=witnesses,
        rivals=comparisons)


def remaster_witnesses(choice, summary, rows, release):
    # The sibling release and the complete comparison are bound separately
    # by Best Match. Rebuild these position witnesses from the locked inputs.
    if (not release or release['id']!=choice.get('release_id') or not choice.get('remaster_family')
            or 'remaster_family' not in choice['best_match'].get('exceptions',())):
        return {}
    report=next((r for r in summary['editions'] if r['release']==release['id']),{})
    proof=report.get('best_match_inputs',{}).get('remaster')
    if not proof or proof.get('track')!=choice.get('track_id'):
        return {}
    rebuilt=dict(report,best_match_inputs={})
    remaster(rebuilt,rows,release)
    if rebuilt['best_match_inputs'].get('remaster')!=proof:
        return {}
    return {job:rid for rid,job in proof['peers'].items()}


def remaster_family(o,report,data,options):
    return remaster_gate(o,report,data,options)=='family_verified'


def remaster_gate(o,report,data,options):
    proof = report.get('best_match_inputs',{}).get('remaster',{})
    if (not proof or proof.get('track')!=o.get('track_id') or len(proof.get('peers',{}))<2
            or o.get('calendar_conflicts')!=['date'] or set(o['mismatches'])!={'title','album','date'}
            or not {'artist','albumartist','tracknumber'}<=set(o['matched_fields'])
            or o.get('release_track_delta_ms')!=0 or o.get('provider_recording_delta_ms') is None
            or o['provider_recording_delta_ms']>500 or report.get('focus') not in ('',None,o['track_id'])
            or not o.get('source_track_total') or o['source_track_total']!=o.get('track_count')
            or not o.get('single_medium') or o.get('outside_tolerance')
            or set(o.get('version_sources',[]))-{'tag','filename'}):
        return 'candidate_mismatch'
    dates = data['tags'].get('date',[])
    if len(dates)!=1 or not re.fullmatch(r'[12][0-9]{3}',dates[0]) or dates[0]>=proof['year']:
        return 'source_year'
    # A same-day sibling must explicitly name this precise remaster and
    # carry the same recording ID. An omitted qualifier alone is insufficient.
    sibling=any(v['release_id']!=o['release_id'] and v.get('recording_id')==o['recording_id']
        and v.get('release_group')==o['release_group'] and v['text'].get('date')==o['text']['date']
        and v.get('position')==o['position'] and v.get('disc')==o['disc']
        and v.get('track_count',0)>o['track_count'] and v.get('release_track_delta_ms') is not None
        and v['release_track_delta_ms']<=500 and {'artist','albumartist','title'}<=set(v['matched_fields'])
        and not any(v.get(k) for k in ('manual_lookup','review_only_tracklist','id_conflict','identifier_disagreement',
                                        'version_conflict','recording_conflict','invalid_identifiers'))
        for v in options)
    return 'family_verified' if sibling else 'missing_sibling'


def neutral_credit(o):
    """Reorder complete named members only. Never infer a guest or a role."""
    credit = o.get('credit_comparison') or {}
    members = credit.get('members') or []
    sources = credit.get('source_names') or []
    if (not 2<=len(members)<=4 or len(sources)!=1 or 'artist' not in o['mismatches']
            or not o.get('unique_acoustic') or not o.get('joint_assignment')
            or o['identifiers'].get('musicbrainz_artistid')!='match'
            or len({credit_comparison.key(m['name']) for m in members})!=len(members)
            or set(credit.get('listed_ids',[]))!={m['id'] for m in members}
            or len(set(credit.get('listed_ids',[])))!=len(members) or credit.get('recording_only')
            or members[-1]['join'].strip() or any(credit_comparison.key(m['join']) not in
                    ('&','+','/',',','and') for m in members[:-1])):
        return False
    from itertools import permutations
    return any(credit_comparison.prefix_length(sources[0],
               [dict(m,join=' & ') for m in order])==len(members) for order in permutations(members))
