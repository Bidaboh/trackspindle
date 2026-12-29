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

PROVIDER='musicbrainz-membership-v1'
PAGE_SIZE=100
MAX_RESULTS=2000
FIELDS=('id','title','date','country','barcode','release-group','track-count','medium-count','label-info','media')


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
    return compact


def params(recording, offset):
    return {'recording':recording,'limit':PAGE_SIZE,'offset':offset}


def cache_key(config,recording):
    return digest([PROVIDER,providers.request_key(config,'release',params(recording,0))[2]])


def inputs_current(config,inputs,*,lock=False):
    from .provider_frontier import current_certificates
    return (isinstance(inputs,dict) and all(isinstance(v,dict) and v.get('cache_key')==key
        and isinstance(v.get('params'),dict) and v.get('manifest') and v.get('expires')
        and v.get('resource')=='release' and providers.request_key(
        config,'release',v['params'])[2]==key for key,v in inputs.items())
        and current_certificates(inputs,lock=lock))


def counters(summary):
    return summary.setdefault('membership_reuse',dict(hits=0,built=0,releases_reused=0,
        pages_reused=0,invalidated=0,uncertified=0))


def consume(summary,certificates):
    inputs=summary.setdefault('membership_inputs',{})
    for key,cert in certificates.items():
        prior=inputs.setdefault(key,cert)
        if prior!=cert:
            summary['membership_changed']=True


def complete(config,recording,summary,budget):
    from .identity import manifest_key,valid_external_id
    from .provider_frontier import certify_response
    metrics=counters(summary)
    key=cache_key(config,recording)
    saved=ProviderCache.objects.filter(pk=key,provider=PROVIDER,expires_at__gt=timezone.now()).values_list(
        'response',flat=True).first()
    if isinstance(saved,dict):
        rows=saved.get('rows')
        certs=saved.get('inputs')
        pages=saved.get('pages')
        if (saved.get('version')==1 and saved.get('recording')==recording
                and isinstance(rows,list) and len(rows)<=MAX_RESULTS
                and all(isinstance(r,dict) and valid_external_id(r.get('id')) for r in rows)
                and len({r['id'] for r in rows})==len(rows)
                and saved.get('projection_digest')==manifest_key(rows)
                and isinstance(certs,dict) and type(pages) is int and 0<pages==len(certs)
                and inputs_current(config,certs)):
            if budget[0]<pages:
                raise release_pages.DiscoveryError('Provider page budget exceeded; no partial result')
            budget[0]-=pages
            consume(summary,certs)
            summary.setdefault('membership_observations',{})[recording]=dict(reused=True,certified=True,
                releases=len(rows),pages=pages,inputs=sorted(certs))
            metrics['hits']+=1
            metrics['releases_reused']+=len(rows)
            metrics['pages_reused']+=pages
            return rows
        metrics['invalidated']+=1
    certificates={}
    expiries=[]
    def fetch(offset,limit):
        request=params(recording,offset)
        body=providers.get(config,'release',request)
        page_key=providers.request_key(config,'release',request)[2]
        manifest=manifest_key(body)
        expiry=certify_response(page_key,'release',request,manifest)
        if expiry:
            certificates[page_key]=dict(cache_key=page_key,manifest=manifest,expires=expiry.isoformat(),
                                        resource='release',params=request)
            expiries.append(expiry)
        return body
    before=budget[0]
    rows=release_pages.complete(fetch,item_key='releases',count_key='release-count',
        offset_key='release-offset',page_size=PAGE_SIZE,max_results=MAX_RESULTS,page_budget=budget)
    pages=before-budget[0]
    certified=len(certificates)==pages and inputs_current(config,certificates)
    summary.setdefault('membership_observations',{})[recording]=dict(reused=False,certified=certified,
        releases=len(rows),pages=pages,inputs=sorted(certificates))
    if certified:
        compact=[projection(row) for row in rows]
        ProviderCache.objects.update_or_create(pk=key,defaults=dict(provider=PROVIDER,
            expires_at=min(expiries),response=dict(version=1,recording=recording,
            rows=compact,projection_digest=manifest_key(compact),inputs=certificates,pages=pages)))
        consume(summary,certificates)
        metrics['built']+=1
    else:
        # Live complete results may still be compared under the old rules;
        # never persist or reuse uncertified snapshots.
        metrics['uncertified']+=1
    return rows
