"""Staff-only diagnostic reads. Separate first outcomes from current and historical reviews."""
from datetime import datetime, time, timedelta
from functools import reduce
from operator import or_

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db.models.functions import TruncMonth
from django.db.models import Case, When, Value, Count, Q, CharField, Exists, F, OuterRef, Subquery
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseBadRequest
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe, require_POST

from .diagnostics import RULES, CODES, PROFILES
from .library_browse import library_page
from .models import Control, Job, Review, IdentificationOutcome, ReviewCandidate, ReviewDecision

PURPOSES = {'identity':'Raw identification', 'quality':'Quality', 'adopt':'Library adoption',
            'unknown':'Unknown purpose'}


def canonical(params):
    return {key: str(params.get(key) or '') for key in Filters.base_fields}


def selection_salt(request):
    return f'diagnostics.selection.{request.user.pk}.{request.session.session_key}'


def candidate_revision():
    # Appends serialize on each review. The (review_id, id) index supplies
    # one latest ID per visible case without reading candidate evidence.
    return Subquery(ReviewCandidate.objects.filter(review_id=OuterRef('pk')).order_by('-pk').values('pk')[:1])


def inbox_export(request, page, filters):
    # Inbox checkboxes are also used by bulk actions. Keep the diagnostic
    # proof separate and bind only selectable rows to this pending view.
    purpose = filters['kind']
    source = ('adopt' if purpose=='adopt' else 'raw') if purpose else 'both'
    zone = timezone.get_current_timezone_name()
    expected = dict(canonical({'source':source}), timezone=zone, purpose=purpose,
                    size=filters['size'], cause='', inbox=filters)
    # Use the same database observation as the displayed counts.
    revisions = {str(row.pk):[row.updated_at.isoformat(),row.review_purpose,None,row.candidate_counts['revision']]
                 for row in page if row.eligible}
    return {'source':source, 'timezone':zone, 'kind':purpose or 'both',
            'diagnostic_selection':signing.dumps([expected,revisions],
                salt=selection_salt(request), compress=True)}


class Filters(forms.Form):
    source = forms.ChoiceField(choices=[('raw','Incoming files'),('adopt','Existing library'),('both','Both sources')])
    start = forms.DateField(required=False, label='Job created from', widget=forms.DateInput(attrs={'type':'date'}))
    end = forms.DateField(required=False, label='Through', widget=forms.DateInput(attrs={'type':'date'}))
    engine = forms.IntegerField(required=False, min_value=1, max_value=2147483647, label='Engine version')
    profile = forms.ChoiceField(required=False, choices=[('', 'All profiles')]+[(x, x.replace('_',' ').capitalize()) for x in PROFILES])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-select form-select-sm' if isinstance(field,forms.ChoiceField) else 'form-control form-control-sm'

    def clean(self):
        data = super().clean()
        if data.get('end') and (data['end'].year == 9999 or data.get('start') and data['start'] > data['end']):
            raise forms.ValidationError('Choose a valid date range.')
        return data


def cohorts(params):
    jobs = Job.objects.filter(kind__in=['raw','adopt'] if params['source']=='both' else [params['source']])
    for field, lookup in (('start','created_at__gte'), ('end','created_at__lt')):
        if params.get(field):
            day = params[field] + timedelta(days=int(field=='end'))
            jobs = jobs.filter(**{lookup:timezone.make_aware(datetime.combine(day, time.min))})
    first = IdentificationOutcome.objects.filter(job_id__in=jobs.values('pk'))
    cases = Review.objects.filter(job_id__in=jobs.values('pk')).exclude(state='preparing')
    if params.get('engine'):
        first = first.filter(diagnostic_engine=params['engine'])
        cases = cases.filter(diagnostic_engine=params['engine'])
    if params.get('profile'):
        first = first.filter(profile=params['profile'])
        cases = cases.filter(diagnostic__profile=params['profile'])
    return jobs, first, classified(cases)


def classified(cases):
    from .reviews import purpose_expression
    # Wording can suggest a cause for a known case, never its purpose.
    return cases.annotate(purpose=purpose_expression()).annotate(cause=Case(
        When(diagnostic_code__in=CODES, then=F('diagnostic_code')),
        When(purpose='quality', then=Value('QUALITY_REVIEW')),
        When(purpose='unknown', then=Value('OTHER')),
        *(When(reduce(or_, (Q(reason__icontains=t) for t in terms)), then=Value(code))
          for code, terms in RULES[1:]),
        default=Value('OTHER'), output_field=CharField()))


def rate(n, total):
    return f'{100*n/total:.1f}%' if total else '—'


@login_required
@never_cache
@require_safe
def index(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    form = Filters({'source':'raw', **request.GET.dict()})
    if not form.is_valid():
        return render(request,'native/diagnostics.html',dict(form=form),status=400)
    params = form.cleaned_data
    jobs, first, cases = cohorts(params)
    total = first.aggregate(n=Count('pk'),
        complete=Count('pk',filter=Q(missing=0)),
        no_acoustic=Count('pk',filter=~Q(acoustic='complete')),
        provider=Count('pk',filter=Q(diagnostic_code='PROVIDER_INCOMPLETE') | Q(reason='Temporary provider failure')),
        first_auto=Count('pk',filter=Q(second_pass=False) & ~Q(route='Review')),
        held=Count('pk',filter=Q(route='Review')),
        repeated=Count('pk',filter=Q(second_pass=True)), revised=Count('pk',filter=Q(revised=True)),
        duplicates=Count('pk',filter=Q(route__in=['Identical file','Exact decoded audio'])),
        old=Count('pk',filter=Q(diagnostic_engine=None)))
    automatic = total['n'] - total['held']
    current = cases.filter(state='pending')
    groups = list(current.values('purpose','cause').annotate(n=Count('pk')).order_by('-n','purpose','cause'))
    totals = {key:sum(row['n'] for row in groups if row['purpose']==key) for key in PURPOSES}
    pending = totals['identity']
    for row in groups:
        row['purpose_label'] = PURPOSES[row['purpose']]
        row['label'] = row['cause'].replace('_',' ').capitalize()
        row['share'] = rate(row['n'],pending) if row['purpose']=='identity' else 'Separate'
    cause = request.GET.get('cause','')
    purpose = request.GET.get('purpose','')
    if (cause and cause not in CODES) or (purpose and purpose not in PURPOSES):
        return HttpResponseBadRequest('Unknown review reason.')
    if cause:
        current = current.filter(cause=cause)
    if purpose:
        current = current.filter(purpose=purpose)
    size = request.GET.get('size','25')
    size = int(size) if size in ('25','50','100') else 25
    applied = canonical(params)
    zone = timezone.get_current_timezone_name()
    filters = dict(applied, cause=cause, purpose=purpose, size=size, timezone=zone)
    matching = sum(row['n'] for row in groups if (not cause or row['cause']==cause)
                   and (not purpose or row['purpose']==purpose))
    page = library_page(request, current.values('pk','created_at','updated_at','cause','purpose',
        'diagnostic_engine','reason', latest_candidate=candidate_revision()),
        ('-created_at','pk'), filters, count=False)['page']
    revisions = {}
    for row in page:
        row['purpose_label'] = PURPOSES[row['purpose']]
        revisions[str(row['pk'])] = [row['updated_at'].isoformat(), row['purpose'], row['cause'],
                                     row['latest_candidate'] or 0]
    selection = signing.dumps([filters, revisions], salt=selection_salt(request), compress=True)
    engines = first.values('diagnostic_engine','profile').annotate(n=Count('pk'),
        reviews=Count('pk',filter=Q(route='Review'))).order_by('-diagnostic_engine','profile')
    for entry in engines:
        entry['rate'] = rate(entry['reviews'],entry['n'])
    months = first.annotate(month=TruncMonth('created_at')).values('month').annotate(
        n=Count('pk'), held=Count('pk',filter=Q(route='Review'))).order_by('-month')[:12]
    for entry in months:
        entry['rate'] = rate(entry['held'],entry['n'])
    formats = first.values('family').annotate(n=Count('pk'),held=Count('pk',filter=Q(route='Review'))).order_by('-n')
    for entry in formats:
        entry['rate'] = rate(entry['held'],entry['n'])
    opportunities = current.filter(purpose='identity').aggregate(
        saved=Count('pk',filter=Q(diagnostic__schema=1)),
        exact=Count('pk',filter=Q(diagnostic__lead__isrc_set_match=True)),
        shared=Count('pk',filter=Q(diagnostic__lead__acoustic_class='Shared')),
        ids=Count('pk',filter=Q(diagnostic__lead__recording_match=True,
            diagnostic__lead__placement_match=True, diagnostic__lead__edition_match=True)),
        waiting=Count('pk',filter=Q(diagnostic__lead__assignment_waiting=True)),
        additional=Count('pk',filter=Q(diagnostic__checks__additional__0__isnull=False)))
    manual = ReviewDecision.objects.filter(review_id__in=cases.values('pk'),actor_id__isnull=False,
                                            decision__action='approve')
    # The recorded manual_local method also identifies older newly created
    # placements. Never infer a comparable rank from later candidate rows.
    from .diagnostics import RANK_LABELS
    ranks = dict(manual.annotate(comparison=Case(
        When(decision__candidate__method='manual_local', then=Value('manual_unranked')),
        *(When(decision__original_rank=label, then=Value(label)) for label in RANK_LABELS),
        default=Value('unknown'), output_field=CharField()
    )).values('comparison').annotate(n=Count('pk')).values_list('comparison','n'))
    comparable = sum(ranks.get(k,0) for k in ('top','second','lower'))
    tracked = jobs.filter(pk__in=first.values('job_id'))
    from .identity_progress import projected_outcome
    outcomes = tracked.annotate(latest=projected_outcome('identityprogress__')).values(
        'latest').annotate(n=Count('pk')).order_by('-n', 'latest')
    coverage = None
    if not params.get('engine') and not params.get('profile'):
        coverage = jobs.aggregate(n=Count('pk'), undecided=Count('pk',filter=Q(identificationoutcome__isnull=True)), unfinished=Count('pk',filter=Q(state__in=['running','queued'])),
                                  failed=Count('pk',filter=Q(state='failed')))
        coverage['unknown'] = coverage['undecided']
    return render(request,'native/diagnostics.html',dict(form=form,total=total,automatic=automatic,
        auto_rate=rate(automatic,total['n']), review_rate=rate(total['held'],total['n']), groups=groups,
        page=page, cause=cause, purpose=purpose, size=size, purposes=totals, pending=pending,
        selection=selection, matching=matching, applied=applied, zone=zone, engines=engines, outcomes=outcomes,
        coverage=coverage, months=months, formats=formats, opportunities=opportunities,
        first_pass=rate(total['first_auto'],total['n']), ranks=ranks, comparable=comparable, agreement=rate(ranks.get('top',0),comparable),
        unknown=ranks.get('unknown',0)))


@login_required
@never_cache
@require_POST
def download(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .diagnostic_export import archive
    from uuid import UUID
    form = Filters({'source':'both', **request.POST.dict()})
    scope = request.POST.get('scope')
    kind = request.POST.get('kind','both')
    if not form.is_valid() or scope not in ('selected','filtered','pending','history','all','successful') or (kind != 'both' and kind not in PURPOSES):
        return HttpResponseBadRequest('Invalid export filters.')
    zone = timezone.get_current_timezone_name()
    if request.POST.get('timezone') != zone:
        return HttpResponse('Reload diagnostics to review the current timezone and dates.', status=409)
    pending = scope in ('pending','filtered','selected')
    filters = dict(canonical(form.cleaned_data), timezone=zone, pending=pending, cause='')
    jobs, first, cases = cohorts(form.cleaned_data)
    if pending:
        cases = cases.filter(state='pending')
    if kind != 'both':
        cases = cases.filter(purpose=kind)
    if scope in ('selected','filtered'):
        reason = request.POST.get('cause','')
        if reason and reason not in CODES:
            return HttpResponseBadRequest('Invalid review reason.')
        filters['cause'] = reason
        if reason:
            cases = cases.filter(cause=reason)
    selection_current = None
    if scope == 'selected':
        try:
            ids = {UUID(value) for value in request.POST.getlist('review')}
            expected, revisions = signing.loads(request.POST.get('diagnostic_selection',''),
                                                 salt=selection_salt(request), max_age=3600)
            submitted = dict(canonical(form.cleaned_data), timezone=zone, cause=reason,
                             purpose='' if kind=='both' else kind, size=int(request.POST.get('size','')))
            if 'inbox' in expected:
                from .reviews import BULK_LIMIT, inbox_listing, inbox_source_condition
                from .review_comparison import TOPICS
                inbox, matching, _ = inbox_listing(expected['inbox'])
                if inbox['state'] != 'pending' or len(ids) > BULK_LIMIT:
                    raise ValueError
                submitted['inbox'] = expected['inbox']
                matching = matching.filter(inbox_source_condition(), job__state='review')
                cases = cases.filter(Exists(Control.objects.filter(pk=1, review_sweeping=False)),
                                     pk__in=matching.values('pk'))
                # Keep the private path query out of shared files.
                filters['inbox_path_filter'] = bool(inbox['q'])
                filters['inbox_topic'] = inbox.get('topic') if inbox.get('topic') in TOPICS else None
            if submitted != expected or any(str(pk) not in revisions for pk in ids):
                raise ValueError
        except (signing.BadSignature, ValueError):
            return HttpResponse('The selection expired or changed. Reload diagnostics and select the reviews again.', status=409)
        if not ids:
            return HttpResponseBadRequest('Select reviews first.')
        # Keep the displayed revisions on the export query as well as the
        # preflight. An archive cannot silently lose a newly resolved case.
        cases = cases.filter(reduce(or_, (Q(pk=pk, updated_at=revisions[str(pk)][0]) for pk in ids)))

        def selection_current(detail):
            # Evaluate a new queryset each time, including source eligibility
            # and the original review filters. Older tokens lack a candidate
            # revision and cannot authorize a detailed selection.
            live = cases.annotate(latest_candidate=candidate_revision() if detail else Value(0))
            fresh = list(live.values_list('pk','purpose','cause','latest_candidate'))
            return len(fresh) == len(ids) and all(
                revisions[str(pk)][1:3] == [purpose, None if 'inbox' in expected else cause]
                and (not detail or revisions[str(pk)][3:] == [revision or 0])
                for pk, purpose, cause, revision in fresh)

        filters['selected_count'] = len(ids)
    if scope == 'successful':
        cases = cases.none()
        first = first.exclude(route='Review')
    elif scope != 'all':
        first = first.none()
    elif 'success' not in request.POST:
        first = first.filter(route='Review')
    return archive(first, cases, filters, scope, kind, request.POST, selection_current=selection_current,
                   source_jobs=jobs if scope=='all' else None)
