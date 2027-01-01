"""One PostgreSQL circuit per provider. Only real demand probes recovery."""
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from .identification_evidence import digest
from . import search_metrics

WINDOW = 120
LIMIT = 3
MAX_WAIT = timedelta(hours=2)


def acoustic_gap(data):
    from .acoustid import OUTAGE_CATEGORIES
    hit = data.get('acoustid') or {}
    return (hit.get('status') in ('unavailable','cooldown')
            and hit.get('error_category') in (*OUTAGE_CATEGORIES,'shared_cooldown'))


def scope(lookup):
    if lookup['provider']=='acoustid':
        from .acoustid import revision_id
        return revision_id(lookup['scope'])
    return digest(lookup['scope'])


def until(circuit):
    if circuit.get('open_until'):
        return parse_datetime(circuit['open_until'])


def admit(row, lookup, now):
    """Called with the provider row locked, after ordinary pacing."""
    circuit = row.health.get('circuit') or {}
    if not lookup or not circuit:
        return
    if circuit.get('scope') != scope(lookup):
        from .providers import _current_lookup
        if not _current_lookup(row.provider,lookup):
            # A stale worker cannot reset the pause for newer credentials.
            return max(until(circuit) or now,now+timedelta(seconds=1))
        row.health.pop('circuit',None)
        return
    deadline = until(circuit)
    if not deadline:
        return
    if deadline > now:
        search_metrics.count(row.provider+'_suppressed')
        circuit['suppressed'] = circuit.get('suppressed',0)+1
        row.save(update_fields=['health'])
        return deadline
    # A crashed probe cannot leave the provider permanently closed.
    circuit['probe'] = row.health.get('requests',0)+1
    circuit['open_until'] = (now+timedelta(seconds=max(30,lookup.get('timeout',30)+5))).isoformat()
    search_metrics.count(row.provider+'_probes')
    circuit['probes'] = circuit.get('probes',0)+1


def record(row, health, lookup, status, code, now, current):
    c = dict(row.health.get('circuit') or {})
    if c:
        health['circuit'] = c
    if not current or not lookup.get('reservation') or not lookup.get('source'):
        return
    key = scope(lookup)
    if c.get('scope') != key:
        c = {'scope':key}
    serial = lookup['reservation']
    if serial <= c.get('through',0) or (c.get('probe') and serial != c['probe']):
        return
    is_mb = row.provider=='musicbrainz'
    valid = status=='ok' or (is_mb and code in (400,404))
    if valid:
        if until(c):
            search_metrics.count(row.provider+'_recoveries')
            c['recoveries'] = c.get('recoveries',0)+1
            transaction.on_commit(lambda: wake(row.provider),robust=True)
        health['circuit'] = {k:v for k,v in c.items() if k in
                             ('scope','opened','recoveries','probes','suppressed')}
        health['circuit']['through'] = serial
        return
    if lookup.get('fallback') and (status=='unavailable' or lookup.get('manifest_backup') or code in (500,502,504)):
        # The backup still needs admission. A failed probe can hand off to it.
        if c.pop('probe',None):
            c['open_until']=now.isoformat()
        return
    category = failure_category(lookup,status,code)
    c['category'] = category
    health['circuit'] = c
    now_s = now.timestamp()
    failures = {k:v for k,v in c.get('failures',{}).items() if now_s-v < WINDOW}
    failures[digest(lookup['source'])] = now_s
    c['failures'] = failures
    if not until(c) and len(failures)<LIMIT and category not in ('user_key_required','authentication','rate_limit'):
        return
    if not until(c):
        search_metrics.count(row.provider+'_opened')
        c['opened'] = c.get('opened',0)+1
    c.pop('probe',None)
    c.pop('failures',None)
    c['through'] = health['requests']
    c['backoff'] = min(600,max(60 if category in ('authentication','user_key_required') else 30,
                               2*c.get('backoff',0)))
    c['open_until'] = max(now+timedelta(seconds=c['backoff']),row.next_request).isoformat()


def failure_category(lookup,status,code):
    return lookup.get('error_category') or (
        'authentication' if code in (401,403) else 'rate_limit' if code==429 else
        'server' if code and code>=500 else 'malformed_response' if status=='invalid response'
        else 'connectivity' if status=='unavailable' else 'http_error')


@transaction.atomic
def wake(provider):
    """Shorten only our exact queued poll. Others retain their timed fallback."""
    from .models import Job
    now=timezone.now()
    rows=Job.objects.select_for_update(skip_locked=True).filter(
        state='queued',step='waiting_for_provider',token__isnull=True,worker='',error='',
        available_at__gt=now,result__waiting_provider=provider
    ).order_by('available_at','pk').values_list('pk','available_at','result__provider_poll')[:512]
    ids=[pk for pk,at,expected in rows if at.isoformat()==expected]
    if ids:
        Job.objects.filter(pk__in=ids).update(available_at=now,updated_at=now)


def postpone(job,config):
    """Skip expensive repeat identification while another request is probing."""
    from . import queue
    from .models import ProviderLimit
    provider=job.result['waiting_provider']
    if (config.get('IDENTIFY_MUSICBRAINZ')!='standard' or config.get('IDENTIFY_PROFILE')=='review'
            or provider=='acoustid' and not config.get('IDENTIFY_ACOUSTID')):
        return False
    limit=ProviderLimit.objects.filter(pk=provider).first()
    c=limit.health.get('circuit',{}) if limit else {}
    deadline=until(c)
    end=parse_datetime(job.result.get('provider_deadline',''))
    now=timezone.now()
    if not end or not deadline or min(end,deadline)<=now:
        return False
    if provider=='acoustid':
        from .acoustid import current_revision
        revision=current_revision()
    else:
        from .providers import lookup_context
        revision=scope(lookup_context(provider,config))
    if c.get('scope')!=revision:
        return False
    with transaction.atomic():
        row=queue.owned(job)
        row.available_at=min(end,deadline)
        row.result['provider_poll']=row.available_at.isoformat()
        row.worker=''
        row.retry_baseline=min(row.attempts,row.retry_baseline+1)
        queue.finish_locked(row,'queued',attempt_outcome='provider_wait')
    return True
