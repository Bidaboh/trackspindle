"""Shared recording-entity observations, separate from placement authorization."""
from . import credit_comparison, identifiers, matching, providers
from .decision_checks import MAX_SHARED_RECORDINGS, measured, recording_conflict


def code_relation(wanted, raw):
    if wanted:
        return identifiers.recording_codes(wanted, raw)
    if not isinstance(raw,(list,tuple)) or any(not identifiers.canonical('isrc',v) for v in raw):
        return 'Invalid'
    return 'Unclaimed' if raw else 'Missing'


def same_codes(left, right):
    if not isinstance(left,list) or not isinstance(right,list):
        return False
    a = {identifiers.canonical('isrc',v) for v in left}
    b = {identifiers.canonical('isrc',v) for v in right}
    return '' not in a and a == b


def metadata_differences(item, detail):
    """Compare the recording itself, independent of release-track spelling or timing."""
    if not isinstance(detail,dict):
        return ['invalid_response']
    differences = [field for field in ('id','title') if detail.get(field)!=item.get(field)]
    if not same_codes(item.get('isrcs',[]),detail.get('isrcs',[])):
        differences.append('isrcs')
    credit = detail.get('artist-credit')
    valid = isinstance(credit,list) and all(
            isinstance(c,dict) and isinstance(c.get('artist'),dict)
            and isinstance(c.get('name'),str) and isinstance(c.get('joinphrase',''),str) for c in credit)
    members = credit_comparison.members(credit) if valid else []
    if not members or members != credit_comparison.members(item.get('artist-credit')):
        differences.append('artist-credit')
    return differences


def lookup(config, report, resource, params):
    """Consume current provider responses with exact cache version binding."""
    sources=[]
    body = providers.get(config,resource,params,sources=sources)
    bind_response(config,report,resource,params,body,sources=sources)
    return body


def bind_response(config, report, resource, params, body, *, sources=()):
    from .provider_frontier import response_certificate
    certificate,_ = response_certificate(config,resource,params,body,sources)
    if not certificate:
        report['cache_unbound'] = True
    else:
        key = certificate['cache_key']
        previous = report.setdefault('cache_inputs',{}).setdefault(key,certificate)
        if previous != certificate:
            report['cache_unbound'] = True


def current_inputs(config, report, *, lock=False):
    from .provider_frontier import current_certificates
    inputs = report.get('cache_inputs') or {}
    return (not report.get('cache_unbound') and isinstance(inputs,dict) and bool(inputs)
            and all(isinstance(v,dict) and v.get('cache_key')==key
                    and isinstance(v.get('resource'),str) and v['resource']
                    and isinstance(v.get('params'),dict)
                    and providers.request_key(config,v['resource'],v['params'])[2]==key
                    for key,v in inputs.items())
            and current_certificates(inputs,lock=lock))


def complete(report):
    expected=set(report.get('expected') or ())
    rows=report.get('rows') or {}
    statuses=report.get('detail_status') or {}
    return (2<=len(expected)<=MAX_SHARED_RECORDINGS and set(rows)==expected==set(statuses)
            and all(v=='complete' for v in statuses.values())
            and all(measured(r.get('delta')) for r in rows.values())
            and bool(report.get('cache_inputs'))
            and not recording_conflict(report)
            and all((report.get('duration_observations') or {}).get(mid,{}).get('release_agreement') is True
                    for mid in report.get('slots',{}))
            and not any(report.get(k) for k in ('delayed','over_budget','cache_unbound')))


def nested_duration(config, detail, mid):
    """Inspect recording fields only. A cached sample cannot settle an untimed rival."""
    from .identity import release_detail, valid_external_id
    members = detail.get('releases')
    if not isinstance(members,list):
        return None
    lengths = set()
    for item in members[:8]:
        if not isinstance(item,dict) or not valid_external_id(item.get('id')):
            continue
        try:
            cached = release_detail(config,item['id'],cache_only=True)
        except ValueError:
            continue
        for medium in (cached or {}).get('media',[]):
            for track in medium['tracks']:
                rec = track['recording']
                if rec['id']!=mid:
                    continue
                if metadata_differences(detail,rec):
                    return 'conflict'
                if rec.get('length'):
                    lengths.add(rec['length'])
    return 'conflict' if len(lengths)>1 else next(iter(lengths),None)


def browse_recording_length(config, detail, mid, budget, report):
    """A recording browse object may provide its own length, never a track length."""
    from . import providers, release_pages
    from .identity import valid_external_id
    members = detail.get('releases')
    # A recording detail sometimes omits release memberships entirely. Use
    # a bounded complete release browse, not arbitrary search hits, to locate
    # exact recording browse representations. Neither release membership nor
    # release-track timing can supply the recording duration by itself.
    if members is None or members==[]:
        audit=report.setdefault('membership_recovery',{}).setdefault(mid,{'attempted':True})
        try:
            members=release_pages.complete(lambda offset,limit:lookup(config,report,'release',
                {'recording':mid,'limit':limit,'offset':offset}),item_key='releases',
                count_key='release-count',offset_key='release-offset',page_budget=budget,max_results=200)
        except providers.ProviderWait:
            raise
        except (OSError,ValueError,release_pages.DiscoveryError):
            audit['incomplete']=True
            return None
        audit['memberships']=len(members)
        audit['complete']=True
    if not isinstance(members,list) or not members:
        return None
    if any(not isinstance(v,dict) or not valid_external_id(v.get('id')) for v in members):
        return None
    ids = sorted({v['id'] for v in members})
    # A recording browse row contains a recording-level length. For larger
    # memberships use two exact, independently located complete browse sets,
    # not a release-track duration or a claim that every release was scanned.
    selected = ids[:2]
    audit = report.setdefault('browse_audit',{}).setdefault(mid,dict(
        memberships=len(ids),requested=len(selected),confirmed=0))
    lengths=set()
    for release_id in selected:
        try:
            records=release_pages.complete(lambda offset,limit:lookup(config,report,'recording',
                {'release':release_id,'inc':'artist-credits+isrcs','limit':limit,'offset':offset}),
                item_key='recordings',count_key='recording-count',offset_key='recording-offset',
                page_budget=budget, max_results=200)
        except providers.ProviderWait:
            raise
        except (OSError,ValueError,release_pages.DiscoveryError):
            audit['incomplete'] = True
            return None
        found=next((v for v in records if v['id']==mid),None)
        if metadata_differences(detail,found):
            audit['conflict'] = True
            return 'conflict'
        length=found.get('length')
        if type(length) is not int or not 0<length<2**31:
            audit['missing'] = True
            return None
        lengths.add(length)
        audit['confirmed'] += 1
    if len(lengths)!=1 or audit['confirmed']!=len(selected):
        audit['conflict'] = True
        return 'conflict'
    return next(iter(lengths))



def required_wait(report, exc):
    report['delayed'] = True
    if report.get('purpose') == 'placement':
        report['provider_wait'] = exc.details()


def acquire(config, data, result, duration, report, *, chosen=None, tagged_track=None, catalog=None,
            release_slots=None):
    """One acquisition path for multi-code placement and advisory single/no-code evidence."""
    from .metadata_fields import safe_display
    tags = data['tags']
    target = report.get('target')
    wanted = identifiers.claimed(identifiers.claims(tags),'isrc')
    slots = report.get('slots') or {}
    release_slots = release_slots or {}
    catalog = catalog or {}
    report['detail_status'] = {}
    report.setdefault('cache_inputs',{})
    report['competition_version'] = 1
    report['claim_scope'] = 'multiple' if len(wanted)>1 else 'single' if wanted else 'none'
    report['expected'] = sorted(result['hits'])
    report['purpose'] = 'placement' if chosen is not None else 'advisory'
    from .recording_constraints import variant,timing
    duration_pages = [8]
    relation_budget=4
    details={}
    for mid in ([target] if target else []) + [k for k in result['hits'] if k != target]:
        length_source = 'recording_detail'
        if chosen is not None and mid == target and type(chosen.get('length')) is int and chosen['length'] > 0:
            item = chosen
            length_source = 'release_recording'
        else:
            try:
                item = lookup(config,report,'recording/' + mid, {'inc':'artist-credits+isrcs'})
            except providers.ProviderWait as exc:
                required_wait(report, exc)
                report['detail_status'][mid] = 'delayed'
                break
            except (OSError, ValueError, providers.InvalidResponse):
                report['detail_status'][mid] = 'lookup_failed'
                continue
        if not isinstance(item, dict) or item.get('id') != mid:
            report['detail_status'][mid] = 'invalid_response'
            continue
        report['detail_status'][mid] = 'invalid_response'
        title, length = item.get('title'), item.get('length')
        credit = item.get('artist-credit')
        raw = item.get('isrcs', [])
        if (not isinstance(title, str) or not title.strip()
                or not isinstance(credit, list) or not credit or not isinstance(raw, list)
                or not all(isinstance(v,str) for v in raw)
                or not all(isinstance(c, dict) and isinstance(c.get('artist'), dict)
                           and isinstance(c.get('name'), str) and isinstance(c.get('joinphrase',''), str)
                           for c in credit)):
            continue
        artist = matching.artist_credit(credit)
        if not artist.strip() or any(not c['name'].strip() for c in credit):
            continue
        details[mid]=item
        status = code_relation(wanted, raw)
        if length in (None,0) and type(length) in (type(None),int):
            # One alternate recording representation. Never time a rival
            # from a release track, catalog estimate or search result.
            attempts = report.setdefault('duration_lookup',{})
            attempts[mid] = 'missing'
            try:
                detail = lookup(config,report,'recording/'+mid,
                                       {'inc':'artist-credits+isrcs+releases'})
            except providers.ProviderWait as exc:
                required_wait(report, exc)
                report['detail_status'][mid] = attempts[mid] = 'delayed'
                break
            except (ValueError,OSError):
                attempts[mid] = 'failed'
            else:
                if metadata_differences(item,detail):
                    attempts[mid] = 'conflict'
                elif type(detail.get('length')) is int and 0<detail['length']<2**31:
                    length = detail['length']
                    attempts[mid] = 'confirmed'
                    length_source = 'alternate_recording_detail'
                elif detail.get('length') in (None,0):
                    hint = nested_duration(config,detail,mid)
                    if hint=='conflict':
                        attempts[mid]='conflict'
                    else:
                        if hint:
                            report.setdefault('nested_duration_hints',{})[mid]=hint
                        try:
                            recovered = browse_recording_length(config,detail,mid,duration_pages,report)
                        except providers.ProviderWait as exc:
                            required_wait(report, exc)
                            report['detail_status'][mid] = attempts[mid] = 'delayed'
                            break
                        if recovered == 'conflict' or (hint and recovered and recovered!=hint):
                            attempts[mid] = 'conflict'
                        elif recovered:
                            length = recovered
                            attempts[mid] = 'confirmed'
                            length_source = 'recording_browse'
        # Only a still-untimed, consistent recording may consume another
        # representation. Preserve every failed or contradictory observation.
        missing_length=(length is None or type(length) is int and length==0)
        if relation_budget and (missing_length and report.get('duration_lookup',{}).get(mid)=='missing'
                and not report.get('browse_audit',{}).get(mid,{}).get('incomplete')
                and not report.get('membership_recovery',{}).get(mid,{}).get('incomplete')
                and not report.get('browse_audit',{}).get(mid,{}).get('confirmed')
                or chosen is None and (mid==target or matching.title_relation(tags['title'][0],title)=='version difference')
                and not missing_length):
            relation_budget-=1
            try:
                alternate=variant(config,report,mid,item,tags)
            except providers.ProviderWait as exc:
                required_wait(report, exc)
                report['detail_status'][mid]='delayed'
                break
            if missing_length:
                hint=report.get('nested_duration_hints',{}).get(mid)
                if alternate and (not hint or hint==alternate):
                    length=alternate
                    length_source='relationship_recording_detail'
                    report['duration_lookup'][mid]='confirmed'
                elif alternate or report['variants'][mid]['status']=='conflict':
                    report['duration_lookup'][mid]='conflict'
            elif alternate and alternate!=length:
                report['variants'][mid]['status']='conflict'
        if type(length) is not int or not 0<length<2**31:
            report.setdefault('duration_observations',{})[mid] = dict(
                source_ms=duration, recording_ms=None, recording_origin=length_source)
            report['detail_status'][mid] = 'missing_duration'
            report.setdefault('untimed_codes',{})[mid] = status
            report.setdefault('untimed_metadata',{})[mid] = dict(
                title=safe_display(title) or 'Withheld',artist=safe_display(artist) or 'Withheld',
                title_match=matching.title_relation(tags['title'][0],title),
                artist_match=matching.compare_tag('artist',tags['artist'][0],artist) is True,
                isrc=status)
            # Catalog lengths may be release-track fallbacks. Show them only as leads.
            if len(catalog.get(mid,()))==1:
                from .models import Recording
                length_hint = Recording.objects.filter(pk=next(iter(catalog[mid])),
                    duration_ms__gt=0).values_list('duration_ms',flat=True).first()
                if length_hint:
                    report.setdefault('catalog_duration_hints',{})[mid] = length_hint
            continue
        # Keep measurement scope explicit. A positive nested value is not
        # interchangeable with a release-track length. When the nested
        # target already fails the existing recording limit but its exact
        # release track is close, acquire a second recording observation for
        # diagnosis only; never replace a conflicting measurement.
        observed = dict(source_ms=duration,recording_ms=length,
                        recording_origin=length_source)
        if mid in slots:
            observations = []
            for _, rec in release_slots.get(mid,[]):
                nested = rec.get('length')
                differences = metadata_differences(item,rec)
                observations.append(dict(metadata_match=not differences, differences=differences, recording_ms=nested,
                    duration_match=nested in (None,0) or nested==length))
            observed['release_observations'] = observations
            observed['release_agreement'] = (len(observations)==len(slots[mid]) and all(
                v['metadata_match'] and v['duration_match'] for v in observations))
        if tagged_track is not None and mid == target and type(tagged_track.get('length')) is int and tagged_track['length'] > 0:
            observed['release_track_ms'] = tagged_track['length']
            if (length_source == 'release_recording'
                    and abs(duration-length)>min(250,config.get('IDENTIFY_DURATION_MS',2000))
                    and abs(duration-tagged_track['length'])<=min(1000,config.get('IDENTIFY_DURATION_MS',2000))):
                try:
                    direct = lookup(config,report,'recording/'+mid,{'inc':'artist-credits+isrcs'})
                except providers.ProviderWait:
                    observed['verification'] = 'delayed'
                except (OSError,ValueError,providers.InvalidResponse):
                    observed['verification'] = 'failed'
                else:
                    if isinstance(direct,dict) and type(direct.get('length')) is int and 0<direct['length']<2**31:
                        observed['independent_recording_ms'] = direct['length']
                    differences = metadata_differences(item,direct)
                    if differences:
                        observed['verification_differences'] = differences
                        observed['verification'] = 'metadata_conflict'
                    elif 'independent_recording_ms' in observed:
                        observed['verification'] = 'consistent' if direct['length']==length else 'duration_conflict'
                    else:
                        observed['verification'] = 'missing'
        observed['reconciliation']=timing(observed,config)
        report.setdefault('duration_observations',{})[mid] = observed
        conflict = (observed.get('release_agreement') is False or
                    observed.get('verification') in ('metadata_conflict','duration_conflict'))
        report['detail_status'][mid] = 'conflict' if conflict else 'complete'
        state = (identifiers.recording_evidence(status, rival=mid != target, present=mid in slots)
                 if chosen is not None else 'Unknown')
        report['rows'][mid] = dict(state='Contradictory' if conflict else state, title=safe_display(title) or 'Withheld',
            artist=safe_display(artist) or 'Withheld', delta=abs(duration-length), isrc=status,
            duration_source=length_source,
            title_match=matching.title_relation(tags['title'][0], title),
            artist_match=matching.compare_tag('artist', tags['artist'][0], artist) is True)
        if config.get('IDENTIFY_PROFILE')=='best_match':
            from .album_support import credit_signature
            report['rows'][mid]['credit_signature'] = credit_signature(credit)
    # Investigate close missing-code competitors only after acquiring all
    # ordinary timing inputs. A relationship cannot clear a timing failure.
    if chosen is not None and target in report['rows'] and not report.get('delayed'):
        selected=report['rows'][target]['delta']
        close=[mid for mid,row in report['rows'].items() if mid!=target
               and row['isrc']=='Missing' and row['delta']-selected<1000]
        for mid in ([target]+sorted(close) if close else []):
            if not relation_budget:
                break
            if mid in report.get('variants',{}):
                continue
            relation_budget-=1
            try:
                alternate=variant(config,report,mid,details[mid],tags)
            except providers.ProviderWait as exc:
                # Supplementary relationships here cannot supply missing timing.
                report['advisory_wait']=exc.details()
                break
            if alternate and alternate!=report['duration_observations'][mid]['recording_ms']:
                report['variants'][mid]['status']='conflict'
    from .version_evidence import compare_mix
    from . import version_evidence
    for mid in report['expected']:
        hit=report['rows'].get(mid) or report.get('untimed_metadata',{}).get(mid) or {}
        measurement=report.get('duration_observations',{}).get(mid,{})
        slots_for_recording=slots.get(mid,[])
        report.setdefault('adjudication',{})[mid]=dict(
            version=version_evidence.relation(tags['title'][0],hit.get('title')),
            mix=compare_mix(tags['title'][0],hit.get('title'),tags.get('remixer'),tags['artist'][0]),
            detail=report['detail_status'].get(mid,'unexamined'),
            code=hit.get('isrc','Unknown'),
            membership=('present' if slots_for_recording else 'absent') if chosen is not None else 'unknown',
            slot_count=len(slots_for_recording),
            recording_timed=measured(measurement.get('recording_ms')),
            track_timed=measured(measurement.get('release_track_ms')))
    if complete(report) and not current_inputs(config,report):
        report['cache_unbound'] = True
    report['complete'] = complete(report)
    report['metrics'] = dict(expected=len(report['expected']),timed=len(report['rows']),
        recovered=sum(r.get('duration_source') in ('alternate_recording_detail','recording_browse','relationship_recording_detail')
                      for r in report['rows'].values()),
        missing=sum(v=='missing_duration' for v in report['detail_status'].values()),
        browse_pages=8-duration_pages[0],cache_inputs=len(report['cache_inputs']))
    return report


def advisory(config,data,result,duration,preferred=()):
    """Never chooses a placement, even with one exact or no source ISRC."""
    from .identification_routes import explicit_recording
    wanted=identifiers.claimed(identifiers.claims(data['tags']),'isrc')
    targets=[mid for mid in result['top'] if explicit_recording(data['tags'],mid)]
    report=dict(rows={},resolved=False,purpose='advisory',competition_version=1,
                claim_scope='multiple' if len(wanted)>1 else 'single' if wanted else 'none',
                expected=sorted(result['hits']),detail_status={})
    if len(targets)==1:
        report['target']=targets[0]
    # Probe the strongest album-slot and explicit recording leads first.
    # Preserve all rivals in the evidence even when only a subset can be timed.
    hits=result['hits']
    order=sorted(hits,key=lambda mid:(mid not in targets,mid not in preferred,-hits[mid],mid))
    if len(order)>MAX_SHARED_RECORDINGS:
        report['over_budget']=True
        if not preferred and not targets:
            report['complete']=False
            report['metrics']=dict(expected=len(hits),timed=0,recovered=0,missing=0,
                                   browse_pages=0,cache_inputs=0)
            return report
    subset={mid:hits[mid] for mid in order[:MAX_SHARED_RECORDINGS]}
    acquire(config,data,dict(result,hits=subset),duration,report)
    if report.get('over_budget'):
        report['expected']=sorted(hits)
        report['metrics']['expected']=len(hits)
        for mid in order[MAX_SHARED_RECORDINGS:]:
            report['detail_status'][mid]='unexamined'
        report['complete']=False
    return report


def wait_for_slot(summary, options, hits):
    """Only retry a real provider delay on an otherwise supported, unresolved slot."""
    proof=summary.get('recording_competition') or {}
    wait=proof.get('provider_wait') or {}
    if (summary.get('temporary_provider') or summary.get('incomplete') or summary.get('conflicts')
            or proof.get('purpose')!='advisory' or not proof.get('delayed') or proof.get('over_budget')
            or wait.get('provider')!='musicbrainz' or type(wait.get('requested')) is not bool
            or not wait.get('until') or len(hits)<2):
        return
    for o in options:
        if (hits.get(o.get('recording_id'),0)>=max(.95,max(hits.values()))
                and o.get('title_relation')=='same' and not o.get('mismatches')
                and not any(o.get(k) for k in ('version_conflict','context_only','review_only_tracklist',
                    'outside_tolerance','totals_conflict','id_conflict','recording_conflict','code_conflict'))
                and {'title','artist','album','tracknumber'}<=set(o.get('matched_fields',()))
                and o.get('release_track_delta_ms') in range(501)):
            summary.update(temporary_provider='musicbrainz',provider_wait=wait,
                           shared_cooldown=not wait['requested'])
            return
