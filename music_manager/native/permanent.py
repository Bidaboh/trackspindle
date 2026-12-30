"""Permanent library findings and single-path, read-only media reconciliation."""
import hashlib
import logging
import os
import stat
import uuid
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from . import discovery, incremental, queue, retention
from .configuration import ROLES, effective
from .models import AudioAsset, Control, Job, Location, MaintenanceEvent, PermanentChange, Review
from .library_browse import library_page, page_size
from .playback_views import catalog_preview_offers
from .models import Statistics

ACTIVE = ('queued','running')
KINDS = {'changed':'Observation changed', 'content_changed':'File bytes changed',
         'returned':'File returned', 'missing':'Missing', 'unsafe':'Unsafe or non-file path',
         'managed_excluded':'Discovery skipped a managed path. Ownership was preserved.',
         'excluded':'Excluded by settings', 'root_changed':'Previous directory'}
FILTERS = {'unresolved':'Unresolved', 'attention':'Needs attention', 'missing':'Missing',
           'absent':'All unavailable', 'all':'All current directories',
           'previous':'Previous directories', 'exclusions':'Exclusion warnings', 'history':'Change history'}


def configured(config):
    predicate=Q()
    for role in incremental.ROLES_TO_SCAN:
        predicate|=Q(role=role,root=config[ROLES[role]])
    return predicate


def latest_changes(ids):
    # One indexed, descending lookup per displayed location, instead of
    # sorting every historical observation for those locations.
    latest = PermanentChange.objects.filter(location_id=OuterRef('pk')).order_by('-pk')
    keys = Location.objects.filter(pk__in=ids).annotate(
        latest_id=Subquery(latest.values('pk')[:1])).values('latest_id')
    return {entry.location_id: entry for entry in PermanentChange.objects.filter(pk__in=Subquery(keys))}


def absence_label(loc, entry):
    if loc.present:
        return 'Recorded present'
    if (entry and entry.generation == loc.generation and entry.signature == loc.signature
            and entry.kind in ('missing', 'unsafe', 'excluded', 'root_changed')):
        return KINDS[entry.kind]
    return 'Unavailable — retired or reason not recorded'


def blocker(control, current=None):
    if not control.paused or Job.objects.filter(state='running').exists():
        return 'Pause and drain workers before requesting a file check.'
    if not control.adoption_scanned or control.adoption_error or control.review_sweeping:
        return 'Wait for the permanent scan and review sweep to finish.'
    if MaintenanceEvent.objects.filter(kind__in=['restore','source_check','operation_recovery','catalog_merge'],
            state__in=ACTIVE).exclude(pk=current).exists():
        return 'Another check or maintenance operation is active.'
    return ''


def operations_context(request, focus):
    control = Control.objects.get(pk=1)
    checks = MaintenanceEvent.objects.filter(kind='source_check').order_by('-pk')
    active_check = checks.filter(state__in=ACTIVE).first()
    newest_check = checks.first()
    last_check = newest_check
    if focus and (not newest_check or newest_check.details.get('location') != focus):
        # An ordinary navigation may locate the selected path's latest historical
        # check. Polls use only the already selected check and current operation;
        # do not repeatedly search an unbounded JSON history.
        last_check = None
        if request.GET.get('fragment') == 'operations':
            check_id = request.GET.get('check', '')
            if check_id.isdecimal() and len(check_id) <= 18:
                last_check = checks.filter(pk=int(check_id), details__location=focus).first()
            if active_check and active_check.details.get('location') == focus:
                last_check = active_check
        else:
            last_check = checks.filter(details__location=focus).first()
    scan = MaintenanceEvent.objects.filter(kind='permanent_reconcile').order_by('-pk').first()
    inventory = Statistics.objects.filter(pk='permanent_inventory').first() if not control.adoption_scanned else None
    staff = request.user.is_staff
    scan_blocked = ''
    if staff:
        if MaintenanceEvent.objects.filter(kind='restore', state__in=ACTIVE).exists():
            scan_blocked = 'Wait for the restore to finish.'
        elif active_check:
            scan_blocked = 'Wait for the individual file check to finish.'
        elif not control.paused or Job.objects.filter(state='running').exists():
            scan_blocked = 'Pause processing and wait for active jobs to finish.'
    operations_url = reverse('permanent') + '?fragment=operations' + ('&location=' + focus if focus else '')
    if focus and last_check:
        operations_url += '&check=' + str(last_check.pk)
    return {'control': control, 'inventory': inventory, 'online_scan': scan,
            'last_check': last_check, 'active_check': active_check, 'focus': focus,
            'blocked': blocker(control) if staff else '', 'scan_blocked': scan_blocked,
            'operations_url': operations_url}


@login_required
@require_safe
@never_cache
def findings(request):
    config=effective()
    mode=request.GET.get('view','unresolved')
    role=request.GET.get('role','')
    query=request.GET.get('q','').strip()
    if mode not in FILTERS or (role and role not in incremental.ROLES_TO_SCAN):
        return HttpResponse('Unknown permanent library filter',status=400)
    locations=Location.objects.filter(role__in=incremental.ROLES_TO_SCAN)
    if role:locations=locations.filter(role=role)
    if query:locations=locations.filter(relative_path__icontains=query)
    focus=request.GET.get('location')
    if focus:
        try:locations=locations.filter(pk=uuid.UUID(focus))
        except ValueError:return HttpResponse('Invalid location',status=400)
    focus = str(uuid.UUID(focus)) if focus else ''
    operations = operations_context(request, focus)
    if request.GET.get('fragment') == 'operations':
        return render(request, 'native/library_operations.html', operations)
    filters = {'view': mode, 'role': role, 'q': query, 'location': focus, 'size': page_size(request.GET)}
    history=PermanentChange.objects.filter(location__in=locations)
    if mode in ('history','exclusions'):
        if mode=='exclusions':history=history.filter(kind='managed_excluded')
        context=library_page(request, history.select_related('location').defer('location__observed_tags'), ('-pk',), filters)
        page=context['page']
        for item in page:
            item.label=KINDS.get(item.kind,item.kind)
            item.previous_root=item.location.root!=config[ROLES[item.location.role]]
    else:
        rows=(locations.exclude(configured(config)) if mode=='previous' else locations.filter(configured(config)))
        rows=rows.select_related('track').only(
            'id','role','root','relative_path','generation','signature','present','asset_id','managed','track__title','track__edition_id')
        if mode in ('unresolved','attention'):
            rows=rows.filter(present=True,track__isnull=True)
            if mode=='attention':
                underway=Job.objects.filter(location_id=OuterRef('pk'),generation=OuterRef('generation'),
                                            kind='adopt',state__in=ACTIVE)
                rows=rows.filter(~Exists(underway))
        elif mode in ('absent','missing'):
            rows=rows.filter(present=False)
            if mode=='missing':
                rows=rows.filter(Exists(PermanentChange.objects.filter(location_id=OuterRef('pk'),
                    generation=OuterRef('generation'),signature=OuterRef('signature'),kind='missing')))
        context=library_page(request, rows, ('role','pk'), filters)
        page=context['page']
        ids=[loc.pk for loc in page]
        jobs={job.location_id:job for job in Job.objects.filter(kind='adopt',location_id__in=ids,
              generation=F('location__generation')).only('id','location_id','state','step','blocking_adoption')}
        reviews=dict(Review.objects.filter(job_id__in=[job.pk for job in jobs.values()],
                     state='pending').values_list('job_id','pk'))
        latest=latest_changes(ids)
        preview_offers=catalog_preview_offers(page, config)
        patterns=discovery.exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
        for loc in page:
            loc.previous_root=loc.root!=config[ROLES[loc.role]]
            loc.exclusion_conflict=(loc.present and loc.managed and not loc.previous_root
                                    and discovery.excluded_path(loc.relative_path,patterns))
            loc.preview_available=loc.pk in preview_offers
            loc.adoption=jobs.get(loc.pk) if loc.present and not loc.previous_root else None
            if loc.adoption:loc.pending_review=reviews.get(loc.adoption.pk)
            item=latest.get(loc.pk)
            loc.availability=absence_label(loc,item)
            loc.last_change=item
            if item and (loc.present or item.generation==loc.generation):
                loc.change_label=KINDS.get(item.kind,item.kind)
                loc.change_time=item.created_at
    from urllib.parse import urlencode
    tabs = [{'key': key, 'title': title, 'url': '?' + urlencode({**filters, 'view': key})} for key, title in FILTERS.items()]
    context.update(operations, section='catalog', tabs=tabs, mode=mode, query=query, role=role,
                   roles=incremental.ROLES_TO_SCAN,
                   clear_focus_url='?' + urlencode({**filters, 'location': ''}))
    return render(request, 'native/permanent.html', context)


# Each evidence selector has an indexed equality predicate. The same path
# can appear under several selectors; these are not disjoint probabilities.
MATCH_KINDS = {
    'bytes': ('Exact recorded file bytes',
              'Both observations reference the same previously hashed asset. This does not distinguish a move from a copy, an existing hardlink or another placement.'),
    'pcm': ('Same recorded decoded audio',
            'The canonical decoded PCM key matches. Container, tags or precision can differ; this does not identify a move or prove lossless eligibility.'),
    'stat': ('Same recorded file observation',
             'The ordinary file observation signature matches (size, modification time and file identifiers). This is a weak clue, not a content digest.'),
    'portable': ('Same portable observation',
                 'The recorded portable signature matches without the device number. Repeated file identifiers, copies or changed content can mislead; this is a weak clue.'),
    'track': ('Same recorded track placement',
              'Both records refer to the same internal track placement. Different versions and normal publication derivatives can share this placement.'),
}
MATCH_STATES = {
    'all': 'All recorded paths',
    'present': 'Recorded present in current directories',
    'unavailable': 'Recorded unavailable in current directories',
    'previous': 'Previous directories',
}


def match_locations():
    return Location.objects.filter(role__in=incremental.ROLES_TO_SCAN).select_related('asset','track').only(
        'id','role','root','relative_path','generation','signature','portable_signature','present',
        'managed','stable_since','asset_id','asset__sha256','asset__pcm_sha256',
        'track_id','track__title','track__edition_id')


def match_queries(entry, asset, rows):
    """Build one lookup per available clue, without traversing historical pairs."""
    if asset and asset.sha256:
        yield 'bytes', rows.filter(asset_id=asset.pk), ('pk',)
    if asset and asset.pcm_sha256:
        # Match different file assets only. Identical file bytes have their
        # own stronger selector; asset_key lookup uses the indexed PCM key.
        yield 'pcm', rows.filter(asset__pcm_sha256=asset.pcm_sha256).exclude(asset_id=asset.pk), ('asset_id','pk')
    if entry.signature:
        yield 'stat', rows.filter(signature=entry.signature), ('pk',)
    if entry.portable_signature:
        yield 'portable', rows.filter(portable_signature=entry.portable_signature), ('pk',)
    if entry.previous_track:
        yield 'track', rows.filter(track_id=entry.previous_track), ('pk',)


def explain_row(loc, entry, asset, config, latest, protections):
    """Explain the current catalog record, not current on-disk presence."""
    loc.last_change = latest.get(loc.pk)
    loc.availability = absence_label(loc, loc.last_change)
    loc.previous_root = loc.root != config[ROLES[loc.role]]
    loc.protected_path = False
    loc.excluded_path = False
    if not loc.previous_root:
        loc.protected_path = incremental.is_protected(loc.relative_path, protections[loc.role])
        rel = Path(loc.relative_path)
        patterns = discovery.exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
        loc.excluded_path = (rel.is_absolute() or '..' in rel.parts or not rel.parts
                             or discovery.excluded_path(rel,patterns))
    loc.byte_match = bool(asset and asset.sha256 and loc.asset_id == asset.pk)
    loc.different_bytes = bool(asset and asset.sha256 and loc.asset_id and loc.asset.sha256
                               and loc.asset_id != asset.pk)
    loc.pcm_match = bool(asset and asset.pcm_sha256 and loc.asset_id
                         and loc.asset.pcm_sha256 == asset.pcm_sha256)
    loc.stat_match = bool(entry.signature and loc.signature == entry.signature)
    loc.portable_match = bool(entry.portable_signature and loc.portable_signature == entry.portable_signature)
    loc.track_match = bool(entry.previous_track and loc.track_id == entry.previous_track)
    loc.different_track = bool(entry.previous_track and loc.track_id and loc.track_id != entry.previous_track)


@login_required
@require_safe
@never_cache
def possible_moves(request, pk):
    config = effective()
    entry = get_object_or_404(PermanentChange.objects.filter(
        location__role__in=incremental.ROLES_TO_SCAN), pk=pk)
    source = get_object_or_404(match_locations(), pk=entry.location_id)
    asset = (AudioAsset.objects.filter(pk=entry.previous_asset).only('id','sha256','pcm_sha256').first()
             if entry.previous_asset else None)
    state = request.GET.get('state', 'all')
    kind = request.GET.get('match', '')
    if state not in MATCH_STATES or (kind and kind not in MATCH_KINDS):
        return HttpResponse('Unknown permanent match filter', status=400)
    rows = match_locations().exclude(pk=source.pk)
    if state == 'previous':
        rows = rows.exclude(configured(config))
    elif state in ('present', 'unavailable'):
        rows = rows.filter(configured(config), present=state=='present')
    queries = {}
    groups = []
    for key, matches, order in match_queries(entry, asset, rows):
        queries[key] = (matches, order)
        # Bounded existence/multiplicity probe, not a whole-set count.
        sample = list(matches.order_by().values_list('pk', flat=True)[:2])
        groups.append({'key': key, 'title': MATCH_KINDS[key][0], 'sample': len(sample)})
    if not kind and groups:
        # Freeze the chosen selector in the URL before issuing a signed
        # cursor. A newly adopted match must not silently change the group
        # on a later page of an initially implicit selector.
        selected = next((group['key'] for group in groups if group['sample']), groups[0]['key'])
        params = request.GET.copy()
        params['match'] = selected
        params.pop('cursor', None)
        return redirect(reverse('permanent-matches', args=[entry.pk]) + '?' + params.urlencode())
    if kind in queries:
        matches, order = queries[kind]
        context = library_page(request, matches, order, {'state': state, 'match': kind, 'size': page_size(request.GET)}, count=False)
    else:
        context = library_page(request, rows.none(), ('pk',), {'state': state, 'match': kind, 'size': page_size(request.GET)}, count=False)
    page = context['page']

    displayed = [source, *page]
    latest = latest_changes([loc.pk for loc in displayed])
    # Reuse the scanner's pending/conflict protection rules, once per
    # represented configured role. No path stat, hash, or provider request.
    protections = {role: incremental.protected(role, Path(config[ROLES[role]]))
                   for role in {loc.role for loc in displayed if loc.root == config[ROLES[loc.role]]}}
    for loc in displayed:
        explain_row(loc, entry, asset, config, latest, protections)

    from urllib.parse import urlencode
    for group in groups:
        group['url'] = '?' + urlencode({'state': state, 'match': group['key'], 'size': page_size(request.GET)})
    return render(request, 'native/permanent_matches.html', {
        **context,
        'section': 'catalog', 'entry': entry, 'change_label': KINDS.get(entry.kind, entry.kind),
        'source': source, 'asset': asset, 'groups': groups, 'kind': kind,
        'explanation': MATCH_KINDS[kind][1] if kind in queries else '',
        'available': kind in queries, 'states': MATCH_STATES, 'state': state, 'page': page,
    })


def observation(loc):
    return {'location':str(loc.pk),'generation':loc.generation,'signature':loc.signature,
            'present':loc.present,'asset':str(loc.asset_id),'track':str(loc.track_id),
            'managed':loc.managed,'key':loc.path_key}


@login_required
@require_POST
def request_check(request,pk):
    from .restore_dispatch import staff_allowed
    if not request.user.is_staff:return HttpResponseForbidden()
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if not staff_allowed(request.user.pk):
            return HttpResponseForbidden('Access or restore status changed. Reload the library.')
        if issue:=blocker(control):return HttpResponse(issue,status=409)
        loc=get_object_or_404(Location.objects.filter(configured(effective())),pk=pk)
        if str(loc.generation)!=request.POST.get('generation') or str(int(loc.present))!=request.POST.get('present'):
            return HttpResponse('Observation changed. Reload before checking.',status=409)
        MaintenanceEvent.objects.create(kind='source_check',state='queued',
            details={**observation(loc),'actor':request.user.pk,'path':loc.relative_path,'role':loc.role})
    return redirect(reverse('permanent')+'?view=all&location='+str(pk))


def digest(path,info,stop):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as source:
        initial=os.fstat(fd)
        if not stat.S_ISREG(initial.st_mode) or discovery.signature(initial)!=discovery.signature(info):
            raise ValueError('File changed before comparison. Check again after it is stable.')
        value=hashlib.sha256()
        while chunk:=source.read(1024*1024):
            if stop.is_set():raise InterruptedError()
            value.update(chunk)
        if discovery.signature(os.fstat(fd))!=discovery.signature(initial):
            raise ValueError('File changed during comparison. Check again after it is stable.')
        return value.hexdigest()


def check(event,config,stop):
    loc=Location.objects.select_related('asset').get(pk=event.details['location'])
    snapshot=observation(loc)
    if any(event.details.get(k)!=v for k,v in snapshot.items()):
        raise ValueError('Observation changed since the request. Reload before checking.')
    role=loc.role
    if role not in incremental.ROLES_TO_SCAN:raise ValueError('Not a permanent source')
    root=incremental.root_for(config,role)
    relative=loc.relative_path
    if str(root)!=loc.root or discovery.path_key(role,root,relative)!=loc.path_key:
        raise ValueError('The configured directory or recorded path changed.')
    if incremental.is_protected(relative,incremental.protected(role,root)):
        raise ValueError('Resolve the outstanding file operation in System first.')
    patterns=discovery.exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    info,reason=incremental.inspect_path(root,relative,patterns)
    expected=loc.asset.sha256 if loc.asset_id else Job.objects.filter(kind='adopt',location=loc,
        generation=loc.generation).values_list('result__analysis__sha256',flat=True).first()
    connections.close_all()
    different=False
    if info is not None and expected:
        different=digest(root/relative,info,stop)!=expected
        after,_=incremental.inspect_path(root,relative,patterns)
        if not after or discovery.signature(after)!=discovery.signature(info):
            raise ValueError('File changed during comparison. Check again after it is stable.')
    incremental.root_for(config,role)
    if stop.is_set():raise InterruptedError()
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        from .restore_dispatch import staff_allowed
        if not staff_allowed(event.details.get('actor'),config):
            raise ValueError('Administrator access, settings or restore status changed during the check.')
        if issue:=blocker(control,event.pk):raise ValueError(issue)
        from .association_guard import fence
        fence()
        locked=Location.objects.select_for_update().get(pk=loc.pk)
        if observation(locked)!=snapshot:raise ValueError('Catalog changed during comparison.')
        if stop.is_set():raise InterruptedError()
        if info is None:
            discovery.mark_absent(Location.objects.filter(pk=loc.pk),{loc.pk:reason})
            if locked.managed and reason=='excluded':
                result='Discovery excludes this path. No file was checked. Ownership was preserved. Review the discovery exclusions and check again.'
            else:
                result=KINDS[reason]+'. No audio was modified.'
        else:
            changed=different or not loc.present or not discovery.observation_matches(info,loc.signature,loc.portable_signature)
            discovery.observe(role,root,relative,info,uuid.uuid4(),0,blocking_adoption=True,content_changed=different)
            if not info.st_size:result='Empty file. Restore a complete copy and check again.'
            elif changed:result='New observation queued for read-only adoption. Resume processing to analyze it.'
            elif expected:result='Bytes match the recorded digest. Existing placement and job decisions were kept.'
            else:result='Path observed without a prior digest. See the current adoption status.'
        if stop.is_set():raise InterruptedError()
        for _ in queue.retire_stale(Job.objects.filter(location=loc,kind='adopt'),stop,'Permanent observation replaced'):
            if stop.is_set():raise InterruptedError()
        event.state='succeeded'
        event.details={**event.details,'message':result}
        event.save()


def run_check(stop):
    with retention.resource_lock('native-discovery-settings'):
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            event=MaintenanceEvent.objects.select_for_update().filter(kind='source_check',state='queued').order_by('pk').first()
            if not event:return
            event.state='running'
            event.save()
        try:
            check(event,effective(),stop)
        except Exception as exc:
            event.state='interrupted' if stop.is_set() else 'failed'
            logging.getLogger(__name__).exception('Permanent path check did not complete')
            event.details={**event.details,'message':str(exc) if isinstance(exc,ValueError) else
                           'Check the file, permissions and application logs before requesting another check.'}
            event.save()
