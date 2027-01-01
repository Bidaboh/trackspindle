"""Prospective decision diagnostics. No media or provider reads."""
from collections import Counter
from django.db.models import Count
from . import matching
from .models import IdentificationOutcome, StatisticsDirty, Review
from .decision_checks import GATE_FIELDS, GATE_VERSION, REPORT_FIELDS, profile_inputs

FIELDS = ('title','artist','album','albumartist','date','discnumber','tracknumber','releasecountry')
LABELS = ('Title','Artist','Album','Album artist','Date','Disc','Track','Country')


def diagnose(data, options, reason, summary):
    tags = data['tags']
    missing = [label for key,label in zip(FIELDS,LABELS) if not tags.get(key)]
    counts = Counter()
    for option in options:
        for field in set(option.get('original_mismatches') or option.get('mismatches',())):
            counts['Different '+field] += 1
        for field,status in option.get('identifiers',{}).items():
            if status=='different':
                counts['Different '+field] += 1
            elif status in ('partial', 'multiple', 'unverified'):
                counts['Unresolved '+field] += 1
        for field,flag in (
            ('Conflicting disc or track totals',option.get('totals_conflict')),
            ('Acoustic recording disagreement',option.get('recording_conflict')),
            ('Identifier conflict',option.get('id_conflict')),
            ('Version difference',option.get('title_relation')=='version difference' or option.get('version_conflict')),
            ('Missing timing',option.get('duration_delta_ms') is None),
            ('Outside duration tolerance',option.get('outside_tolerance')),
            ('Multiple tag claims',option.get('conflicting_tags')),
            ('Tied assignment',option.get('assignment_tied'))):
            if flag:
                counts[field]+=1
    if summary.get('placement_code'):
        label=summary['placement_code'].replace('_',' ').capitalize()
    elif summary.get('context_limited'):
        label='Album context limit'
    elif summary.get('patterns') and summary.get('conflicts'):
        label='Systematic tag conflict'
    elif summary.get('temporary_provider'):
        label='Temporary provider failure'
    elif 'Too many' in reason:
        label='Search budget'
    elif summary.get('incomplete') or 'incomplete' in reason.lower():
        label='Incomplete evidence'
    elif summary.get('conflicts') or 'conflict' in reason.lower():
        label='Conflicting claims'
    elif 'settings' in reason or 'profile' in reason or 'Review everything' in reason:
        label='Review policy'
    elif not options:
        label='No candidates'
    elif 'placements fit' in reason or 'competing' in reason.lower():
        label='Competing placements'
    elif 'Local exact' in reason:
        label='Local placement comparison'
    elif 'independent' in reason:
        label='Insufficient corroboration'
    elif 'confirms all identifier values' in reason:
        label='Unresolved identifiers'
    elif 'meets all' in reason and counts:
        label=counts.most_common(1)[0][0]
    else:
        label='Placement requirements'
    return dict(category=label, missing=missing, differences=dict(counts), alternatives=len(options))


def record(row, choice=None, track_id=None):
    # Caller holds the owned job lock. Human approvals and quality decisions
    # never replace an earlier observation.
    # A retry is already a successor. An absent legacy first decision must
    # stay unknown rather than being reconstructed from a later outcome.
    from .models import ReviewDecision
    if ReviewDecision.objects.filter(review__job=row,decision__action__in=(
            'retry','reconsider','automatic_reconsider','queue_retry','retry_outcome')).exists():
        return
    data=row.result.get('analysis') or {}
    group=data.get('album_context') or {}
    diagnostics=group.get('diagnostics')
    if diagnostics is None:
        return
    tags=data.get('tags',{})
    route=(choice.get('route') or choice.get('method') or 'Embedded IDs' if choice else 'Review')
    route={'exact_pcm':'Exact decoded audio','exact_bytes':'Identical file','best_match':'Best match'}.get(route,route)
    from .diagnostics import observation
    observed = (observation(data, '', [choice], choice) if choice else
                Review.objects.filter(pk=row.result.get('review_id'), job=row).values(
                    'diagnostic','diagnostic_code','diagnostic_engine').first() or {})
    _,created=IdentificationOutcome.objects.get_or_create(job=row, defaults=dict(
        **observed,
        profile=group.get('profile','unknown'), gates=group.get('gate_input',{}), initial_track=track_id,
        route=route, reason='' if choice else diagnostics['category'],
        second_pass=bool(group.get('second_pass')),
        family=str(data['technical'].get('format_family') or 'unknown')[:32],
        missing=sum(1<<i for i,k in enumerate(FIELDS) if not tags.get(k)),
        acoustic=group.get('acoustic_status','disabled')))
    if created:
        StatisticsDirty.objects.update_or_create(key='identification', defaults={'source':'identification'})


def snapshot():
    methods, reasons, absent = Counter(), Counter(), Counter()
    formats, lookups, profiles, engines = {}, {}, {}, {}
    revised=tracked=0
    total=automatic=second=rescued=0
    rows=IdentificationOutcome.objects.values('route','reason','second_pass','missing','family','acoustic','profile','revised','diagnostic_engine')
    for row in rows.annotate(n=Count('job')).iterator():
        n=row['n']
        total+=n
        ok=row['route']!='Review'
        methods[row['route']]+=n
        automatic+=n*ok
        second+=n*row['second_pass']
        rescued+=n*row['second_pass']*ok
        engine=engines.setdefault(str(row['diagnostic_engine'] or 'unknown'),dict(total=0,automatic=0,revised=0))
        engine['total']+=n
        engine['automatic']+=n*ok
        engine['revised']+=n*row['revised']
        tracked+=n*(row['profile']!='unknown' and ok)
        revised+=n*row['revised']
        for dimension,field in ((profiles,'profile'),(formats,'family'),(lookups,'acoustic')):
            pair=dimension.setdefault(row[field],[0,0])
            pair[0]+=n*ok
            pair[1]+=n
        if not ok:
            reasons[row['reason']]+=n
            for i,label in enumerate(LABELS):
                if row['missing'] & (1<<i):
                    absent[label]+=n
    def bars(values):
        return [dict(label=k,count=v) for k,v in values.most_common()]
    from .identity_progress import snapshot as lifecycle
    return {'identification':dict(lifecycle=lifecycle(),total=total,automatic=automatic,second=second,rescued=rescued,
        methods=bars(methods),reasons=bars(reasons),absent=bars(absent),formats=formats,lookups=lookups,profiles=profiles,engines=engines,revised=revised,tracked=tracked)}


def revision(row, track_id):
    changed=IdentificationOutcome.objects.filter(job=row,initial_track__isnull=False,
        revised=False).exclude(initial_track=track_id).update(revised=True)
    if changed:
        StatisticsDirty.objects.update_or_create(key='identification',defaults={'source':'identification'})


def gate_input(option, data, summary):
    """Keep the final decision inputs without audio, provider payloads or tag values."""
    candidate={key:option.get(key) for key in GATE_FIELDS}
    candidate['structured_version_exception']=bool(option.get('structured_version_exception'))
    candidate['filename_conflicts']=bool(option.get('filename_conflicts'))
    from .identification_policy import source_path_conflict
    source=dict(filename=dict(conflicts=source_path_conflict(option, data)),
                identifiers=dict(invalid=bool(data['identifiers']['invalid'])),
                disc_evidence={key:bool(data['disc_evidence'].get(key)) for key in ('incomplete','skipped')})
    reports=summary.get('editions',[])
    match=next((r for r in reports if r.get('release')==candidate['release_id']),None)
    editions=[]
    if match:
        editions.append({k:match.get(k) for k in REPORT_FIELDS})
        if 'distinct_separation' in match:
            editions[0]['distinct_separation'] = match['distinct_separation']
    if len(reports)>len(editions):
        editions.append({'release':'other','incomplete':True})
    facts=dict(version=GATE_VERSION,option=candidate,data=source,summary=dict(editions=editions,context_limited=bool(summary.get('context_limited')),
        incomplete=bool(summary.get('incomplete')),conflicts=bool(summary.get('conflicts'))))
    if option.get('best_match'):
        facts['best_match_selected'] = True
    return facts


def fixed_profiles():
    # Best match can change which candidate wins. The historical gate projection
    # retains one proposal and cannot reproduce a comparison between releases.
    from . import identification_policy as policy
    return {key:label for key,label in policy.CHOICES['IDENTIFY_PROFILE'].items() if key != 'best_match'}


def compare_profiles(config, facts):
    from . import identification_policy as policy
    inputs = profile_inputs(facts)
    if inputs is None or facts.get('best_match_selected'):
        return None
    try:
        return {label:policy.review_reason({**config,'IDENTIFY_PROFILE':key},**inputs)
                for key,label in fixed_profiles().items()}
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def recent_profiles():
    from .configuration import effective
    config=effective()
    totals={label:[0,0,0,0] for label in fixed_profiles().values()}
    for facts,route in IdentificationOutcome.objects.order_by('-created_at','job').values_list('gates','route')[:500]:
        comparisons = compare_profiles(config,facts)
        if comparisons is None:
            for counts in totals.values():
                counts[3] += 1
            continue
        for label,reason in comparisons.items():
            counts=totals[label]
            counts[0]+=1
            counts[1]+=int(not reason and route=='Review')
            counts[2]+=int(bool(reason) and route!='Review')
    return totals


def preview(before, after):
    from . import identification_policy as policy
    if 'best_match' in (before['IDENTIFY_PROFILE'], after['IDENTIFY_PROFILE']):
        return {'best_match': True, 'enabling': after['IDENTIFY_PROFILE'] == 'best_match'}
    counts=Counter(total=0,measured=0,passed=0,additional=0,held=0,unavailable=0)
    sample=IdentificationOutcome.objects.order_by('-created_at','job').values_list('gates','route')[:500]
    for facts,route in sample:
        counts['total']+=1
        inputs = profile_inputs(facts)
        if inputs is None or facts.get('best_match_selected'):
            counts['unavailable'] += 1
            continue
        try:
            old=policy.review_reason(before,**inputs)
            new=policy.review_reason(after,**inputs)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            counts['unavailable'] += 1
            continue
        counts['measured']+=1
        counts['passed']+=int(not new)
        counts['additional']+=int(bool(old) and not new and route=='Review')
        counts['held']+=int(not old and bool(new))
    return dict(counts)


def focus(options,summary,reason):
    if summary.get('temporary_provider'):
        return 'A provider was unavailable. Reconsider when it recovers.'
    if summary.get('supported_recording'):
        return 'Recording supported. Compare the edition and track position before approval.'
    if not options:
        return 'No usable placement found. Search by recording or compare a local edition.'
    if summary.get('conflicts'):
        return 'Inspect the conflicting source claims before choosing an edition.'
    supported=[v for v in options if v.get('assessment',{}).get('recording')=='supported']
    recordings={v.get('recording_id') or v.get('evidence_recording_id') for v in supported}
    if len(recordings)==1 and None not in recordings:
        if len({v.get('release_id') or v.get('edition_uuid') for v in supported})>1:
            return 'One supported recording appears on several editions. Compare release date, country and disc.'
        if len(supported)>1:
            return 'Compare track positions and neighboring recordings on the proposed edition.'
    return reason


def context_guidance(tags):
    notes = []
    versions = [matching.normalize(v) for v in tags.get('edition_version', []) if v]
    for title in tags.get('title', []):
        versions.extend(matching.versions(title))
    words = set(' '.join(versions).split())
    if tags.get('remixer') or words & {'mix', 'remix'}:
        notes.append('Compare the remixer, named mix, edit and duration. A fingerprint can match more than one version.')
    if 'live' in words or tags.get('venue'):
        notes.append('For a live recording, compare venue, performance date and arrangement.')
    if words & {'remaster', 'remastered'}:
        notes.append('Check the mastering edition separately from the original release year.')
    if (any(matching.normalize(v) in ('1', 'true', 'yes') for v in tags.get('compilation', []))
            or any(matching.discovery_text(v) in ('various artists', 'various', 'va')
                   for v in tags.get('albumartist', []))):
        notes.append('For a compilation, confirm the release and track position independently of the recording.')
    if (tags.get('movement') or tags.get('conductor') or tags.get('orchestra')
            or any(matching.normalize(v) == 'classical' for v in tags.get('genre', []))):
        notes.append('Compare the work, movement, performers and conductor where available.')
    return notes


def special(data):
    tags=data['tags']
    notes=context_guidance(tags)
    if any(v.strip().lower() in ('explicit','clean','instrumental','karaoke')
           for v in tags.get('edition_version',[])):
        notes.append('A specific version is tagged. Check that the candidate uses the same edit.')
    if any('mix' in matching.normalize(v).split() for v in tags.get('album',[])) and data.get('sections',{}).get('partial'):
        notes.append('Possible continuous mix. Compare the start and end before choosing a separate recording.')
    if tags.get('discsubtitle'):
        notes.append('Disc subtitle available. Check the disc within this set.')
    if any(c.get('image') for c in data['disc_evidence']['claims']):
        notes.append('A CUE sheet describes multiple tracks in one file. Do not assign the whole image to one track.')
    if data.get('sections',{}).get('partial'):
        notes.append('Only part of the audio agrees. Check for a shortened edit, mixed track or different boundaries.')
    return notes

