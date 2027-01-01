"""Fixed vocabulary for provider diagnostics. Do not export provider payloads."""
from collections import Counter
from tempfile import TemporaryFile
from . import acoustid

SERVICES=('acoustid','musicbrainz')
ROUTES=('acoustic_recording','acoustic_album','release_confirmation')
CATEGORIES=acoustid.ERROR_CATEGORIES
TOTALS=tuple(p+'_'+name for p in SERVICES for name in
             ('requests','cache_hits','succeeded','failed','empty','suppressed','probes','opened','recoveries'))


def safe(data):
    if not isinstance(data,dict):
        return {}
    result={}
    if data.get('error_category') in CATEGORIES:
        result['error_category']=data['error_category']
    code=data.get('http_status')
    if type(code) is int and 100<=code<=599:
        result['http_status']=code
    if data.get('source') in ('cache','live','shared'):
        result['source']=data['source']
    if isinstance(data.get('blocked_routes'),list):
        result['blocked_routes']=[r for r in ROUTES if r in data['blocked_routes']]
    if type(data.get('interrupted')) is bool:
        result['interrupted']=data['interrupted']
    return result


def decision(data,group,review):
    from .provider_outage import acoustic_gap
    result=safe(data.get('acoustid'))
    gap=acoustic_gap(data)
    result['interrupted']=bool(review and (gap or group.get('temporary_provider')))
    if result['interrupted']:
        routes=[]
        if gap:
            routes.append('acoustic_recording')
            if group.get('editions'):
                routes.append('acoustic_album')
        if group.get('temporary_provider')=='musicbrainz':
            routes.append('release_confirmation')
        result['blocked_routes']=routes
    return result


def project(row):
    values={k:row[k] for k in TOTALS if type(row.get(k)) is int and row[k]>=0}
    for key,value in row.items():
        if type(value) is not int or value<=0 or not isinstance(key,str):
            continue
        for provider in SERVICES:
            if not key.startswith(provider+'_'):
                continue
            name=key[len(provider)+1:]
            if (name in CATEGORIES or len(name)==8 and name.startswith('http_') and
                    name[-3:].isascii() and name[-3:].isdigit() and 100<=int(name[-3:])<=599):
                values[key]=value
    return values


def report(writer,originals,started):
    from .models import Evidence
    from .search_metrics import KIND
    from django.db.models import Count,Q
    measured=Evidence.objects.filter(job_id__in=originals.values('pk'),kind=KIND,created_at__lte=started,
                                     payload__provider_schema=1)
    writer.files['provider-attempts']=writer.stack.enter_context(TemporaryFile())
    totals=Counter()
    pacing=Counter()
    for job,row in measured.values_list('job_id','payload').iterator(chunk_size=256):
        if type(row.get('attempt')) is not int or row['attempt']<1:
            continue
        values=project(row)
        totals.update(values)
        if row.get('slot_timed')==1:
            timing={k:row[k] for k in ('slot_timed','slot_queue_ms','slot_sleep_ms','slot_queued',
                'slot_ahead','slot_cache_recovery','pacing_ms','joined_ms','variant_leads',
                'membership_leads_deferred','advisory_leads_deferred','cold_window_deferred')
                if type(row.get(k)) is int and row[k]>=0}
            pacing.update(timing)
            values.update(timing)
        writer.put('provider-attempts',dict(job=writer.token('job',job),attempt=row['attempt'],**values))
    missing=Q(identificationoutcome__acoustic__in=['unavailable','cooldown'])
    review=Q(identificationoutcome__route='Review')
    observed=originals.aggregate(
        complete=Count('pk',filter=Q(identificationoutcome__acoustic='complete')),
        unavailable=Count('pk',filter=missing),
        first_reviews_without_lookup=Count('pk',filter=missing & review),
        waiting=Count('pk',filter=Q(step='waiting_for_provider',state='queued')))
    n=observed['complete']+observed['unavailable']
    alerts=[]
    if n>=5 and observed['unavailable']*2>=n:
        alerts.append('widespread_acoustic_gap')
    for p in SERVICES:
        attempts=totals[p+'_requests']
        if attempts>=5 and totals[p+'_failed']*2>=attempts:
            alerts.append(p+'_high_failure_rate')
    if totals['acoustid_user_key_required']:
        alerts.append('acoustid_user_key_required')
    return dict(first_acoustic=observed,network=totals,alerts=alerts,pacing=pacing,
                measured_attempts=writer.counts['provider-attempts'])
