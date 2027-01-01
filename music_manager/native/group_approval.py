"""Release Desk. Only an explicit, signed set of placements can be committed."""
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import groupby
import json
from urllib.parse import urlencode
from uuid import UUID

from django.core import signing
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.fields.json import KT
from django.http import HttpResponseForbidden, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from . import acoustid, identity, review_comparison, reviews
from .configuration import effective
from .pagination import page as keyset_page
from .library_browse import library_page, page_size
from .models import (Control, Event, Job, Location, MaintenanceEvent, ProviderCache, Review,
                     ReviewCandidate, ReviewDecision)

LIMIT = 25


class Changed(Exception):
    """The requested selection no longer matches what the operator saw."""


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def salt(request, release, stage):
    return f'group.{stage}.{release}.{request.user.pk}.{request.session.session_key}'


def context(request, release):
    inbox = request.GET.get('inbox', '') if reviews.inbox_query(request) else ''
    params = {'inbox': inbox} if inbox else {}
    try:
        origin = str(UUID(request.GET.get('origin', '')[:64]))
    except ValueError:
        origin = ''
    if request.method in ('GET', 'HEAD') and 'origin' not in request.GET:
        # Older release-only bookmarks have an unambiguous origin with one review.
        ids = list(ReviewCandidate.objects.filter(
            review__state='pending', evidence__release_id=release
        ).order_by().values_list('review_id', flat=True).distinct()[:2])
        if len(ids) == 1:
            origin = str(ids[0])
    if origin:
        params['origin'] = origin
    query = '?' + urlencode(params) if params else ''
    return dict(section='reviews', release_id=release, inbox=inbox, origin=origin,
                inbox_url=reviews.inbox_url(request, recount=True),
                directory_url=reverse('review-group', args=[release]) + query,
                action_url=reverse('approve-review-group', args=[release]) + query)


def paused(control):
    if control.review_sweeping:
        return 'Checking pending sources. Reload when the scan finishes.'
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
        return 'Database restore pending or running. Reopen Reviews after restore.'
    return ''


def position_map(matches, filters, selected, revision):
    # Count files, even when several providers or searches repeat a suggestion.
    # Text extraction also excludes JSON null. Keep historical counts for
    # navigation, reserving overlap notices for bound, active suggestions.
    matches = matches.alias(bound_key=KT('evidence__review_binding'),
                            manifest=KT('evidence__manifest_key'))
    bound = Q(bound_key__gt='',manifest__gt='',review__job__state='review')
    if revision:
        bound &= Q(manifest=revision)
    groups = matches.annotate(d=KT('evidence__disc'), t=KT('evidence__position')).values(
        'd', 't').annotate(files=Count('review_id', distinct=True),
                          current=Count('review_id', distinct=True, filter=bound)).order_by()
    counts = {}
    current = {}
    for group in groups:
        key = position({'disc': group['d'], 'position': group['t']})
        if key:
            counts[key] = group['files']
            current[key] = group['current']
    discs = defaultdict(list)
    for (disc, track), count in sorted(counts.items()):
        slot = f'{disc}-{track}'
        url = '?' + urlencode(dict(filters, slot=slot)) + '#directory'
        discs[disc].append(dict(track=track, count=count, url=url, slot=slot,
                                active=selected == slot))
    return dict(discs), current


def location_state(loc):
    if loc:
        return [loc.pk, loc.root, loc.role, loc.relative_path, loc.asset_id,
                loc.present, loc.generation, loc.signature, loc.track_id]


def position(evidence):
    try:
        raw = str(evidence['disc']), str(evidence['position'])
        if not all(n.isascii() and n.isdigit() and not n.startswith('0') for n in raw):
            return None
        disc, track = map(int, raw)
        if disc > 0 and track > 0:
            return disc, track
    except (ValueError, TypeError, KeyError, OverflowError):
        pass


def complete(evidence):
    if 'local_track_id' in evidence or not position(evidence):
        return False
    try:
        return all(UUID(str(evidence[key])).int for key in ('track_id', 'recording_id'))
    except (KeyError, ValueError):
        return False


def tracklist(config, release):
    """Read only a validated, unexpired release. Never reconstruct it from suggestions."""
    try:
        manifest = identity.release_detail(config, release, cache_only=True)
    except (ValueError, OSError):
        return {}, None
    if not manifest:
        return {}, None
    slots = {f"{m['position']}-{t['position']}": (t['id'], t['recording']['id'])
             for m in sorted(manifest['media'], key=lambda m: m['position'])
             for t in sorted(m['tracks'], key=lambda t: t['position'])}
    return slots, identity.manifest_key(manifest)


def preload_group_evidence(rows):
    """Read just the saved policy and acoustic observations for this page."""
    from types import SimpleNamespace
    from .diagnostics import review_inputs
    from .models import Evidence

    def valid(pk):
        return type(pk) is int and 0<pk<2**63

    def load(query, *, extra=False):
        prefix='payload__extra__' if extra else 'payload__'
        context=prefix+'album_context__'
        group_keys=('acoustic_enabled','acoustic_minimum','acoustic_status','replay_policy')
        # Avoid fetching large local match lists, graphs or provider comparisons.
        metadata=('review','attempt','keys','base','local','album_from_local','policy') if extra else ()
        fields=['payload__'+k for k in metadata]
        projected=query.annotate(has_context=Q(**{prefix+'has_key':'album_context'}),
                                 has_audio=Q(**{prefix+'has_key':'acoustid'}))
        for entry in projected.values('pk','job_id','kind','has_context','has_audio',
                                      *fields,prefix+'acoustid',*(context+k for k in group_keys)):
            subset={}
            if entry['has_audio']:
                subset['acoustid']=entry[prefix+'acoustid']
            if entry['has_context']:
                subset['album_context']={k:entry[context+k] for k in group_keys if entry[context+k] is not None}
            if extra:
                data={k:entry['payload__'+k] for k in metadata}
                keys=data['keys']
                if not isinstance(keys,list) or not all(isinstance(k,str) for k in keys):
                    continue
                data['keys']=[k for k in keys if k in ('acoustid','album_context')]
                data['extra']=subset
            else:
                data=subset
            saved[entry['pk']]=SimpleNamespace(job_id=entry['job_id'],kind=entry['kind'],payload=data)

    saved={}
    references=[(r.diagnostic or {}).get('review_evidence') for r in rows]
    ids={ref['record'] for ref in references if isinstance(ref,dict) and valid(ref.get('record'))}
    load(Evidence.objects.filter(kind='review_analysis',pk__in=ids),extra=True)
    ids={record.payload[key] for record in saved.values() for key in ('base','local')
         if valid(record.payload.get(key))}
    load(Evidence.objects.filter(kind__in=['audio_analysis_v2','local_identity'],pk__in=ids))
    for row in rows:
        analysis,_,policy,_=review_inputs(row,preloaded=saved)
        summary,result=acoustid.saved_summary(analysis,policy)
        row.acoustic_summary=summary
        row.acoustic_unknown=not summary['policy_known'] and summary['enabled'] is not False
        row.qualifying_recordings=frozenset(result['hits'])


def eligible(candidate,row,config,revision):
    """Approval eligibility never depends on display ranking or acoustic support."""
    evidence=candidate.evidence
    return bool(not row.block and isinstance(evidence,dict) and complete(evidence)
                and isinstance(evidence.get('manifest_key'),str) and evidence['manifest_key']
                and (not revision or evidence['manifest_key']==revision)
                and identity.review_bound(config,row.job.result.get('analysis') or {},evidence))


def placement(candidate):
    ev=candidate.evidence
    return (ev.get('release_id'),ev.get('manifest_key'),position(ev),
            ev.get('track_id'),ev.get('recording_id'))


def decorate(candidate,row,roster,config,revision,*,counts=None,details=True):
    """Display only. Explicit searches can have run with different acoustic settings."""
    if not hasattr(row,'acoustic_summary'):
        preload_group_evidence([row])
    ev=candidate.evidence
    if details:
        candidate.allowed=eligible(candidate,row,config,revision)
    coord=position(ev)
    candidate.coord=f'{coord[0]}-{coord[1]}' if coord else ''
    candidate.shared=bool(candidate.allowed and counts and counts.get(coord,0)>1)
    hits=row.qualifying_recordings
    mid=ev.get('recording_id')
    candidate.acoustic_conflict=bool(hits and (len(hits)>1 or mid not in hits))
    candidate.roster_conflict=bool(roster and roster.get(candidate.coord)!=(ev.get('track_id'),mid))
    # A recorded lookup flag is historical. Derive competition once, from
    # the pinned attempt. Leave all original evidence intact for inspection.
    try:
        if ev.get('recording_conflict'):
            candidate.evidence={**ev,'recording_conflict':False}
        review_comparison.explain(candidate,row.job.result.get('analysis') or {},
                                  row.acoustic_summary['scores'],details=details)
    finally:
        candidate.evidence=ev
    extra=[]
    if ev.get('slot_check') in ('contested','incompatible'):
        extra.append('Competing position')
    if ev.get('placement_conflict') or ev.get('explicit_recording_conflict'):
        extra.append('Placement identifiers')
    if ev.get('identifier_disagreement') and not ev.get('code_conflict'):
        extra.append('Conflicting identifier evidence')
    candidate.conflicts.extend(extra)
    candidate.extra_checks.extend(extra)
    candidate.warning=bool(candidate.conflicts or candidate.unverified_fields or ev.get('filename_conflicts')
                           or candidate.acoustic_conflict or candidate.roster_conflict)
    fields=set(ev.get('matched_fields') or ())
    timed=type(candidate.delta) in (int,float) and 0<=candidate.delta<=2000
    candidate.support=(4*int('tracknumber' in fields)+2*int('discnumber' in fields)
                       +4*int('title' in fields)+2*int('artist' in fields)
                       +5*int(bool(ev.get('placement_match')))+3*int(bool(ev.get('recording_match')))
                       +3*int(len(hits)==1 and mid in hits)+2*int(timed)
                       -len(candidate.conflicts)-len(candidate.unverified_fields)-len(ev.get('filename_conflicts') or ())
                       -4*int(candidate.acoustic_conflict or candidate.roster_conflict))
    required={'title','artist','discnumber','tracknumber'}
    agreements={label for label,_,_,status in candidate.comparison if status in ('Matches','Equivalent credit')}
    text=ev.get('text') or {}
    candidate.strong=bool(candidate.allowed and roster and revision and not candidate.warning
        and (text.get('discnumber'),text.get('tracknumber'))==(str(coord[0]),str(coord[1]))
        and timed and required<=fields and all(review_comparison.FIELDS[k] in agreements for k in required)
        and not (row.acoustic_unknown and row.acoustic_summary['scores']))
    return candidate


def material(candidate):
    """Compare claims and contradictions, excluding search method, rank and worker gates."""
    ev=candidate.evidence
    return (ev.get('text'),candidate.delta,ev.get('release_track_delta_ms'),ev.get('provider_recording_delta_ms'),
            frozenset(ev.get('matched_fields') or ()),frozenset(review_comparison.warning_labels(candidate)),
            ev.get('identifiers') or {},ev.get('identifier_values') or {},
            bool(ev.get('recording_match')),bool(ev.get('placement_match')),candidate.strong)


def recommend(row,candidates,roster,config,revision,*,counts=None):
    """Stream comparisons in placement order, retaining only the leading record and tie state."""
    if not hasattr(row,'acoustic_summary'):
        preload_group_evidence([row])
    row.record_count=row.allowed_count=row.placement_count=0
    row.shared=row.warning=row.conflicting_evidence=False
    row.concerns=[]
    row.suggestion=None
    best=None
    previous_slot=None
    competing_slot=False
    strong=0
    tied=False
    for _,records in groupby(candidates,key=placement):
        leader=reference=None
        conflict=False
        for candidate in records:
            row.record_count+=1
            candidate.allowed=eligible(candidate,row,config,revision)
            if not candidate.allowed:
                continue
            row.allowed_count+=1
            decorate(candidate,row,roster,config,revision,counts=counts,details=False)
            row.warning |= candidate.warning
            row.shared |= candidate.shared
            if leader is not None and not conflict:
                if reference is None:
                    reference=material(leader)
                conflict=reference!=material(candidate)
            if leader is None or (candidate.support,-candidate.pk)>(leader.support,-leader.pk):
                leader=candidate
        if not leader:
            continue
        row.placement_count+=1
        row.conflicting_evidence |= conflict
        strong+=int(leader.strong and not conflict)
        if not best or leader.support>best.support:
            best=leader
            competing_slot=previous_slot==leader.coord
            tied=False
        else:
            competing_slot |= best.coord==leader.coord
            if leader.support==best.support:
                tied=True
        previous_slot=leader.coord
    row.multiple=row.placement_count>1
    if best and best.support>0 and not tied:
        row.suggestion=best
        row.warning=best.warning
        row.concerns=list(best.conflicts)
        row.concerns.extend('Unverified · '+name for name in best.unverified_fields)
        if best.evidence.get('filename_conflicts'):
            row.concerns.append('Filename')
        if best.acoustic_conflict:
            row.concerns.append('AcoustID recording')
        if best.roster_conflict:
            row.concerns.append('Release tracklist')
        if competing_slot:
            row.warning=True
            row.concerns.append('Competing placements at this position')
    if row.conflicting_evidence:
        row.warning=True
        row.concerns.append('Comparisons for the same placement disagree')
    row.strong=bool(row.suggestion and row.suggestion.strong and strong==1 and not row.warning)


def candidate_versions(rows):
    # Every append takes the review lock. One indexed lookup covers all
    # releases and options for the review without scanning the history.
    latest = ReviewCandidate.objects.filter(review_id=OuterRef('pk')).order_by('-pk')
    cases = Review.objects.filter(pk__in=[r.pk for r in rows]).annotate(
        last_candidate=Subquery(latest.values('pk')[:1]))
    return {pk:last or 0 for pk,last in cases.values_list('pk','last_candidate')}


def case_state(row, versions, revision):
    job = row.job
    loc = job.location
    row.block = ''
    unavailable = (not loc or not loc.present or loc.generation != job.generation
                   or loc.signature != job.signature)
    if job.state != 'review' or job.step != 'identity_review' or row.state != 'pending':
        row.block = 'This file is no longer awaiting identification. Reload Reviews.'
    elif job.result.get('manual_return'):
        row.block = 'Confirm the returned placement individually in Reviews.'
    elif unavailable and (job.kind == 'adopt' or
                          not (row.held_location and row.held_location.present or job.result.get('track_id'))):
        row.block = 'Source changed or unavailable. Open Review Audio.'
    row.stamp = digest([reviews.version(row, job), row.state, row.reason,
                        job.kind, job.step, job.state, job.signature, job.generation,
                        job.result, location_state(loc), location_state(row.held_location),
                        versions.get(row.pk), revision])


def describe_row(row):
    loc = row.job.location
    row.folder, _, row.filename = (loc.relative_path if loc else '').rpartition('/')
    row.filename = row.filename or str(row.pk)
    analysis = row.job.result.get('analysis') or {}
    tags = review_comparison.visible_tags(analysis)
    row.source = {k: identity.first(tags, k) for k in ('artist', 'title', 'discnumber', 'tracknumber')}
    row.technical = analysis.get('technical') or {}
    # Stale evidence alone does not prevent a fresh staff lookup.
    row.can_search = not row.block and bool(analysis)


def prepare(request, rows, release, config, revision, filters, *, counts, roster):
    versions = candidate_versions(rows)
    option_signer = signing.Signer(salt=salt(request,release,'options'))
    settings_stamp = digest(config)
    preload_group_evidence(rows)
    order = ['evidence__'+k for k in (
        'release_id','disc','position','manifest_key','track_id','recording_id')]
    candidates = ReviewCandidate.objects.filter(
        review_id__in=[r.pk for r in rows], evidence__release_id=release)
    stream = candidates.order_by('review_id',*order,'pk').iterator(chunk_size=32)
    # Keep just one placement comparison and a brief sample per case in memory.
    # Repeated searches remain available individually on the evidence pages.
    groups = groupby(stream, key=lambda c:c.review_id)
    group_id, records = next(groups,(None,()))
    for row in sorted(rows,key=lambda r:r.pk):
        case_state(row, versions, revision)
        describe_row(row)
        sample = []
        first = None
        pinned = None
        def brief():
            nonlocal first,pinned
            for candidate in records:
                if first is None:
                    first = candidate
                yield candidate
                if (candidate.allowed and len(sample)<3 and
                        all(placement(candidate)!=placement(c) for c in sample)):
                    sample.append(candidate)
                if (filters.get('slot') and getattr(candidate,'coord',None)==filters['slot']
                        and (pinned is None or candidate.support>pinned.support)):
                    pinned = candidate
        recommend(row, brief() if group_id==row.pk else (), roster, config, revision, counts=counts)
        if group_id==row.pk:
            group_id, records = next(groups,(None,()))
        if not row.block and not row.allowed_count:
            row.block = 'Search for this release again in Review Audio to confirm the current tracklist.'
        params = QueryDict(urlencode(dict(filters, options=str(row.pk))), mutable=True)
        for key in ('cursor','siblings_cursor'):
            if request.GET.get(key):
                params[key] = request.GET[key][:4096]
        row.expanded = request.GET.get('options') == str(row.pk)
        if row.expanded:
            params['options_cursor'] = request.GET.get('options_cursor','')[:4096]
            row.option_page = keyset_page(candidates.filter(review_id=row.pk),request,('-pk',),
                size=12,param='options_cursor',query_params=params)
            sample = list(row.option_page)
        elif not sample and first:
            sample = [first]
        if pinned and pinned not in sample:
            sample.insert(0,pinned)
        # Always expose the suggestion, including on subsequent evidence pages.
        if row.suggestion and row.suggestion not in sample:
            sample.insert(0,row.suggestion)
        row.options = sample
        if not row.expanded and row.record_count>len(sample):
            row.more_options = '?' + params.urlencode()
        for candidate in row.options:
            decorate(candidate,row,roster,config,revision,counts=counts)
        row.tracks = sorted((c for c in row.options if c.allowed),
                            key=lambda c:(position(c.evidence),c.pk))
        row.option_stamp = option_signer.signature(row.stamp+settings_stamp)


def folder_scope(release, origin):
    # Resolve the original location from a review with this release on record.
    # Keep it available after that review is approved. Never accept a path from GET.
    sources = ReviewCandidate.objects.filter(
        review_id=origin, evidence__release_id=release).values('review__job__location_id')
    loc = Location.objects.filter(pk__in=sources).only('relative_path', 'role', 'root', 'generation', 'signature').first()
    if not loc or not loc.relative_path:
        raise Changed
    folder, slash, _ = loc.relative_path.rpartition('/')
    prefix = folder + slash
    # Exclude every release match, including other pages and filtered-out rows.
    cases = reviews.folder_cases(loc, prefix).filter(~Exists(
        ReviewCandidate.objects.filter(review_id=OuterRef('pk'), evidence__release_id=release)))
    return loc, prefix, cases


def folder_context(request, release, origin, filters):
    from .group_folder import invitation
    try:
        loc, prefix, cases = folder_scope(release, origin)
    except Changed:
        return {'folder_unavailable': True}
    params = QueryDict(urlencode(filters), mutable=True)
    for key in ('cursor', 'siblings_cursor'):
        params[key] = request.GET.get(key, '')[:4096]
    page = keyset_page(cases, request, ('-created_at', 'pk'), size=25,
                       param='siblings_cursor', query_params=params)
    for case in page:
        case['filename'] = case['job__location__relative_path'][len(prefix):]
    token = invitation(request, release, origin, loc, prefix, cases, page) if request.user.is_staff else ''
    return dict(source_folder=prefix[:-1] or 'Top level', siblings=page, folder_token=token)


def directory(request, release):
    ctx = context(request, release)
    blocked = paused(Control.objects.get(pk=1))
    q = request.GET.get('q', '').replace('\x00', '').strip()[:300]
    size = page_size(request.GET) if 'size' in request.GET else 25
    filters = dict(q=q, size=size, inbox=ctx['inbox'])
    if ctx['origin']:
        filters['origin'] = ctx['origin']
    matches = ReviewCandidate.objects.filter(review__state='pending', evidence__release_id=release)
    if q:
        matches = matches.filter(review__job__location__relative_path__icontains=q)
    parts = request.GET.get('slot', '').split('-')
    selected = position(dict(zip(('disc', 'position'), parts))) if len(parts) == 2 else None
    slot = f'{selected[0]}-{selected[1]}' if selected else ''
    ctx.update(clear_slot='?' + urlencode(filters) + '#directory', slot=slot)
    config = effective()
    roster, revision = tracklist(config, release)
    fragment = request.headers.get('X-Group-Options') == '1'
    discs, counts = position_map(matches, filters, slot, revision)
    if selected:
        matches = matches.annotate(d=KT('evidence__disc'), t=KT('evidence__position')).filter(
            d=parts[0], t=parts[1])
        filters['slot'] = slot
    qs = Review.objects.filter(state='pending', pk__in=matches.values('review_id')).select_related(
        'job__location', 'held_location')
    if fragment:
        try:
            selected_id = UUID(request.GET.get('options','')[:64])
        except ValueError:
            return reviews.conflict('Reload Group Approval to see current evidence.')
        row = qs.filter(pk=selected_id).first()
        if not row or blocked:
            return reviews.conflict('Reload Group Approval to see current evidence.')
        prepare(request,[row],release,config,revision,filters,counts=counts,roster=roster)
        ctx.update(row=row,token=request.user.is_staff and not row.block)
        return render(request,'native/group_options.html',ctx)
    ctx.update(library_page(request, qs, ('-created_at', 'pk'), filters))
    rows = list(ctx['page'])
    if ctx['origin'] and not blocked:
        ctx.update(folder_context(request, release, ctx['origin'], filters))
    prepare(request,rows,release,config,revision,filters,counts=counts,roster=roster)
    ctx.update(roster=roster, strong_count=sum(r.strong for r in rows))
    first = next((c for row in rows for c in row.options), None)
    if not first:
        first = ReviewCandidate.objects.filter(
            review__state='pending', evidence__release_id=release).first()
        if first:
            review_comparison.explain(first, {}, {})
    eligible = {str(r.pk):r.stamp for r in rows if r.allowed_count and not r.block}
    token = ''
    if request.user.is_staff and not blocked and eligible:
        token = signing.dumps([digest(config), eligible],
                              salt=salt(request, release, 'page'), compress=True)
    added = request.session.get('folder_added')
    if added and added[:2] == [release, ctx['origin']]:
        ctx['added'] = request.session.pop('folder_added')[2]
    notice = request.session.get('group_result')
    approved = 0
    if notice and notice[0] == release and not q and not slot:
        approved = request.session.pop('group_result')[1]
    ctx.update(rows=rows, q=q, blocked=blocked, token=token, discs=discs,
               album=first.visible_text if first else None, approved=approved,
               multiple=sum(r.multiple for r in rows), warnings=sum(r.warning for r in rows))
    return render(request, 'native/review_group.html', ctx)


def selection(request, release, config, revision):
    post = request.POST
    final = 'ticket' in post
    key = 'ticket' if final else 'page_token'
    if len(post.getlist(key)) != 1 or (final and 'page_token' in post):
        raise Changed
    signature, payload = signing.loads(
        post[key], salt=salt(request, release, 'confirm' if final else 'page'),
        max_age=900 if final else 1800)
    if signature != digest(config):
        raise Changed
    if final:
        if any(k.startswith('candidate_') for k in post):
            raise Changed
        if not isinstance(payload, list) or len(payload) != 2:
            raise Changed
        choices, snapshot = payload
        if snapshot != revision:
            raise Changed
        return choices, True
    choices = {}
    for field in post:
        if not field.startswith('candidate_'):
            continue
        rid = field[10:]
        if len(post.getlist(field)) != 1:
            raise Changed
        value = post[field]
        if value:
            if rid not in payload or len(choices) >= LIMIT:
                raise Changed
            choices[rid] = [value, payload[rid]]
    return choices, False


def pending_rows(choices, *, lock=False):
    if not 1 <= len(choices) <= LIMIT:
        raise Changed
    qs = Review.objects.filter(pk__in=choices, state='pending')
    if lock:
        expected = dict(qs.values_list('id', 'job_id'))
        jobs = list(Job.objects.select_for_update().filter(pk__in=expected.values()).order_by('pk'))
        locked = list(qs.select_for_update().order_by('pk'))
        if any(expected.get(r.pk) != r.job_id for r in locked) or len(jobs) != len(choices):
            raise Changed
        locations = {j.location_id for j in jobs} | {r.held_location_id for r in locked}
        list(Location.objects.select_for_update().filter(pk__in=locations).order_by('pk'))
    rows = list(qs.select_related('job__location', 'held_location').order_by('pk'))
    if len(rows) != len(choices) or len({r.job_id for r in rows}) != len(rows):
        raise Changed
    return rows


def resolve(release, choices, config, revision, *, lock=False, preview=False, roster=None):
    from .diagnostics import RANK_LABELS
    rows = pending_rows(choices, lock=lock)
    versions = candidate_versions(rows)
    if preview:
        preload_group_evidence(rows)
    ids = [review_comparison.candidate_id(item[0]) for item in choices.values()]
    if None in ids or len(set(ids)) != len(rows):
        raise Changed
    selected = ReviewCandidate.objects.filter(pk__in=ids,review_id__in=choices,
                                               evidence__release_id=release).order_by('pk')
    if lock:
        selected = selected.select_for_update()
    by_case = {c.review_id:c for c in selected}
    if lock:
        identity.lock_key('native-catalog-identity')
    if not identity.provider_tracks_current([c.evidence for c in by_case.values()]):
        raise Changed
    for row in rows:
        case_state(row,versions,revision)
        item = choices[str(row.pk)]
        candidate = by_case.get(row.pk)
        if (not candidate or str(candidate.pk)!=item[0] or row.stamp!=item[1]
                or not eligible(candidate,row,config,revision)):
            raise Changed
        row.chosen = candidate
        exact = digest([candidate.pk,candidate.score,candidate.evidence])
        if preview:
            # Compare against the same distinct original placements as a
            # single approval. Stream the narrow evidence outside Control,
            # only for the selected cases. The ticket signs the rank with
            # this observation and the case's append-only candidate revision.
            rank = reviews.original_rank(row,candidate.evidence)
            item.extend([exact,rank])
            row.rank_label = RANK_LABELS[rank]
            describe_row(row)
            decorate(candidate,row,roster,config,revision)
        elif len(item)!=4 or item[2]!=exact or item[3] not in RANK_LABELS:
            raise Changed
        row.original_rank = item[3]
    # Even without a cached roster, a batch must describe one release revision.
    if len({row.chosen.evidence['manifest_key'] for row in rows}) != 1:
        raise Changed
    return rows


def save(request, release, rows):
    for row in rows:
        job = row.job
        ReviewDecision.objects.create(review=row, actor=request.user, decision={
            'action': 'approve', 'candidate': row.chosen.evidence, 'candidate_id':row.chosen.pk,
            'group_release': release, 'original_rank':row.original_rank})
        row.state = 'approved'
        row.save(update_fields=['state', 'updated_at'])
        job.state = 'queued'
        job.finished_at = None
        job.retry_baseline = job.attempts
        job.step = 'review_retry'
        job.available_at = timezone.now()
        job.save(update_fields=['state', 'finished_at', 'retry_baseline', 'step',
                                'available_at', 'updated_at'])
        Event.objects.create(job=job, kind='review_decision', message='Explicit grouped approval',
                             data={'actor': request.user.pk, 'release': release})


def approve(request, release):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    ctx = context(request, release)
    if 'load_roster' in request.POST:
        if not paused(Control.objects.get(pk=1)):
            try:
                if identity.release_detail(effective(), release):
                    return redirect(ctx['directory_url'])
            except (OSError, ValueError):
                pass
        return render(request, 'native/group_folder.html', dict(ctx, saved=0, lookup=True,
                      problem='Tracklist unavailable. Check provider status and maintenance before retrying.'), status=409)
    if 'folder_token' in request.POST or 'folder_ticket' in request.POST:
        from .group_folder import add
        return add(request, release, ctx)
    template = 'native/review_group_confirm.html'
    try:
        if paused(Control.objects.get(pk=1)):
            raise Changed
        config = effective()
        roster, revision = tracklist(config, release)
        choices, final = selection(request, release, config, revision)
        rows = resolve(release, choices, config, revision, preview=not final, roster=roster)
        if not final:
            counts = Counter(r.chosen.coord for r in rows)
            for row in rows:
                row.copies = counts[row.chosen.coord]
            covered = {r.chosen.coord for r in rows if not r.chosen.roster_conflict}
            ctx.update(rows=rows, roster=roster, covered=len(covered),
                       missing=[slot for slot in roster if slot not in covered],
                       ticket=signing.dumps(
                [digest(config), [choices, revision]], salt=salt(request, release, 'confirm'), compress=True))
            return render(request, template, ctx)
        # Certify the validated manifest outside the write transaction. Under
        # Control only the small cache revision and selected evidence are read.
        certificates = identity.release_certificates(config,{release:revision}) if revision else {}
        if revision and not certificates:
            raise Changed
        cache_key = identity.providers.request_key(config,'release/'+release,identity.RELEASE_PARAMS)[2]
        # Audio reads stay outside the write transaction.
        try:
            current = reviews.sources_current(rows, config)
        except Location.DoesNotExist:
            current = False
        with transaction.atomic():
            control = Control.objects.select_for_update().get(pk=1)
            if paused(control) or not reviews.staff_current(request.user,config):
                raise Changed
            rows = resolve(release, choices, config, revision, lock=True, roster=roster)
            from .provider_frontier import current_certificates
            if revision:
                if not current_certificates(certificates,lock=True):
                    raise Changed
            elif ProviderCache.objects.select_for_update().filter(
                    pk=cache_key,provider='musicbrainz',expires_at__gt=timezone.now()).exists():
                raise Changed
            if not reviews.sources_locked(rows,current):
                return reviews.missing(config,request)
            # A slow source read must not extend confirmation validity.
            selection(request, release, config, revision)
            save(request, release, rows)
    except (signing.BadSignature, Changed):
        return render(request, template, dict(ctx, stale=True), status=409)
    request.session['group_result'] = [release, len(rows)]
    return redirect(ctx['directory_url'] + ('&' if '?' in ctx['directory_url'] else '?') + 'recount=1')
