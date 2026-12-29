"""Staff-only, read-only comparisons. Never invoke workers, providers or live settings."""
from collections import Counter

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from . import diagnostics, identification_policy as policy
from .decision_checks import acoustic_requirement, combined_trial, measured, profile_trial, recommended_trial, score_trial, timing_change
from .diagnostic_views import Filters, cohorts
from .models import Job, ReviewCandidate, ReviewDecision
from .review_comparison import RANKING


class Simulation(Filters):
    population = forms.ChoiceField(choices=[
        ('pending','Pending identity reviews'), ('first','First decisions'),
        ('success','First automatic placements'), ('manual','Manual approval events')])
    proposed = forms.ChoiceField(label='Proposed profile', choices=tuple(policy.CHOICES['IDENTIFY_PROFILE'].items()))
    maximum = forms.IntegerField(label='Target limit (ms)', min_value=0, max_value=1000)
    advantage = forms.IntegerField(label='Minimum advantage (ms)', min_value=0, max_value=5000)
    minimum = forms.IntegerField(label='Score cutoff', min_value=0, max_value=100)
    size = forms.TypedChoiceField(label='Rows per page', coerce=int, choices=[(n,n) for n in (25,50,100,200)])


def obj(value):
    return value if isinstance(value, dict) else {}


def placement(item):
    try:
        key = diagnostics.position(obj(item))
        if key and all(isinstance(v,str) for v in key):
            return key
    except AttributeError:
        pass
    return None


def leaders(ids):
    # Keep constant state per review even when a large edition has many suggestions.
    result = {}
    rows = ReviewCandidate.objects.filter(review_id__in=ids).order_by('review_id', *RANKING)
    for rid, evidence, score in rows.values_list('review_id','evidence','score').iterator(chunk_size=100):
        item = obj(evidence)
        if item.get('manual_lookup') or item.get('method') in ('manual_local','manual_catalog'):
            continue
        key = placement(item)
        if not key or not measured(score):
            continue
        leader = result.setdefault(rid, dict(key=key, score=score, tied=False, item=item))
        if score == leader['score'] and key != leader['key']:
            leader['tied'] = True
    return result


def comparison(proposal, approved):
    if not proposal or not approved:
        return 'Unknown'
    if proposal == approved:
        return 'Agrees'
    if proposal[0] != approved[0]:
        return 'Different reference types'
    if proposal[0] == 'provider' and proposal[1] != approved[1]:
        return 'Different edition'
    return 'Different placement'


def timing(facts, params):
    proof = obj(facts.get('comparison'))
    if not proof.get('target'):
        return 'Unavailable'
    settings = obj(obj(facts.get('replay')).get('settings'))
    scores = obj(facts.get('acoustic'))
    minimum = settings.get('IDENTIFY_ACOUSTID_MIN')
    # Legacy evidence lacks original thresholds. Require every saved hit as a precaution.
    if measured(minimum) and settings.get('IDENTIFY_ACOUSTID') is True:
        scores = {mid:s for mid,s in scores.items() if measured(s) and s >= minimum/100}
    try:
        return timing_change(proof, scores, params['maximum'], params['advantage'])
    except (KeyError, TypeError, AttributeError):
        return 'Incomplete comparison'


def profile_result(facts, first, params, automatic):
    legacy = first.gates if first else None
    result = profile_trial(facts.get('replay'), legacy, params['proposed'], automatic)
    if not legacy or result[0] != 'Partial history':
        return result
    # Legacy GateInput can illustrate the proposed profile only. The stage at which
    # the job stopped, settings and original placement guards cannot be inferred.
    try:
        config = {**policy.snapshot({}), 'IDENTIFY_PROFILE':params['proposed']}
        reason = policy.review_reason(config, **legacy)
        return ('Partial hold' if reason else 'Partial pass',
                reason or 'Only the profile check passed under default settings.', None)
    except (KeyError, TypeError, AttributeError, ValueError, IndexError):
        return 'Unavailable', 'Incompatible legacy profile inputs.', None


def report(records, params):
    quick = params.get('recommended',False)
    manual = params['population'] == 'manual'
    first = params['population'] in ('first','success')
    cases = [] if first else [r.review if manual else r for r in records]
    ranked = leaders({r.pk for r in cases}) if cases and not quick else {}
    pending_jobs = [r.job_id for r in cases if r.state == 'pending' and not r.diagnostic]
    # Fetch both projections in one statement, bound to the pending review ID.
    linked = {(jid,str(rid)):(obj(proof),raw)
              for jid,rid,proof,raw in Job.objects.filter(pk__in=pending_jobs).values_list(
                  'pk','result__review_id','result__analysis__album_context__acoustic_comparison',
                  'result__analysis__acoustid')}
    rows = []
    totals = {name:Counter() for name in ('Profile check','Combined evidence','Without exceptions','Recording timing','Score scenario','Manual comparison','Require complete lookup')}
    for event in records:
        row = event.review if manual else event
        facts = obj(row.diagnostic)
        automatic = first and row.route != 'Review'
        source = ('Snapshot v1' if obj(facts.get('replay')).get('version') == 1 else
                  'Older observation' if facts else 'Legacy inputs' if first and row.gates else 'No snapshot')
        if not first and not manual and not facts and (row.job_id,str(row.pk)) in linked:
            from .acoustid import evidence
            proof, raw = linked[row.job_id,str(row.pk)]
            facts = dict(comparison=proof, acoustic=evidence(raw)['scores'])
            source = 'Linked pending analysis'
        status, detail, proposal = profile_result(facts, row if first else None, params, automatic)
        timing_result = timing(facts, params)
        trial = combined_trial(facts, timing_result, params['proposed'])
        if quick:
            trial = recommended_trial(facts,timing_result,trial)
            if trial == 'Outside shared comparison':
                trial = 'Profile would pass · inspect other checks' if status=='New profile pass' else 'Inspect original decision'
        totals['Combined evidence'][trial] += 1
        saved = obj(facts.get('lead'))
        details = [label for key,label in diagnostics.SEARCH_GAPS.items()
                   if key in obj(facts.get('search_gaps'))]
        territory = facts.get('territory_check')
        if territory:
            details.append('Country comparison · ' + str(territory).replace('_',' '))
        # A stricter counterfactual withdraws individual exceptions from saved
        # decisions. No inference about alternative candidates or older data.
        if automatic:
            dependencies = [label for key,label in (
                ('album_supported','Independent album timing'),
                ('whole_release_total','Album-wide count'), ('single_without_hit','Single without acoustic hit'),
                ('repeated_guest','Repeated guest credit'), ('remix_exception','Remix description'))
                if saved.get(key) is True]
            if territory == 'equivalent' and saved.get('country_equivalent') is True:
                dependencies.append('Country equivalence')
            if dependencies:
                details.append('Would require review without · ' + ', '.join(dependencies))
                totals['Without exceptions'].update(dependencies)
        totals['Profile check'][status] += 1
        totals['Recording timing'][timing_result] += 1
        lookup = acoustic_requirement(row.acoustic) if automatic else ''
        if lookup:
            totals['Require complete lookup'][lookup] += 1
        score_result = 'No ranked list'
        note = ''
        matches = []
        if not first and not quick:
            leader = ranked.get(row.pk,{})
            score_result = score_trial(leader.get('score'),leader.get('tied'),params['minimum'])
            totals['Score scenario'][score_result] += 1
            if leader:
                item = leader['item']
                checks = diagnostics.checks(item)
                warnings = [v.replace('_',' ').lower() for values in checks.values() for v in values]
                if item.get('slot_check') == 'unopposed':
                    warnings.append('no competing file in the tagged position')
                if item.get('eligible') is not True:
                    warnings.append('eligibility unconfirmed')
                note = f"{leader['score']:g} · " + (', '.join(warnings) or 'Check the original review reason')
            if manual:
                decision = obj(event.decision)
                approved = placement(decision.get('candidate'))
                if trial == 'Would recheck assignment':
                    matches.append('Combined evidence · ' + comparison(placement(saved), approved))
                if proposal:
                    matches.append('Profile · ' + comparison(proposal, approved))
                if score_result == 'Proposed leader':
                    matches.append('Score · ' + comparison(leader['key'], approved))
                if not matches:
                    matches.append('No comparable proposal')
                totals['Manual comparison'].update(matches)
        rows.append(dict(lookup=lookup,job=row.job_id, date=event.created_at, source=source,
                         engine=row.diagnostic_engine, original=row.route if first else
                         'Manual approval' if manual else 'Pending review',
                         reason=row.reason, result=status, detail=detail, timing=timing_result,
                         trial=trial, evidence=details, score=score_result, note=note, matches=matches,
                         revised=first and row.revised))
    if quick:
        totals = {'Evidence to review':totals['Combined evidence']}
    return rows, [(name, list(count.items())) for name,count in totals.items() if count]


@login_required
@never_cache
@require_safe
def simulation(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    quick = request.GET.get('preset') == 'recommended' or not (set(request.GET)-{'page'})
    options = {} if quick else request.GET.dict()
    form = Simulation({'source':'raw','population':'pending','proposed':'balanced',
                       'maximum':250,'advantage':1000,'minimum':99,'size':100, **options})
    context = dict(form=form, recommended=quick)
    if not form.is_valid():
        return render(request,'native/simulation.html',context,status=400)
    params = form.cleaned_data
    _, first, cases = cohorts(params)
    cases = cases.exclude(reason__startswith='Quality').exclude(diagnostic_code='QUALITY_REVIEW')
    population = params['population']
    if population == 'manual':
        query = ReviewDecision.objects.filter(review_id__in=cases.values('pk'),actor_id__isnull=False,
                                              decision__action='approve').select_related('review')
    elif population == 'pending':
        query = cases.filter(state='pending')
    else:
        query = first.exclude(route='Review') if population=='success' else first
    page = Paginator(query.order_by('-created_at','-pk'),params['size']).get_page(request.GET.get('page'))
    rows, totals = report(list(page),dict(params,recommended=quick))
    return render(request,'native/simulation.html',dict(context,page=page,rows=rows,totals=totals,
                  ranked=not quick and population in ('manual','pending'),manual=population=='manual'))
