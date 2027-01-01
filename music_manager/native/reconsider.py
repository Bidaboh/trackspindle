"""Staff-initiated, resumable previews. Only existing jobs perform identification."""
import uuid
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from . import reviews, associations, identification_policy as policy, local_identity, restore_dispatch
from .configuration import effective
from .identification_evidence import ENGINE
from .models import (AlbumObservation, AudioAsset, Control, Job,
                     Reconsideration, ReconsiderItem, Review, ReviewDecision)


ESTIMATES = {
    'placement': 'Possible automatic placement',
    'recording': 'Recording supported · placement needed',
    'conflict': 'Conflicting evidence · review needed',
    'incomplete': 'Insufficient saved evidence',
}


def preview_config(scope, config):
    """An estimate can model a different profile without changing settings."""
    if scope['kind'] == 'best_match':
        return dict(config, IDENTIFY_PROFILE='best_match')
    return config


def current_policy(plan, config, *, preview=False):
    if plan.scope['kind']=='provider_pause' and plan.scope.get('revision') != ENGINE:
        return False
    if plan.scope['kind'] == 'best_match':
        if plan.scope.get('revision') != ENGINE or (not preview and config['IDENTIFY_PROFILE'] != 'best_match'):
            return False
    return plan.policy == policy.snapshot(preview_config(plan.scope, config) if preview else config)


def compare_saved(row, config):
    """Compare the pinned attempt and local catalog without opening files or contacting providers."""
    from . import best_match, diagnostics, identity
    from .metadata_fields import safe_display
    data, _, original, _ = diagnostics.review_inputs(row)
    comparison = {'profile': policy.CHOICES['IDENTIFY_PROFILE'].get(
        (original or {}).get('IDENTIFY_PROFILE'), 'Earlier profile unknown')}
    if not data.get('sha256') or data.get('sha256') != (row.job.result.get('analysis') or {}).get('sha256'):
        return ESTIMATES['incomplete'], comparison
    # Later manual searches can span whole tracklists. Only the original
    # comparison can supply this estimate, in its saved order.
    options = list(row.reviewcandidate_set.exclude(evidence__contains={'manual_lookup':True})
                   .order_by('pk').values_list('evidence', flat=True))
    if not options:
        comparison['reason'] = 'The original review has no saved candidates to compare.'
        return ESTIMATES['incomplete'], comparison
    result = best_match.saved(data, options, config)
    status = result.get('status', 'incomplete')
    if result.get('reason'):
        comparison['reason'] = safe_display(result['reason'])
    if identity.valid_external_id(result.get('recording_id')):
        comparison['recording'] = result['recording_id']
    if status == 'placement':
        choice = result.get('choice') or {}
        text = choice.get('text') or {}
        if not choice.get('disc') or not choice.get('position'):
            return ESTIMATES['incomplete'], comparison
        comparison.update(title=safe_display(text.get('title')), album=safe_display(text.get('album')),
                          date=safe_display(text.get('date')), disc=choice['disc'], position=choice['position'],
                          inferred=(choice.get('best_match') or {}).get('inferred') is True)
        if identity.valid_external_id(choice.get('release_id')):
            comparison['release'] = choice['release_id']
    return ESTIMATES.get(status, ESTIMATES['incomplete']), comparison


def folder_binding(loc):
    return [str(loc.pk), loc.generation, loc.role, loc.root, loc.relative_path.rpartition('/')[0]]


def plan_version(row, job, scope, *, lock=False):
    from .models import IdentityProgress
    version = {'case': reviews.version(row,job), 'candidates': reviews.candidate_revision(row),
               'source': str(job.location_id), 'generation': job.generation}
    if scope['kind'] == 'changed':
        progress = IdentityProgress.objects.filter(job=job, review=row)
        if lock:
            progress = progress.select_for_update()
        status = progress.values_list('status', 'pending_trigger', 'revision').first()
        if status:
            from .identification_evidence import digest
            version['notice'] = digest(status)
    return version


def unchanged(item, row, job, *, lock=False):
    # Presentation fields are a historical estimate. The job, review and
    # candidate revisions are the only evidence used to authorize a retry.
    stamp = {key: value for key, value in item.version.items() if key != 'comparison'}
    return plan_version(row, job, item.plan.scope, lock=lock) == stamp


def interrupted(provider):
    # Review reason is not provider health. A missing lookup can leave an
    # identifier conflict as the primary reason. Local fingerprint failures
    # can also have an unavailable status, so exclude known local errors.
    if provider == 'acoustid':
        missing = ('unavailable','cooldown')
        return (Q(diagnostic__provider__in=missing) |
                Q(job__result__analysis__acoustid__status__in=missing)) & ~Q(
                    job__result__analysis__acoustid__error_category__in=['fingerprint','invalid_duration'],
                    job__result__analysis__acoustid__error_category__isnull=False)
    if provider == 'musicbrainz':
        return (Q(job__result__analysis__album_context__temporary_provider='musicbrainz') |
                Q(diagnostic__transient=True))
    raise ValueError


def eligible(scope):
    kind = scope['kind']
    rows = Review.objects.filter(state='pending',job__state='review',
        job__step='identity_review',job__kind__in=['raw','adopt']).exclude(job__result__has_key='manual_return')
    if kind in ('best_match','provider_pause') or scope.get('protect_approvals'):
        prior = ReviewDecision.objects.filter(review__job_id=OuterRef('job_id'),
            decision__action__in=['approve', 'playback_only', 'return_to_review'])
        rows = rows.exclude(Exists(prior)).exclude(job__result__has_key='staff_placement').exclude(
            diagnostic_code='MANUAL_RETURN')
    if kind=='best_match':
        if scope.get('revision') != ENGINE:
            return rows.none()
    elif kind=='provider_pause':
        from .identification_wait import protected_decisions
        if scope.get('revision') != ENGINE:
            return rows.none()
        rows = rows.filter(interrupted('acoustid') | interrupted('musicbrainz')).exclude(
            Exists(protected_decisions().filter(review__job_id=OuterRef('job_id'))))
    elif kind=='discovery':
        # Versioned scope. A newer worker must not silently broaden a saved plan.
        if scope.get('revision') != 69:
            raise ValueError
        rows = rows.filter(job__kind='raw', diagnostic_engine__lt=69,
            diagnostic_code__in=('PROVIDER_NO_CANDIDATES', 'PROVIDER_INCOMPLETE'),
            diagnostic__sparse_discovery__queries__gt=0).filter(
                Q(diagnostic_code='PROVIDER_NO_CANDIDATES') |
                Q(diagnostic__search_gaps__has_any_keys=['sparse_limit','sparse_advisory']))
    elif kind=='changed':
        from .identity_progress import WATCH_SETTINGS
        # Notifications include advisory title hints. Operational results
        # such as an unavailable source are not notifications.
        reasons = list(WATCH_SETTINGS)
        rows = rows.filter(identityprogress__outcome='Pending').filter(
            Q(identityprogress__status__in=reasons) |
            Q(identityprogress__status='Evaluate', identityprogress__pending_trigger__reason__in=reasons))
    elif kind=='filtered':
        rows=rows.filter(pk__in=reviews.inbox_listing(scope['filters'])[1].values('pk'))
    elif kind=='selected':
        rows=rows.filter(pk__in=scope['ids'])
    elif kind=='file':
        rows=rows.filter(pk=scope['file'])
    elif kind=='folder':
        loc=Review.objects.select_related('job__location').get(pk=scope['file']).job.location
        if not loc or scope.get('folder') != folder_binding(loc):
            return rows.none()
        prefix=loc.relative_path.rpartition('/')[0]
        rows=rows.filter(pk__in=reviews.folder_cases(loc,prefix+'/' if prefix else '').values('pk'))
    elif kind=='album':
        rows=rows.filter(job__albumobservation__album=scope['album'])
    elif kind!='all':
        raise ValueError
    return rows


def inbox_previews(filters, page_ids):
    """Global scopes span the inbox, even when filters or pagination hide them."""
    if not eligible({'kind': 'all'}).exists():
        return {}
    result = {'all': True, 'changed': eligible({'kind': 'changed'}).exists(),
              'provider_pause': eligible({'kind': 'provider_pause', 'revision': ENGINE}).exists(),
              'best_match': eligible({'kind': 'best_match', 'revision': ENGINE}).exists()}
    if filters['state'] == 'pending':
        result['filtered'] = (not (filters['kind'] or filters['q'] or filters.get('topic')) or
                              eligible({'kind': 'filtered', 'filters': filters}).exists())
        if result['filtered'] and page_ids:
            result['selectable'] = set(eligible({'kind': 'selected', 'ids': page_ids})
                                       .values_list('pk', flat=True))
    return result


def selection(request):
    kind=request.POST.get('scope')
    scope=dict(kind=kind)
    if kind in ('best_match','provider_pause'):
        scope['revision']=ENGINE
    elif kind=='discovery':
        scope['revision']=69
    elif kind=='selected':
        ids=request.POST.getlist('review')
        if not 1<=len(ids)<=reviews.BULK_LIMIT:
            raise ValueError
        scope['ids']=[str(uuid.UUID(key)) for key in ids]
    elif kind=='filtered':
        query=reviews.inbox_query(request)
        if not query:
            raise ValueError
        params=QueryDict(query)
        scope['filters']=reviews.inbox_listing(params)[0]
    elif kind in ('file','folder','album'):
        row=eligible({'kind':'all'}).get(pk=uuid.UUID(request.POST.get('file','')))
        scope['file']=str(row.pk)
        if kind=='folder':
            if not row.job.location_id:
                raise ValueError
            scope['folder'] = folder_binding(row.job.location)
        if kind=='album':
            scope['album']=AlbumObservation.objects.filter(job=row.job).values_list('album',flat=True).first()
            if not scope['album']:
                raise ValueError
    elif kind not in ('all','changed'):
        raise ValueError
    return scope


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def view(request,pk=None):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    plans=Reconsideration.objects.filter(actor=request.user.pk)
    if request.method=='POST':
        if not pk:
            try:
                scope=selection(request)
            except (ValueError, Review.DoesNotExist):
                return reviews.review_problem(request, 'Refresh your selection',
                    'Reopen Reviews and choose pending identity cases. Album previews also require a known album.')
            if scope['kind']=='discovery' and effective()['IDENTIFY_MUSICBRAINZ'] not in ('standard','suggest'):
                return reviews.review_problem(request, 'Discovery disabled',
                    'Artist release search requires standard or suggestion mode.')
            if effective()['IDENTIFY_PROFILE']=='best_match':
                scope['protect_approvals']=True
            total=eligible(scope).count()
            if not total:
                request.session['review_notice'] = {
                    'filtered': 'No pending identity reviews match these filters. Try another file path or review type.',
                    'provider_pause': 'No eligible pending identities have a recorded provider interruption.',
                    'discovery': 'No earlier raw reviews with sparse search gaps remain in this scope.',
                    'changed': 'No pending identity reviews have new evidence.',
                    'best_match': 'No eligible pending identities. Prior approvals and manual returns stay protected.',
                    'all': 'There are no pending identity reviews. Quality reviews are handled separately.',
                    'selected': 'Select at least one pending identity review. Quality reviews are handled separately.',
                }.get(scope['kind'], 'No pending identity reviews remain in this selection.')
                return redirect(reviews.inbox_url(request))
        with transaction.atomic():
            control=Control.objects.select_for_update().get(pk=1)
            action=request.POST.get('action')
            if not get_user_model().objects.select_for_update().filter(
                    pk=request.user.pk,is_active=True,is_staff=True).exists():
                return HttpResponseForbidden()
            if (not pk or action!='cancel') and (control.review_sweeping or restore_dispatch.blocked()):
                error=('Preview temporarily unavailable',
                       'Wait for the pending review scan, restore and permanent inventory to finish.')
            elif not pk:
                config = effective()
                if config['IDENTIFY_PROFILE']=='best_match':
                    scope['protect_approvals']=True
                plan=plans.create(scope=scope,total=total,actor=request.user.pk,
                                  policy=policy.snapshot(preview_config(scope, config)))
                return redirect('reconsider-plan',pk=plan.pk)
            else:
                plan=get_object_or_404(plans.select_for_update(),pk=pk)
                if action=='cancel' and plan.state in ('previewing','ready','queuing'):
                    plan.state='cancelled'
                elif action=='confirm' and plan.state=='ready' and current_policy(plan,effective()):
                    plan.state='queuing'
                else:
                    plan=None
                    error=('Preview or settings changed','Start a fresh preview from Reviews.')
                if plan:
                    plan.save()
                    return redirect('reconsider-plan',pk=plan.pk)
        return reviews.review_problem(request,*error)
    plan=get_object_or_404(plans,pk=pk) if pk else None
    items=plan.reconsideritem_set.order_by('pk').select_related('review__job__location') if plan else plans.order_by('-created_at')
    sizes=(25,50,100)
    size=next((n for n in sizes if request.GET.get('size')==str(n)),25)
    page=Paginator(items,size).get_page(request.GET.get('page'))
    outcomes=[]
    if plan:
        outcomes=plan.reconsideritem_set.filter(state='queued').values(
            'review__job__state','review__job__step').annotate(n=Count('pk'))
    best = plan and plan.scope['kind']=='best_match'
    return render(request,'native/reconsider.html',dict(section='reviews',plan=plan,page=page,outcomes=outcomes,size=size,sizes=sizes,
        best_match=best, can_confirm=not best or current_policy(plan,effective()),
        retry_count=plan.reconsideritem_set.filter(state='pending').count() if best and plan.state=='ready' else None))


def predict(row, config):
    from . import acoustid, section_audio
    data=row.job.result.get('analysis') or {}
    if not reviews.available(row,config):
        return 'Source unavailable'
    group=data.get('album_context') or {}
    acoustic=data.get('acoustid') or {}
    refresh=bool(config['IDENTIFY_ACOUSTID'] and not acoustid.current(data))
    if refresh or not config['IDENTIFY_ACOUSTID']:
        data={k:v for k,v in data.items() if k!='acoustid'}
    asset=AudioAsset.objects.filter(sha256=data.get('sha256')).first()
    if asset and 'tags' in data and 'technical' in data:
        exact=local_identity.matches(asset,data,row.job.location_id)
        from . import catalog_agreement, catalog_search
        choice=local_identity.choose(exact,data)
        if choice and 'identifiers' in data and 'disc_evidence' in data and catalog_agreement.local_block(choice,data,config):
            choice=None
        if not choice and config['IDENTIFY_CATALOG'] and 'identifiers' in data and 'disc_evidence' in data:
            _,known=catalog_search.find(data,config,exact)
            if known and config['IDENTIFY_PROFILE']!='review':
                return 'Potential catalog placement'
        if choice and config['IDENTIFY_PROFILE']!='review' and local_identity.exact_enabled(choice,config):
            return 'Potential exact placement'
        if exact or associations.select_rule((),data,config)[0]:
            return 'Additional evidence to compare'
    if group.get('temporary_provider') or group.get('provider_retries') or (
            config['IDENTIFY_ACOUSTID'] and acoustic.get('transient')):
        return 'Earlier provider unavailable'
    if (config['IDENTIFY_SECTIONS'] and config['IDENTIFY_LOCAL_ACOUSTIC']
            and section_audio.retryable(data.get('sections'),(data.get('technical') or {}).get('duration_ms'))):
        return 'New section analysis available'
    if refresh or config['IDENTIFY_ACOUSTID'] and acoustic.get('status')=='unavailable':
        return 'AcoustID evidence needs a fresh lookup'
    from .identification_routes import descriptive_field
    from .review_comparison import RANKING
    evidence = row.reviewcandidate_set.order_by(*RANKING).values_list('evidence',flat=True).first() or {}
    # Follow the recorded successor, not another attempt in the same folder.
    # Reuse the job's indexed history, never compare unrelated source names.
    from .models import ReviewDecision
    prior = ReviewDecision.objects.filter(review__job_id=row.job_id, actor__isnull=True,
        decision__action='retry_outcome', decision__outcome='Pending',
        decision__next_review=str(row.pk)).order_by('-pk').values_list('decision__engine',flat=True).first()
    from .identification_evidence import ENGINE
    if prior == ENGINE:
        return 'Still in review after retry with this engine'
    if evidence.get('title_relation')=='version difference' or evidence.get('version_conflict'):
        return 'Compare recording versions'
    if (evidence.get('mismatches') == ['albumartist']
            and evidence.get('unique_acoustic') and evidence.get('joint_assignment')
            and config['IDENTIFY_PROFILE'] in policy.BALANCED_PROFILES
            and config['IDENTIFY_MUSICBRAINZ']=='standard' and config['IDENTIFY_ACOUSTID']):
        return 'Compare the complete album credit'
    if evidence.get('numbering_run'):
        return 'Compare neighboring positions'
    if (config['IDENTIFY_PROFILE'] in policy.BALANCED_PROFILES
            and config['IDENTIFY_MUSICBRAINZ'] in ('standard','ids')
            and config['IDENTIFY_ACOUSTID'] and descriptive_field(evidence,data.get('tags',{}))
            and all(evidence.get(k) for k in ('edition_match','placement_match','recording_match'))
            and not any(evidence.get(k) for k in ('id_conflict','code_conflict','recording_conflict'))):
        if not evidence.get('unique_acoustic'):
            return 'Description needs a unique acoustic match'
        if not evidence.get('joint_assignment') or evidence.get('assignment_tied'):
            return 'Description needs a unique album position'
        return 'Description change to reassess'
    return 'Still ambiguous'


def tick(stop):
    plan=Reconsideration.objects.filter(state__in=['previewing','queuing']).order_by('updated_at').first()
    if not plan or stop.is_set() or Control.objects.get(pk=1).review_sweeping or restore_dispatch.blocked():
        return
    config=effective()
    actor=get_user_model().objects.filter(pk=plan.actor,is_active=True,is_staff=True).first()
    preview=plan.state=='previewing'
    batch=[]
    if actor and current_policy(plan,config,preview=preview):
        if preview:
            rows=eligible(plan.scope).filter(updated_at__lte=plan.created_at)
            if plan.cursor:
                rows=rows.filter(pk__gt=plan.cursor)
            for row in rows.select_related('job__location').order_by('pk')[:8]:
                if stop.is_set():
                    return
                version = plan_version(row, row.job, plan.scope)
                try:
                    if plan.scope['kind']=='provider_pause':
                        result = 'Earlier provider interruption' if reviews.available(row,config) else 'Source unavailable'
                    elif plan.scope['kind']=='best_match':
                        result,version['comparison']=compare_saved(row,preview_config(plan.scope,config))
                    else:
                        result=predict(row,config)
                    if plan.scope['kind']=='discovery' and result=='Still ambiguous':
                        result='Artist release search available'
                except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
                    result='Evidence needs inspection'
                batch.append(ReconsiderItem(plan=plan,review=row,version=version,
                    prediction=result,state='skipped' if result=='Evidence needs inspection' else 'unavailable' if result=='Source unavailable' else 'pending'))
        else:
            batch=list(plan.reconsideritem_set.filter(state='pending').select_related(
                'review__job__location').order_by('pk')[:8])
            for item in batch:
                if stop.is_set():
                    return
                row=item.review
                if not unchanged(item,row,row.job):
                    item.state='changed'
                    continue
                item.observed=reviews.observe_source(row,config)
                item.state='queued' if item.observed else 'unavailable'
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if stop.is_set() or control.review_sweeping or restore_dispatch.blocked():
            return
        locked=Reconsideration.objects.select_for_update().get(pk=plan.pk)
        if locked.updated_at!=plan.updated_at or locked.state!=plan.state:
            return
        if not actor or not current_policy(plan,config,preview=preview) or not reviews.staff_current(actor,config):
            plan.state='stale'
        elif not batch:
            plan.state='ready' if preview else 'done'
        elif preview:
            ReconsiderItem.objects.bulk_create(batch)
            plan.cursor=batch[-1].review_id
        else:
            for item in sorted(batch,key=lambda x:x.review.job_id):
                job=Job.objects.select_for_update().get(pk=item.review.job_id)
                row=Review.objects.select_for_update().get(pk=item.review_id)
                if (not unchanged(item,row,job,lock=True) or row.state!='pending' or
                        job.state!='review' or job.step!='identity_review'):
                    item.state='changed'
                elif not eligible(plan.scope).filter(pk=row.pk).exists():
                    item.state='changed'
                elif item.state=='queued':
                    row.job=job
                    if not reviews.sources_locked([row],{row.pk:item.observed}):
                        item.state='unavailable'
                    else:
                        reviews.retry_or_dismiss(actor,row,job,'retry',batch=plan.pk.hex,reconsider=True)
                item.save(update_fields=['state'])
        if plan.state!='stale':
            for item in batch:
                key=item.prediction if preview else item.state
                plan.counts[key]=plan.counts.get(key,0)+1
            if any(item.state=='unavailable' for item in batch):
                control.review_sweeping=True
                control.save(update_fields=['review_sweeping'])
        plan.save()

