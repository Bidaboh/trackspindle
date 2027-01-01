"""Reusable complete provider membership sets, shared without sharing decisions.

Derived cache entries contain a bounded projection of complete, validated
recording browse pages. Exact underlying version certificates are checked
before reuse and under the existing registration lock. No source data,
assignment score, vote or authorization is stored in the shared cache.
"""
from django.utils import timezone
from . import providers, release_pages
from .identification_evidence import digest
from .models import ProviderCache

PROVIDER='musicbrainz-membership-v2'
PAGE_SIZE=100
MAX_RESULTS=2000
FIELDS=('id','status','title','date','country','barcode','release-group','track-count','medium-count','label-info','media')


def projection(row):
    # Preserve every field consumed by membership_priority, excluded_membership
    # and copyright_hint; retain malformed shapes rather than inventing facts.
    compact={k:row[k] for k in FIELDS if k in row}
    media=compact.get('media')
    if isinstance(media,list):
        compact['media']=[{k:( [
            {n:t[n] for n in ('position','length') if n in t} if isinstance(t,dict) else t
            for t in v[k]] if k=='tracks' and isinstance(v[k],list) else v[k])
            for k in ('position','track-count','tracks') if k in v} if isinstance(v,dict) else v for v in media]
    from .discovery_priority import sequence
    signature = sequence(row)
    if signature:
        compact['_sequence'] = signature
    return compact


def params(recording, offset):
    return {'recording':recording,'limit':PAGE_SIZE,'offset':offset}


def cache_key(config,recording):
    return digest([PROVIDER,providers.request_key(config,'release',params(recording,0))[2]])


def inputs_current(config,inputs,*,lock=False):
    from .identity import valid_external_id
    from .provider_frontier import current_certificates
    if not isinstance(inputs,dict):
        return False
    for key,cert in inputs.items():
        if (not isinstance(cert,dict) or cert.get('cache_key')!=key
                or cert.get('resource')!='release' or not isinstance(cert.get('params'),dict)
                or type(cert.get('total')) is not int or not 0<=cert['total']<=MAX_RESULTS):
            return False
        request=cert['params']
        recording=request.get('recording')
        offset=request.get('offset')
        if (not valid_external_id(recording) or type(offset) is not int
                or request!=params(recording,offset)
                or providers.request_key(config,'release',request)[2]!=key):
            return False
    return current_certificates(inputs,lock=lock)


def summary_current(config,summary,*,lock=False):
    """Every required traversal must retain all of its page dependencies."""
    inputs=summary.get('membership_inputs',{})
    observations=summary.get('membership_observations',{})
    if (summary.get('membership_changed') or not isinstance(observations,dict)
            or not inputs_current(config,inputs,lock=lock)):
        return False
    required=set()
    for recording,observation in observations.items():
        if not isinstance(observation,dict):
            return False
        if observation.get('advisory') is True:
            continue
        keys=observation.get('inputs')
        if (observation.get('certified') is not True or not isinstance(keys,list) or not keys
                or len(keys)!=observation.get('pages') or any(not isinstance(k,str)
                or k not in inputs or inputs[k]['params']['recording']!=recording
                or inputs[k]['total']!=observation.get('releases') for k in keys)
                or len(set(keys))!=len(keys)):
            return False
        required.update(keys)
    return required==set(inputs)


def counters(summary):
    return summary.setdefault('membership_reuse',dict(hits=0,built=0,releases_reused=0,
        pages_reused=0,invalidated=0,uncertified=0))


def consume(summary,recording,certificates,*,pages,releases,certified,reused,advisory):
    observations=summary.setdefault('membership_observations',{})
    observation=dict(reused=reused,certified=certified,releases=releases,
                     pages=pages,inputs=sorted(certificates))
    if advisory:
        observations.setdefault(recording,dict(observation,advisory=True))
        return
    observations[recording]=observation
    if not certified:
        # Retain the rows as review leads. A second lookup must never erase
        # the fact that a required traversal failed its freshness check.
        summary['membership_changed']=True
        return
    inputs=summary.setdefault('membership_inputs',{})
    for key,cert in certificates.items():
        prior=inputs.setdefault(key,cert)
        if prior!=cert:
            summary['membership_changed']=True


def complete(config,recording,summary,budget,*,advisory=False):
    from .identity import manifest_key,valid_external_id
    from .provider_frontier import response_certificate
    metrics=counters(summary)
    key=cache_key(config,recording)
    saved=ProviderCache.objects.filter(pk=key,provider=PROVIDER,expires_at__gt=timezone.now()).values_list(
        'response',flat=True).first()
    if isinstance(saved,dict):
        rows=saved.get('rows')
        certs=saved.get('inputs')
        pages=saved.get('pages')
        if (saved.get('version')==2 and saved.get('recording')==recording
                and isinstance(rows,list) and len(rows)<=MAX_RESULTS
                and all(isinstance(r,dict) and valid_external_id(r.get('id')) for r in rows)
                and len({r['id'] for r in rows})==len(rows)
                and isinstance(certs,dict) and type(pages) is int and 0<pages==len(certs)
                and saved.get('projection_digest')==manifest_key([recording,rows,certs])
                and all(isinstance(c,dict) and c.get('total')==len(rows)
                        and isinstance(c.get('params'),dict) and c['params'].get('recording')==recording
                        for c in certs.values())
                and inputs_current(config,certs)):
            if budget[0]<pages:
                raise release_pages.DiscoveryError('Provider page budget exceeded; no partial result')
            budget[0]-=pages
            consume(summary,recording,certs,pages=pages,releases=len(rows),
                    certified=True,reused=True,advisory=advisory)
            metrics['hits']+=1
            metrics['releases_reused']+=len(rows)
            metrics['pages_reused']+=pages
            from . import search_metrics
            search_metrics.count('membership_pages_reused',pages)
            return rows
        metrics['invalidated']+=1
    certificates={}
    expiries=[]
    def fetch(offset,limit):
        request=params(recording,offset)
        sources=[]
        body=providers.get(config,'release',request,sources=sources)
        certificate,expiry=response_certificate(config,'release',request,body,sources)
        if certificate:
            certificates[certificate['cache_key']]=certificate
            expiries.append(expiry)
        return body
    before=budget[0]
    rows=release_pages.complete(fetch,item_key='releases',count_key='release-count',
        offset_key='release-offset',page_size=PAGE_SIZE,max_results=MAX_RESULTS,page_budget=budget)
    pages=before-budget[0]
    certified=len(certificates)==pages and inputs_current(config,certificates)
    consume(summary,recording,certificates,pages=pages,releases=len(rows),
            certified=certified,reused=False,advisory=advisory)
    if certified:
        compact=[projection(row) for row in rows]
        ProviderCache.objects.update_or_create(pk=key,defaults=dict(provider=PROVIDER,
            expires_at=min(expiries),response=dict(version=2,recording=recording,
            rows=compact,projection_digest=manifest_key([recording,compact,certificates]),
            inputs=certificates,pages=pages)))
        metrics['built']+=1
    else:
        metrics['uncertified']+=1
    return rows
