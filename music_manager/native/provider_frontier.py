"""Lease-fenced, source-bound provider acquisition progress.

Completed detail comparisons are reusable *scheduling* observations. Never
reuse their eligibility, score or assignment to authorize a source. Validated
negative certificates are reusable only while their exact cache manifest is current.
Complete deterministic fallback comparisons may be replayed only under an
exact comparison scope and current manifest. All cross-edition decisions run anew.
"""
from django.db import transaction
from django.utils import timezone
from . import providers, queue, release_pages
from .identification_evidence import digest
from .models import Evidence, IdentificationFrontierItem as Item, ProviderCache


def scope(config, data, mode, release_params):
    from .frontier_comparison import acoustic_input, comparison_policy
    # Do not persist credentials, endpoint URLs or source tags in the key.
    # Order and membership result lists are deliberately not part of it.
    _, _, provider = providers.request_key(config, 'release', release_params)
    policy = comparison_policy(config)
    return digest(dict(version=1, source=data['sha256'], tags=data['tags'],
                       acoustic=acoustic_input(data.get('acoustid')), provider=provider,
                       policy=policy, mode=mode))


class Frontier:
    def __init__(self, job, key):
        self.job = job
        self.key = key
        self.rows = {}
        self.cache_expiries = {}
        self.cache_manifests = {}
        self.cache_origins = {}
        self.invalidations = {}

    def discover(self, ordered):
        # Discovery is already bounded by provider page budgets. Batches avoid
        # giant INSERT statements and do not hold locks during provider I/O.
        for start in range(0, len(ordered), 500):
            chunk = ordered[start:start+500]
            with transaction.atomic():
                row = queue.owned(self.job)
                existing = {str(rid) for rid in Item.objects.filter(job=row,scope=self.key,
                    release_id__in=chunk).values_list('release_id',flat=True)}
                Item.objects.bulk_create([Item(job=row, scope=self.key, release_id=rid)
                                          for rid in chunk if rid not in existing], ignore_conflicts=True)
            keys = []
            for item in Item.objects.filter(job_id=self.job.pk, scope=self.key,
                                            release_id__in=chunk).defer('comparison').iterator(chunk_size=500):
                self.rows[str(item.release_id)] = item
                if item.cache_key:
                    keys.append(item.cache_key)
            for key, expiry, manifest, origin in ProviderCache.objects.filter(pk__in=keys,
                provider='musicbrainz',expires_at__gt=timezone.now(),response__music_manager_cache=1,
                response__origin__in=release_pages.ORIGINS).values_list('pk','expires_at','response__manifest_digest','response__origin'):
                self.cache_expiries[key] = expiry
                self.cache_manifests[key] = manifest
                self.cache_origins[key] = origin

    def current(self, rid):
        item = self.rows[rid]
        return (item.state == 'compared' and item.expires_at is not None
                and item.expires_at > timezone.now()
                and self.cache_expiries.get(item.cache_key)==item.expires_at
                and self.cache_manifests.get(item.cache_key)==item.manifest_digest)

    def window(self, ordered, excluded, limit, room):
        available = [rid for rid in ordered if not excluded.get(rid)]
        # A permanently unavailable detail must not starve the next fresh
        # release. First visit untouched IDs, then oldest retryable attempts.
        unfinished = [rid for rid in available if not self.current(rid)]
        unfinished.sort(key=lambda rid: (self.rows[rid].state == 'unresolved' and
            self.rows[rid].reason in MANIFEST_DEFECTS, self.rows[rid].last_attempt))
        fresh = unfinished[:limit]
        completed = [rid for rid in available if self.current(rid)]
        completed.sort(key=lambda rid:self.rows[rid].last_attempt)
        replay = completed[:max(0, room-len(fresh))]
        return fresh, replay, len(completed), len(unfinished)

    def adaptive_window(self,config,ordered,excluded,params,room,*,recheck=False,campaign=None,cold_limit=32):
        """Spend at most 32 fresh lookups. Extra comparisons are cache-only."""
        from .identification_wait import allowance
        size=min(room,allowance(config,self.job,campaign))
        fresh,replay,done,remaining=self.window(ordered,excluded,size,size)
        cached=set()
        if len(fresh)>cold_limit:
            # Backfill unused slots from a bounded cache-only lookahead.
            extra=[]
            if cold_limit<32 and remaining>size:
                extra=self.window(ordered,excluded,size+64,0)[0][size:]
            keys={providers.request_key(config,'release/'+rid,params)[2]:rid for rid in fresh+extra}
            present={keys[k] for k in ProviderCache.objects.filter(pk__in=keys,provider='musicbrainz',
                expires_at__gt=timezone.now()).values_list('pk',flat=True)}
            cold=[rid for rid in fresh if rid not in present]
            allowed=set(cold[:cold_limit])
            from . import search_metrics
            search_metrics.count('cold_window_deferred',len(cold)-len(allowed))
            fresh=[rid for rid in fresh if rid in allowed or rid in present]
            # The normal window may still refresh stale entries. Beyond
            # that window a racing expiry must not turn into extra traffic.
            warm=[rid for rid in fresh if rid in present]
            cached=set(warm[cold_limit-len(allowed):])
            fill=[rid for rid in extra if rid in present][:size-len(fresh)-len(replay)]
            fresh.extend(fill)
            cached.update(fill)
        if recheck and size:
            # Stale album scores are never votes. Recompute up to one
            # additional normal window from current release cache only,
            # without using the fresh acquisition allowance or extra I/O.
            budget=min(done,room-len(fresh),len(replay)+32)
            if budget>len(replay):
                completed=[rid for rid in ordered if not excluded.get(rid) and self.current(rid)]
                completed.sort(key=lambda rid:self.rows[rid].last_attempt)
                replay=completed[:budget]
        return fresh,replay,done,remaining,cached

    @transaction.atomic
    def record(self, rid, state, *, cache_key='', manifest='', expires=None, origin=None, reason='', exclusion_scope='', comparison_scope='', comparison=None):
        row = queue.owned(self.job)
        item = Item.objects.select_for_update().get(job=row, scope=self.key, release_id=rid)
        comparison = comparison or {}
        # Keep transition comparison separate from model-field assignment.
        # The evidence signature includes a digest, not the comparison JSON.
        def transition(item):
            return (item.state, item.cache_key, item.manifest_digest, item.reason,
                    item.expires_at, item.exclusion_scope, item.comparison_scope,
                    item.comparison.get('digest'))
        previous = transition(item)
        item.state = state
        item.cache_key = cache_key
        item.manifest_digest = manifest
        item.reason = reason
        item.expires_at = expires
        item.exclusion_scope = exclusion_scope
        item.comparison_scope = comparison_scope
        item.comparison = comparison
        current = transition(item)
        item.last_attempt = row.attempts
        item.save(update_fields=['state','cache_key','manifest_digest','reason','expires_at',
                                 'last_attempt','exclusion_scope','comparison_scope','comparison','updated_at'])
        self.rows[rid] = item
        if cache_key and expires:
            self.cache_expiries[cache_key] = expires
            self.cache_manifests[cache_key] = manifest
            self.cache_origins[cache_key] = origin
        if previous != current:
            Evidence.objects.create(job=row, kind='provider_frontier_v1',
                payload=dict(scope=self.key, provider='musicbrainz', entity='release',
                             release_id=rid, state=state, cache_key=cache_key,origin=origin,
                             manifest_digest=manifest, reason=reason, exclusion_scope=exclusion_scope,
                             expires_at=expires.isoformat() if expires else None,
                             comparison_scope=comparison_scope, comparison_digest=comparison.get('digest'),
                             attempt=row.attempts))

    def compared(self, config, rid, params, manifest, *, origin, expiry, comparison_scope='', comparison=None):
        _, _, key = providers.request_key(config, 'release/'+rid, params)
        self.record(rid, 'compared' if expiry else 'retryable', cache_key=key,
                    manifest=manifest, expires=expiry, origin=origin, reason='' if expiry else 'cache_expired',
                    comparison_scope=comparison_scope if expiry and comparison else '',
                    comparison=comparison if expiry else None)
        return certificate(self.rows[rid],origin) if expiry and origin in release_pages.ORIGINS else None


    def reusable_comparisons(self, config, ordered, params, scope):
        from .frontier_comparison import validated, MAX_REUSED, MAX_REUSED_BYTES
        import json
        from collections import Counter
        eligible=[]
        reasons=Counter()
        for rid in ordered:
            item=self.rows[rid]
            if item.state!='compared':
                continue
            if item.cache_key!=providers.request_key(config,'release/'+rid,params)[2]:
                reasons['changed_request']+=1
            elif item.cache_key in self.cache_manifests and self.cache_manifests[item.cache_key]!=item.manifest_digest:
                reasons['changed_manifest']+=1
            elif not self.current(rid):
                reasons['expired_cache']+=1
            elif not item.comparison_scope:
                reasons['missing_projection']+=1
            elif item.comparison_scope!=scope:
                reasons['changed_inputs']+=1
            else:
                eligible.append(rid)
        self.invalidations=dict(reasons)
        found,certificates={},{}
        used=0
        for start in range(0,len(eligible),32):
            if len(found)>=MAX_REUSED or used>=MAX_REUSED_BYTES:
                break
            chunk=eligible[start:start+32]
            payloads={str(rid):payload for rid,payload in Item.objects.filter(
                job_id=self.job.pk,scope=self.key,comparison_scope=scope,
                release_id__in=chunk,state='compared').values_list('release_id','comparison')}
            for rid in chunk:
                payload=payloads.get(rid)
                result=validated(rid,scope,self.rows[rid].manifest_digest,payload)
                if result is None:
                    continue
                size=len(json.dumps(payload,separators=(',',':')).encode())
                if len(found)>=MAX_REUSED or used+size>MAX_REUSED_BYTES:
                    continue
                found[rid]=result
                item=self.rows[rid]
                certificates[rid]=dict(certificate(item,self.cache_origins[item.cache_key]),comparison_scope=scope,
                    comparison_digest=payload['digest'],reused=True)
                used+=size
        if not current_certificates(certificates):
            return {},{},len(eligible),0
        return found,certificates,len(eligible)-len(found),used

    def reusable(self, config, ordered, params, proof_scope, arrangement):
        result = {}
        for rid in ordered:
            item = self.rows[rid]
            if (rid not in arrangement and item.state == 'excluded'
                    and item.exclusion_scope == proof_scope and item.reason in REASONS
                    and item.cache_key == providers.request_key(config,'release/'+rid,params)[2]
                    and item.manifest_digest and item.expires_at
                    and self.cache_expiries.get(item.cache_key) == item.expires_at
                    and self.cache_manifests.get(item.cache_key) == item.manifest_digest
                    and item.expires_at > timezone.now()):
                result[rid] = certificate(item,self.cache_origins[item.cache_key])
        return result


MANIFEST_DEFECTS = ('tracklist_shape','invalid_manifest','missing_release')

REASONS = ('barcode','release_group','track','slot_recording','membership')


def exclusion_scope(frontier_scope, seeds, arrangements):
    # v1 could exclude a release before checking every advertised slot.
    return digest(dict(version=2,scope=frontier_scope,seeds=sorted(seeds),
                       arrangements=sorted(arrangements)))


def certificate(item,origin):
    return dict(cache_key=item.cache_key,manifest=item.manifest_digest,
                expires=item.expires_at.isoformat(),reason=item.reason,origin=origin,
                scope=item.scope,exclusion_scope=item.exclusion_scope)


def certify_cache(key, rid, params, manifest, *, observed=None):
    """Certify a validated full release manifest."""
    return certify_response(key,'release/'+rid,params,manifest,observed=observed)


def certify_response(key, resource, params, manifest, *, observed=None, origin=None):
    """Bind the exact validated provider response, including complete browse pages."""
    from .identity import manifest_key
    rows = ProviderCache.objects.filter(pk=key,provider='musicbrainz',expires_at__gt=timezone.now())
    if '/' not in resource or origin is not None:
        if origin not in release_pages.ORIGINS:
            return None
        rows = rows.filter(response__music_manager_cache=1,response__origin=origin)
    if observed is None:
        # Newly fetched details already have an internally stamped digest.
        # Avoid transferring a full manifest again on the ordinary path.
        expiry = rows.filter(response__manifest_digest=manifest).values_list('expires_at',flat=True).first()
        if expiry:
            return expiry
        observed = rows.values_list('response','expires_at').first()
    if not observed:
        return None
    original, expiry = observed
    wrapped = isinstance(original,dict) and original.get('music_manager_cache') == 1
    if origin is not None and (not wrapped or original.get('origin')!=origin):
        return None
    body = original.get('body') if wrapped else original
    if not providers.valid_response(body,resource,params) or manifest_key(body) != manifest:
        return None
    envelope = dict(original) if wrapped else dict(music_manager_cache=1,origin='',body=body)
    if envelope.get('manifest_digest') != manifest:
        envelope['manifest_digest'] = manifest
        if not rows.filter(expires_at=expiry,response=original).update(response=envelope):
            return None
    elif not rows.filter(expires_at=expiry,response__manifest_digest=manifest).exists():
        return None
    return expiry


def response_certificate(config,resource,params,body,sources,*,require_origin=False):
    """Bind a detail or browse response to the cache entry that supplied it."""
    from .identity import manifest_key
    key=providers.request_key(config,resource,params)[2]
    manifest=manifest_key(body)
    paged='/' not in resource
    origin=release_pages.origin(sources)
    if (paged or require_origin) and not origin:
        return None,None
    expiry=certify_response(key,resource,params,manifest,origin=origin)
    # The same request can be refreshed with identical bytes. Bind this
    # traversal to the version actually returned, not a later expiry.
    if not expiry or (sources and sources[0].get('expires_at')!=expiry.isoformat()):
        return None,None
    certificate=dict(cache_key=key,manifest=manifest,expires=expiry.isoformat(),
                     resource=resource,params=dict(providers.canonical_params(resource,params)))
    if origin:
        certificate['origin']=origin
    if paged:
        count='count' if 'query' in params else resource+'-count'
        certificate.update(rows=len(body[resource+'s']),total=body[count])
    return certificate,expiry


def retain_response(config,summary,resource,params,body,sources):
    """Remember decision inputs as they arrive, including zero-result pages."""
    cert,expiry=response_certificate(config,resource,params,body,sources,require_origin=True)
    if not cert or summary.setdefault('discovery_inputs',{}).setdefault(cert['cache_key'],cert)!=cert:
        # An identical request observed twice must not silently replace
        # the first version, even if its result was an empty set.
        summary['discovery_changed']=True
        return None
    return expiry


def discovery_get(config,resource,params,summary,*,sources=None):
    trace=[] if sources is None else sources
    body=providers.get(config,resource,params,sources=trace)
    if summary is not None:
        retain_response(config,summary,resource,params,body,trace)
    return body


def discovery_current(config,summary,*,lock=False):
    """Rebuild each request in the active endpoint scope, including search terms."""
    inputs=summary.get('discovery_inputs')
    if not inputs or not isinstance(inputs,dict) or summary.get('discovery_changed'):
        return False
    for key,cert in inputs.items():
        if (not isinstance(cert,dict) or cert.get('cache_key')!=key
                or cert.get('origin') not in release_pages.ORIGINS
                or not isinstance(cert.get('resource'),str) or not cert['resource']
                or not isinstance(cert.get('params'),dict)
                or providers.request_key(config,cert['resource'],cert['params'])[2]!=key):
            return False
    return current_certificates(inputs,lock=lock)


def complete_browses(certificates):
    """Recheck each independent browse from offset zero to its exact end."""
    groups={}
    for cert in certificates:
        resource=cert.get('resource','')
        if not resource or '/' in resource:
            continue
        params=cert.get('params')
        if (resource not in ('release','recording','artist') or not isinstance(params,dict)
                or type(params.get('offset')) is not int or type(params.get('limit')) is not int
                or params['limit']<=0 or cert.get('origin') not in release_pages.ORIGINS
                or type(cert.get('total')) is not int or type(cert.get('rows')) is not int
                or not 0<=cert['rows']<=params['limit'] or not cert['rows'] and cert['total']!=0):
            return False
        scope=digest([resource,{k:v for k,v in params.items() if k!='offset'}])
        groups.setdefault(scope,[]).append(cert)
    for pages in groups.values():
        offset=0
        for page in sorted(pages,key=lambda p:p['params']['offset']):
            if (page['params']['offset']!=offset or page['origin']!=pages[0]['origin']
                    or page['total']!=pages[0]['total']):
                return False
            offset+=page['rows']
        if offset!=pages[0]['total']:
            return False
    return True


def current_certificates(certificates, *, lock=False):
    """Reject an expired, replaced or missing cache row; no network I/O."""
    if not certificates:
        return True
    if not isinstance(certificates,dict) or any(not isinstance(v,dict)
            or not all(isinstance(v.get(k),str) and v[k] for k in ('cache_key','manifest','expires'))
            or ('origin' in v and v['origin'] not in release_pages.ORIGINS)
            or not isinstance(v.get('resource',''),str) for v in certificates.values()):
        return False
    by_key = {v['cache_key']:v for v in certificates.values()}
    if len(by_key) != len(certificates) or not complete_browses(by_key.values()):
        return False
    now = timezone.now()
    keys = sorted(by_key)
    earliest = None
    for start in range(0,len(keys),500):
        chunk = keys[start:start+500]
        rows = ProviderCache.objects.filter(pk__in=chunk,provider='musicbrainz',
                                             expires_at__gt=now).order_by('pk')
        if lock:
            rows = rows.select_for_update()
        actual = {}
        fields=('pk','response__manifest_digest','expires_at')
        if any('origin' in by_key[k] for k in chunk):
            fields+=('response__music_manager_cache','response__origin')
        for key,manifest,expiry,*source in rows.values_list(*fields):
            if 'origin' in by_key[key] and source!=[1,by_key[key]['origin']]:
                return False
            actual[key] = (manifest,expiry.isoformat())
            earliest = expiry if earliest is None else min(earliest,expiry)
        if any(actual.get(key)!=(by_key[key]['manifest'],by_key[key]['expires']) for key in chunk):
            return False
    return earliest is not None and earliest > timezone.now()
