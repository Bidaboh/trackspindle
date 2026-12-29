"""Staff-only diagnostic reads. Separate first outcomes from current and historical reviews."""
from datetime import datetime, time, timedelta
from functools import reduce
from operator import or_

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models.functions import TruncMonth
from django.db.models import Case, When, Value, Count, Q, CharField, F
from django.http import HttpResponseForbidden, HttpResponseBadRequest
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe, require_POST

from .diagnostics import RULES, CODES, PROFILES
from .models import Job, Review, IdentificationOutcome, ReviewDecision


class Filters(forms.Form):
    source = forms.ChoiceField(choices=[('raw','Incoming files'),('adopt','Existing library'),('both','Both sources')])
    start = forms.DateField(required=False, label='Job created from', widget=forms.DateInput(attrs={'type':'date'}))
    end = forms.DateField(required=False, label='Through', widget=forms.DateInput(attrs={'type':'date'}))
    engine = forms.IntegerField(required=False, min_value=1, max_value=2147483647, label='Engine version')
    profile = forms.ChoiceField(required=False, choices=[('', 'All profiles')]+[(x,x.capitalize()) for x in PROFILES])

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
    return jobs, first, cases


def classified(cases):
    # Old reviews lack snapshots. Use their own saved reason, never a newer job analysis.
    return cases.annotate(cause=Case(
        When(reason__startswith='Quality', then=Value('QUALITY_REVIEW')),
        When(diagnostic_code__isnull=False, then=F('diagnostic_code')),
        *(When(reduce(or_, (Q(reason__icontains=t) for t in terms)), then=Value(code))
          for code, terms in RULES[1:]),
        default=Value('PLACEMENT_REQUIREMENTS'), output_field=CharField()))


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
    current = classified(cases.filter(state='pending'))
    groups = list(current.values('cause').annotate(n=Count('pk')).order_by('-n','cause'))
    quality = sum(row['n'] for row in groups if row['cause']=='QUALITY_REVIEW')
    pending = sum(row['n'] for row in groups)-quality
    for row in groups:
        row['label'] = row['cause'].replace('_',' ').capitalize()
        row['share'] = rate(row['n'],pending) if row['cause']!='QUALITY_REVIEW' else 'Separate'
    cause = request.GET.get('cause','')
    if cause and cause not in CODES:
        return HttpResponseBadRequest('Unknown review reason.')
    if cause:
        current = current.filter(cause=cause)
    size = request.GET.get('size','25')
    size = int(size) if size in ('25','50','100') else 25
    page = Paginator(current.order_by('-created_at','pk').values('pk','created_at','cause',
        'diagnostic_engine','reason'),size).get_page(request.GET.get('page'))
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
    opportunities = current.exclude(reason__startswith='Quality').aggregate(
        saved=Count('pk',filter=Q(diagnostic__schema=1)),
        exact=Count('pk',filter=Q(diagnostic__lead__isrc_set_match=True)),
        shared=Count('pk',filter=Q(diagnostic__lead__acoustic_class='Shared')),
        ids=Count('pk',filter=Q(diagnostic__lead__recording_match=True,
            diagnostic__lead__placement_match=True, diagnostic__lead__edition_match=True)),
        waiting=Count('pk',filter=Q(diagnostic__lead__assignment_waiting=True)),
        additional=Count('pk',filter=Q(diagnostic__checks__additional__0__isnull=False)))
    manual = ReviewDecision.objects.filter(review_id__in=cases.values('pk'),actor_id__isnull=False,
                                            decision__action='approve')
    ranks = dict(manual.values('decision__original_rank').annotate(n=Count('pk')).values_list('decision__original_rank','n'))
    comparable = sum(ranks.get(k,0) for k in ('top','second','lower'))
    tracked = jobs.filter(pk__in=first.values('job_id'))
    outcomes = tracked.values('identityprogress__outcome').annotate(n=Count('pk')).order_by('-n')
    coverage = None
    if not params.get('engine') and not params.get('profile'):
        coverage = jobs.aggregate(n=Count('pk'), undecided=Count('pk',filter=Q(identificationoutcome__isnull=True)), unfinished=Count('pk',filter=Q(state__in=['running','queued'])),
                                  failed=Count('pk',filter=Q(state='failed')))
        coverage['unknown'] = coverage['undecided']
    return render(request,'native/diagnostics.html',dict(form=form,total=total,automatic=automatic,
        auto_rate=rate(automatic,total['n']), review_rate=rate(total['held'],total['n']), groups=groups,
        page=page, cause=cause, size=size, quality=quality,pending=pending, engines=engines, outcomes=outcomes,
        coverage=coverage, months=months, formats=formats, opportunities=opportunities,
        first_pass=rate(total['first_auto'],total['n']), ranks=ranks, comparable=comparable, agreement=rate(ranks.get('top',0),comparable),
        unknown=sum(ranks.values())-comparable-ranks.get('manual_search',0)))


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
    if not form.is_valid() or scope not in ('selected','filtered','pending','history','all','successful') or kind not in ('both','identity','quality'):
        return HttpResponseBadRequest('Invalid export filters.')
    _, first, cases = cohorts(form.cleaned_data)
    if scope == 'filtered':
        reason = request.POST.get('cause','')
        if reason and reason not in CODES:
            return HttpResponseBadRequest('Invalid review reason.')
        cases = classified(cases.filter(state='pending'))
        if reason:
            cases = cases.filter(cause=reason)
    if scope == 'selected':
        try:
            ids = {UUID(value) for value in request.POST.getlist('review')}
        except ValueError:
            return HttpResponseBadRequest('Invalid selection.')
        if not ids:
            return HttpResponseBadRequest('Select reviews first.')
        cases = cases.filter(pk__in=ids)
    if scope == 'pending':
        cases = cases.filter(state='pending')
    if kind == 'identity':
        cases = cases.exclude(reason__startswith='Quality')
    elif kind == 'quality':
        cases = cases.filter(reason__startswith='Quality')
    if scope == 'successful':
        cases = cases.none()
        first = first.exclude(route='Review')
    elif scope != 'all':
        first = first.none()
    elif 'success' not in request.POST:
        first = first.filter(route='Review')
    return archive(first, cases, form.cleaned_data, scope, kind, request.POST)
