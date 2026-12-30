"""Explicit Queue retry selections. Prepare first, then retry exact recorded versions."""
import logging
import uuid
from datetime import datetime
from time import monotonic
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe
from .models import BulkRetryItem, BulkRetryRequest, Control, Event, FileOperation, Job, MaintenanceEvent
from .configuration import JOB_TYPES
from .pagination import page as keyset_page
from .queue import current_jobs
from .queue_browse import (checkbox_signer, eligible, filters, RETRY_STATES, retryable_jobs,
                           selection_conflict, url_params, version)

ATOMIC_LIMIT = 50
MAX_PAGE = 200
SCOPE_SALT = 'native.queue.retry-scope-v2'
SELECTION_SALT = 'native.queue.bulk-retry-v2'
CHANGED = 'A selected job or file operation changed, or the job is no longer eligible. Refresh the Queue and select again.'
ACTIVE = ('preparing', 'queued', 'running')
STOPPABLE = (*ACTIVE, 'ready')
LABELS = ('location', 'edition', 'enrichment_track', 'enrichment_artist')


def salt(kind, actor):
    return f'{kind}-{actor}'


class RestoreExcluded(ValueError):
    """The supervisor must leave this request untouched during replacement."""


def fence(actor=None):
    Control.objects.select_for_update().get(pk=1)
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued','running']).exists():
        raise RestoreExcluded('Restore queued or running.')
    if actor is not None and not actor_active(actor):
        raise ValueError('Administrator access changed. Review the current account.')


def member(job, request):
    return BulkRetryItem(request=request, job_id=job.pk, expected_state=job.state,
                         expected_updated_at=job.updated_at)


def matches(job, item, row):
    if (not job or job.pk != item.job_id or job.state != item.expected_state
            or job.updated_at != item.expected_updated_at):
        return False
    if not row.scope.get('journal_revision'):
        # An older selection may predate a rollback that only touched the
        # intent. Never refresh the saved version from the current journal.
        return not FileOperation.objects.filter(job_id=job.pk, state__in=('pending','conflict','cancelled'),
                                                updated_at__gte=item.expected_updated_at).exists()
    return True


def back_url(data):
    return reverse('queue')+'?'+url_params(filters(data), data)


def error_page(request, back, error):
    return render(request, 'native/queue_retry.html',
                  {'error': error, 'back': back, 'section': 'queue'}, status=409)


@login_required
@require_safe
@never_cache
def count(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    scope, cutoff = filters(request.GET), timezone.now()
    total = eligible(scope, cutoff).count()
    token = signing.dumps({'scope': scope, 'cutoff': cutoff.isoformat(), 'count': total},
                          salt=salt(SCOPE_SALT, request.user.pk), compress=True)
    return JsonResponse({'count': total, 'scope': token, 'sampled_at': cutoff.isoformat()})


def create_request(actor, scope, cutoff, expected, back, selected=None):
    with transaction.atomic():
        fence(actor)
        row = BulkRetryRequest.objects.create(actor=actor, scope={**scope, 'journal_revision': True}, cutoff=cutoff,
            expected_count=expected, back=back, state='ready' if selected is not None else 'preparing',
            selected_count=len(selected) if selected is not None else 0)
        if selected is not None:
            BulkRetryItem.objects.bulk_create([member(job, row) for job in selected])
        Event.objects.create(kind='bulk_retry_prepared', message='Bulk retry selection requested',
                             data={'request': str(row.pk), 'actor': actor, 'expected': expected})
    return row


@login_required
@require_POST
def submit(request):
    """Keep <=50 explicit selections atomic; larger selections are persistent."""
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .views import retry_locked
    actor = request.user.pk
    token = request.POST.get('selection', '')
    back = back_url(request.POST)
    scope = filters(request.POST)
    try:
        if token:
            selection = signing.loads(token, salt=salt(SELECTION_SALT, actor), max_age=900)
            expected = selection['versions']
            ids = [uuid.UUID(item[0]) for item in expected]
            back = selection['back']
            if not 1 <= len(ids) <= ATOMIC_LIMIT or len(set(ids)) != len(ids):
                raise ValueError('Invalid selection.')
            with transaction.atomic():
                fence(actor)
                jobs = list(retryable_jobs().filter(pk__in=ids)
                            .order_by('pk').select_for_update(of=('self',)))
                if [version(job) for job in jobs] != expected:
                    raise ValueError(CHANGED)
                batch = uuid.uuid4().hex
                for job in jobs:
                    try:
                        retry_locked(job, actor, batch)
                    except ValueError as exc:
                        raise ValueError(f'Job {job.pk}: {exc}') from None
            request.session['queue_notice'] = f'Jobs queued for retry · {len(ids)}. Checkpoints and attempt history were kept. This did not resume processing.'
            return redirect(back)

        scope_token = request.POST.get('scope_selection', '')
        if scope_token:
            prepared = signing.loads(scope_token, salt=salt(SCOPE_SALT, actor), max_age=900)
            if prepared['scope'] != scope:
                raise ValueError('Filters changed. Select matching results again.')
            cutoff = datetime.fromisoformat(prepared['cutoff'])
            count_value = prepared['count']
            if type(count_value) is not int or count_value < 1 or not timezone.is_aware(cutoff):
                raise ValueError('No eligible matching jobs.')
            if count_value > ATOMIC_LIMIT:
                row = create_request(actor, scope, cutoff, count_value, back)
                return redirect('queue-retry-request', pk=row.pk)
            selected = list(eligible(scope, cutoff).select_related(*LABELS).order_by('pk')[:ATOMIC_LIMIT+1])
            if len(selected) != count_value:
                raise ValueError('Matching jobs changed. Select the filtered results again.')
        else:
            choices = request.POST.getlist('job')
            if not 1 <= len(choices) <= MAX_PAGE:
                raise ValueError('Select eligible jobs on this page.')
            signer = checkbox_signer(actor)
            displayed = sorted(signer.unsign_object(value) for value in choices)
            ids = [uuid.UUID(item[0]) for item in displayed]
            if len(set(ids)) != len(ids):
                raise ValueError('Select distinct eligible jobs on this page.')
            selected = list(eligible(scope).filter(pk__in=ids).select_related(*LABELS).order_by('pk'))
            if [version(job) for job in selected] != displayed:
                raise ValueError(CHANGED)

        issue = selection_conflict(Job.objects.filter(pk__in=[job.pk for job in selected]))
        if issue:
            raise ValueError(issue)
        if len(selected) > ATOMIC_LIMIT:
            row = create_request(actor, scope, timezone.now(), len(selected), back, selected)
            return redirect('queue-retry-request', pk=row.pk)

        for job in selected:
            job.kind_label = JOB_TYPES.get(job.kind,job.kind)
            job.step_label = job.step.replace('_',' ').capitalize()
        approval = signing.dumps({'versions': [version(job) for job in selected], 'back': back},
                                 salt=salt(SELECTION_SALT, actor), compress=True)
        return render(request, 'native/queue_retry.html',
                      {'rows': selected, 'selection': approval, 'back': back, 'section': 'queue'})
    except (signing.BadSignature, KeyError, TypeError, IndexError):
        return error_page(request, back, 'Selection expired or invalid. Return to the Queue and select jobs again.')
    except ValueError as exc:
        return error_page(request, back, str(exc))
    except IntegrityError:
        return error_page(request, back, 'A concurrent or competing job prevents retry. Refresh the Queue and resolve the conflict.')


def owner_request(request, pk):
    return get_object_or_404(BulkRetryRequest, pk=pk, actor=request.user.pk)


def persisted_conflict(row):
    return selection_conflict(Job.objects.filter(pk__in=row.items.values('job_id')))


@login_required
@require_safe
@never_cache
def history(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    page = keyset_page(BulkRetryRequest.objects.filter(actor=request.user.pk), request, ('-created_at','pk'))
    return render(request, 'native/queue_retry_history.html', {'page': page, 'section': 'queue'})


@login_required
@require_safe
@never_cache
def detail(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    row = owner_request(request, pk)
    outcome = request.GET.get('outcome', '')
    qs = row.items.select_related('job__location','job__edition','job__enrichment_track','job__enrichment_artist').only(
        'id','expected_state','outcome','message','job__id','job__kind','job__location__relative_path',
        'job__edition__title','job__enrichment_track__title','job__enrichment_artist__name')
    if outcome == 'skipped':
        qs = qs.filter(outcome__in=('skipped','changed'))
    elif outcome in ('pending','queued','changed','failed'):
        qs = qs.filter(outcome=outcome)
    page = keyset_page(qs, request, ('pk',))
    retry_title = 'Retry request finished with exceptions' if row.state == 'completed' else 'Retry exceptions'
    summary = f'{row.queued_count} queued · {row.skipped_count} skipped · {row.failed_count} unsuccessful'
    return render(request, 'native/queue_retry_request.html', {'batch': row, 'page': page, 'outcome': outcome, 'retry_summary': summary, 'retry_title': retry_title,
                   'active': row.state in ACTIVE, 'stoppable': row.state in STOPPABLE, 'section': 'queue'})


def finish(row, state, message=''):
    row.state, row.message, row.finished_at = state, message, timezone.now()
    row.save(update_fields=['state','message','finished_at','updated_at'])


@login_required
@require_POST
def action(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .views import retry_locked
    action_value = request.POST.get('action')
    if action_value not in ('confirm','stop'):
        return HttpResponseForbidden()
    try:
        if action_value == 'confirm':
            # Ready membership is immutable. Check older prepared requests
            # too, without holding Control through a potentially large read.
            prepared = owner_request(request, pk)
            if prepared.state != 'ready':
                raise ValueError('The selection is not ready or has already been confirmed.')
            issue = persisted_conflict(prepared)
            if issue:
                raise ValueError(issue)
        with transaction.atomic():
            fence(request.user.pk)
            row = get_object_or_404(BulkRetryRequest.objects.select_for_update(), pk=pk, actor=request.user.pk)
            if action_value == 'stop':
                if row.state in STOPPABLE:
                    finish(row, 'stopped', 'Stopped before further retries. Already queued jobs were not cancelled.')
            elif row.state == 'ready' and row.selected_count:
                if row.selected_count <= ATOMIC_LIMIT:
                    # Preparation may shrink a large filter selection. Small
                    # final selections still use the existing atomic policy.
                    items = list(row.items.filter(outcome='pending').order_by('job_id')[:ATOMIC_LIMIT+1])
                    jobs = list(retryable_jobs().filter(pk__in=[item.job_id for item in items])
                                .select_for_update(of=('self',)).order_by('pk'))
                    if len(items) != row.selected_count or len(jobs) != len(items) or any(
                            not matches(job, item, row) for job,item in zip(jobs,items)):
                        raise ValueError(CHANGED)
                    for job in jobs:
                        retry_locked(job, row.actor, str(row.pk))
                    row.items.filter(outcome='pending').update(outcome='queued', finished_at=timezone.now())
                    row.queued_count = len(jobs)
                    row.save(update_fields=['queued_count','updated_at'])
                    finish(row, 'completed')
                else:
                    row.state = 'queued'
                    row.save(update_fields=['state','updated_at'])
                Event.objects.create(kind='bulk_retry_confirmed', message='Bulk retry selection confirmed',
                    data={'actor': row.actor, 'request': str(row.pk), 'selected': row.selected_count})
            else:
                raise ValueError('The selection is not ready or has already been confirmed.')
    except (ValueError, IntegrityError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else 'A competing job prevents retry.'
        return error_page(request, reverse('queue-retry-request', args=[pk]), message)
    return redirect('queue-retry-request', pk=pk)


def actor_active(actor):
    return get_user_model().objects.select_for_update().filter(pk=actor, is_active=True, is_staff=True).exists()


def prepare(row):
    # Read a bounded candidate page outside Control. Confirmed membership is
    # the persisted result of this traversal, not a future filter evaluation.
    qs = eligible(row.scope, row.cutoff)
    if row.cursor is not None:
        qs = qs.filter(pk__gt=row.cursor)
    jobs = list(qs.only('pk','state','updated_at').order_by('pk')[:1000])
    # Finalize on the first empty page, after even the last partial page
    # has committed. Group exact membership in PostgreSQL outside Control.
    issue = persisted_conflict(row) if not jobs and row.selected_count else ''
    with transaction.atomic():
        fence()
        latest = BulkRetryRequest.objects.select_for_update().get(pk=row.pk)
        if latest.state != 'preparing' or latest.cursor != row.cursor:
            return
        if not actor_active(latest.actor):
            finish(latest, 'stopped', 'Request owner no longer has administrator access.')
            return
        if jobs:
            BulkRetryItem.objects.bulk_create([member(job, latest) for job in jobs])
            latest.cursor = jobs[-1].pk
            latest.selected_count += len(jobs)
        elif issue:
            finish(latest, 'stopped', issue + ' No jobs were queued.')
            return
        else:
            latest.state = 'ready' if latest.selected_count else 'completed'
            if not latest.selected_count:
                latest.message = 'No matching eligible jobs remained. No jobs were queued.'
                latest.finished_at = timezone.now()
        latest.save(update_fields=['cursor','selected_count','state','message','finished_at','updated_at'])


def retry_one(pk):
    from .views import retry_locked
    with transaction.atomic():
        fence()
        row = BulkRetryRequest.objects.select_for_update().get(pk=pk)
        if row.state not in ('queued','running'):
            return False
        if not actor_active(row.actor):
            finish(row, 'stopped', 'Request owner no longer has administrator access.')
            return False
        item = row.items.select_for_update().filter(outcome='pending').order_by('pk').first()
        if not item:
            finish(row, 'completed')
            return False
        job = current_jobs().select_for_update(of=('self',)).filter(pk=item.job_id, state__in=RETRY_STATES).first()
        if not matches(job, item, row):
            item.outcome = 'changed'
            item.message = 'Skipped because the job, source or file operations changed. Review the current job before selecting it again.'
            row.skipped_count += 1
        else:
            try:
                # Roll back a competing intent/uniqueness failure for this
                # item only. The item outcome and successful retry commit together.
                with transaction.atomic():
                    retry_locked(job, row.actor, str(row.pk))
                item.outcome, item.message = 'queued', 'Queued for retry.'
                row.queued_count += 1
            except ValueError as exc:
                item.outcome, item.message = 'skipped', str(exc)
                row.skipped_count += 1
            except IntegrityError:
                item.outcome, item.message = 'failed', 'A concurrent or competing job prevents retry.'
                row.failed_count += 1
        item.finished_at = timezone.now()
        item.save(update_fields=['outcome','message','finished_at'])
        row.state = 'running'
        row.save(update_fields=['state','queued_count','skipped_count','failed_count','updated_at'])
        if row.queued_count + row.skipped_count + row.failed_count == row.selected_count:
            finish(row, 'completed')
            return False
        return True


@transaction.atomic
def fail_dispatch(pk):
    """Record an unexpected dispatcher failure after the item has rolled back."""
    fence()
    row = BulkRetryRequest.objects.select_for_update().filter(pk=pk, state__in=ACTIVE).first()
    if not row:
        return
    # Reload the committed cursor and totals. Earlier item admissions are
    # durable and must never be replayed to reconstruct the failed pass.
    phase = row.state
    finish(row, 'failed', 'The retry request stopped after an unexpected error. '
           'Review the saved outcomes before making a new selection. Pending items were left unchanged.')
    Event.objects.create(kind='bulk_retry_failed', message='Bulk retry dispatch stopped',
                         data={'request':str(pk), 'phase':phase, 'actor':row.actor,
                               'cursor':str(row.cursor) if row.cursor else None,
                               'planned':row.selected_count, 'queued':row.queued_count,
                               'skipped':row.skipped_count, 'failed':row.failed_count})


# If even the failure record could not commit, give other requests a turn.
# This disposable delay carries no item outcomes or membership decisions.
_unrecorded = {}


def tick(stop):
    """One bounded pass in the existing maintenance thread; resumable on crash."""
    now = monotonic()
    for pk in list(_unrecorded):
        if _unrecorded[pk] <= now:
            del _unrecorded[pk]
    requests = BulkRetryRequest.objects.filter(state__in=ACTIVE)
    if _unrecorded:
        requests = requests.exclude(pk__in=list(_unrecorded))
    row = requests.order_by('created_at','pk').first()
    if not row or stop.is_set():
        return
    try:
        if row.state == 'preparing':
            prepare(row)
            return
        deadline = monotonic()+2
        for _ in range(100):
            if stop.is_set() or monotonic() >= deadline or not retry_one(row.pk):
                break
    except RestoreExcluded:
        return
    except Exception:
        logging.getLogger(__name__).exception('Bulk retry dispatch failed for %s', row.pk)
        try:
            fail_dispatch(row.pk)
        except RestoreExcluded:
            return
        except Exception:
            _unrecorded[row.pk] = monotonic() + 60
            raise
