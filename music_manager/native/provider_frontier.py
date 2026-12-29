"""Lease-fenced, source-bound provider acquisition progress.

Completed detail comparisons are reusable *scheduling* observations. Never
reuse their eligibility, score or assignment to authorize a source. Validated
negative certificates are reusable only while their exact cache manifest is current.
Complete deterministic fallback comparisons may be replayed only under an
exact comparison scope and current manifest. All cross-edition decisions run anew.
"""
from django.db import transaction
from django.utils import timezone
from . import identification_policy, providers, queue
from .identification_evidence import digest
from .models import Evidence, IdentificationFrontierItem as Item, ProviderCache


def scope(config, data, mode, release_params):
    # Do not persist credentials, endpoint URLs or source tags in the key.
    # Order and membership result lists are deliberately not part of it.
    _, _, provider = providers.request_key(config, 'release', release_params)
    policy = identification_policy.snapshot(config)
    return digest(dict(version=1, source=data['sha256'], tags=data['tags'],
                       acoustic=data.get('acoustid'), provider=provider,
                       policy=policy, mode=mode))


class Frontier:
    def __init__(self, job, key):
        self.job = job
        self.key = key
        self.rows = {}
        self.cache_expiries = {}
        self.cache_manifests = {}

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
            for key, expiry, manifest in ProviderCache.objects.filter(pk__in=keys,
                provider='musicbrainz',expires_at__gt=timezone.now()).values_list('pk','expires_at','response__manifest_digest'):
                self.cache_expiries[key] = expiry
                self.cache_manifests[key] = manifest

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

    @transaction.atomic
    def record(self, rid, state, *, cache_key='', manifest='', expires=None, reason='', exclusion_scope='', comparison_scope='', comparison=None):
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
        if previous != current:
            Evidence.objects.create(job=row, kind='provider_frontier_v1',
                payload=dict(scope=self.key, provider='musicbrainz', entity='release',
                             release_id=rid, state=state, cache_key=cache_key,
                             manifest_digest=manifest, reason=reason, exclusion_scope=exclusion_scope,
                             expires_at=expires.isoformat() if expires else None,
                             comparison_scope=comparison_scope, comparison_digest=comparison.get('digest'),
                             attempt=row.attempts))

    def compared(self, config, rid, params, manifest, *, comparison_scope='', comparison=None):
        _, _, key = providers.request_key(config, 'release/'+rid, params)
        expiry = certify_cache(key, rid, params, manifest)
        self.record(rid, 'compared' if expiry else 'retryable', cache_key=key,
                    manifest=manifest, expires=expiry, reason='' if expiry else 'cache_expired',
                    comparison_scope=comparison_scope if expiry and comparison else '',
                    comparison=comparison if expiry else None)
        return certificate(self.rows[rid]) if expiry else None


    def reusable_comparisons(self, config, ordered, params, scope):
        from .frontier_comparison import validated, MAX_REUSED, MAX_REUSED_BYTES
        import json
        eligible = [rid for rid in ordered if self.current(rid)
                    and self.rows[rid].comparison_scope==scope
                    and self.rows[rid].cache_key==providers.request_key(config,'release/'+rid,params)[2]]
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
                certificates[rid]=dict(certificate(self.rows[rid]),comparison_scope=scope,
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
                result[rid] = certificate(item)
        return result


MANIFEST_DEFECTS = ('tracklist_shape','invalid_manifest','missing_release')

REASONS = ('barcode','release_group','track','slot_recording','membership')


def exclusion_scope(frontier_scope, seeds, arrangements):
    return digest(dict(version=1,scope=frontier_scope,seeds=sorted(seeds),
                       arrangements=sorted(arrangements)))


def certificate(item):
    return dict(cache_key=item.cache_key,manifest=item.manifest_digest,
                expires=item.expires_at.isoformat(),reason=item.reason,
                scope=item.scope,exclusion_scope=item.exclusion_scope)


def certify_cache(key, rid, params, manifest, *, observed=None):
    """Certify a validated full release manifest."""
    return certify_response(key,'release/'+rid,params,manifest,observed=observed)


def certify_response(key, resource, params, manifest, *, observed=None):
    """Bind the exact validated provider response, including complete browse pages."""
    from .identity import manifest_key
    rows = ProviderCache.objects.filter(pk=key,provider='musicbrainz',expires_at__gt=timezone.now())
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


def current_certificates(certificates, *, lock=False):
    """Reject an expired, replaced or missing cache row; no network I/O."""
    if not certificates:
        return True
    by_key = {v['cache_key']:v for v in certificates.values()}
    if len(by_key) != len(certificates):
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
        for key,manifest,expiry in rows.values_list('pk','response__manifest_digest','expires_at'):
            actual[key] = (manifest,expiry.isoformat())
            earliest = expiry if earliest is None else min(earliest,expiry)
        if any(actual.get(key)!=(by_key[key]['manifest'],by_key[key]['expires']) for key in chunk):
            return False
    return earliest is not None and earliest > timezone.now()
