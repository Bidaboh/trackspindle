"""Ordering and workload hints only. Never remove a competing placement."""
from . import matching


def sequence(row):
    """A partial recording browse must never stand for a complete tracklist."""
    from .identification_evidence import digest
    media = row.get('media')
    if not isinstance(media,list) or not media or row.get('medium-count',len(media))!=len(media):
        return ''
    order = []
    for disc,medium in enumerate(media,1):
        if not isinstance(medium,dict) or medium.get('position')!=disc:
            return ''
        tracks = medium.get('tracks')
        if not isinstance(tracks,list) or not tracks or medium.get('track-count')!=len(tracks):
            return ''
        for position,track in enumerate(tracks,1):
            if not isinstance(track,dict) or track.get('position')!=position:
                return ''
            recording = track.get('recording')
            if not isinstance(recording,dict) or not isinstance(recording.get('id'),str) or not recording['id']:
                return ''
            order.append((disc,position,recording['id']))
    return digest(order) if len(order)==row.get('track-count') else ''


def hint(row, album):
    group = row.get('release-group')
    group = group if isinstance(group,dict) else {}
    secondary = group.get('secondary-types')
    compilation = isinstance(secondary,list) and 'Compilation' in secondary
    exact = bool(album and matching.discovery_text(row.get('title'))==matching.discovery_text(album))
    official = row.get('status')=='Official'
    # Prefer the source album even when it is itself a compilation.
    rank = (int(not exact), int(compilation and not exact), int(not official),
            int(group.get('primary-type')!='Album'))
    # A partial browse cannot prove equivalence. The group is only a hint
    # for interleaving alternatives of equal priority in a bounded window.
    signature = row.get('_sequence') or sequence(row)
    family = group.get('id')
    return rank, family if isinstance(family,str) and family else row['id'], signature if isinstance(signature,str) else ''


def diverse(ids, hints, priority):
    return order(ids,hints,priority)


def cached_peers(rows, memberships, config, params):
    """Current peer manifests are leads. Each worker still validates the full release."""
    if not rows or not memberships or not rows[0].get('tag_album'):
        return set()
    from . import providers, witness_history
    from .models import ProviderCache
    from django.utils import timezone
    releases = set()
    for row in rows[1:]:
        confirmed = row.get('confirmed')
        if (isinstance(confirmed,(list,tuple)) and len(confirmed)==3 and confirmed[0] in memberships
                and row.get('tag_album')==rows[0]['tag_album'] and witness_history.permits_vote(row)):
            releases.add(confirmed[0])
    if not releases:
        return set()
    keys = {providers.request_key(config,'release/'+rid,params)[2]:rid for rid in releases}
    return {keys[key] for key in ProviderCache.objects.filter(pk__in=keys,provider='musicbrainz',
            expires_at__gt=timezone.now()).values_list('pk',flat=True)}


def productive(options):
    return {(o.get('recording_id'),o.get('disc'),o.get('position')) for o in options
            if o.get('recording_id') and o.get('title_relation')=='same'
            and not any(o.get(k) for k in ('recording_conflict','id_conflict','code_conflict',
                                          'version_conflict','outside_tolerance','context_only'))}


def source_number(tags, key):
    values = tags.get(key)
    if not isinstance(values,(tuple,list)) or len(values)!=1:
        return 0
    value = matching.number_key(values[0])
    return int(value) if value.isascii() and value.isdecimal() and len(value)<=6 else 0


def layout(row, tags):
    """Prefer an explicit fit over unknown, then inconsistent. Never exclude a partial page."""
    disc = source_number(tags,'discnumber') or 1
    discs = source_number(tags,'disctotal')
    total = source_number(tags,'tracktotal')
    number = source_number(tags,'tracknumber')
    media = row.get('media')
    medium = next((v for v in media if isinstance(v,dict) and v.get('position')==disc),{}) if isinstance(media,list) else {}
    local,overall,count = (v if type(v) is int and v>0 else 0 for v in
                           (medium.get('track-count'),row.get('track-count'),row.get('medium-count')))
    if (count and (disc>count or discs and discs!=count)
            or number and (local and number>local or overall and number>overall)):
        return 2
    if total:
        if total in (local,overall):
            return 0
        if local or overall and (count==1 or total>overall):
            return 2
    return 1


def position_fit(row,tags):
    disc=source_number(tags,'discnumber') or 1
    number=source_number(tags,'tracknumber')
    media=row.get('media')
    if not number or not isinstance(media,list):
        return False
    for medium in media:
        if not isinstance(medium,dict) or medium.get('position')!=disc:
            continue
        tracks=medium.get('tracks')
        if isinstance(tracks,list) and any(isinstance(t,dict) and t.get('position')==number for t in tracks):
            return True
    return False


def order(ids, hints, priority):
    """Take one representative per comparable family, then novel sequences, then copies."""
    ranked = []
    families, sequences = set(), set()
    for rid in sorted(set(ids),key=lambda k:(priority(k),hints.get(k, ((),))[0],k)):
        rank,family,signature = hints.get(rid, ((),rid,''))
        tier = priority(rid)
        group = (tier,family)
        duplicate = bool(signature and (tier,signature) in sequences)
        ranked.append((tier,rank,duplicate,group in families,rid))
        families.add(group)
        if signature:
            sequences.add((tier,signature))
    return [item[-1] for item in sorted(ranked)]


def secondary_limit(count, editions, *, anchored, over_budget):
    """Keep all direct evidence. Limit only speculative text namesakes."""
    if count>32 and editions>96 and (over_budget or not anchored):
        return 16
    if count>16 and editions>48 and over_budget:
        return 12
    if count>24 and editions>64 and not anchored:
        return 16
    return None


def cold_limit(config, ordered, layouts, priorities, previous, campaign):
    """Reduce speculative network traffic. Warm results are still compared."""
    if (config.get('IDENTIFY_PROFILE')!='best_match' or config.get('IDENTIFY_SEARCH_EFFORT','standard')!='standard'
            or len(ordered)<=40):
        return 32
    if previous.get('campaign')==campaign and previous.get('dry_windows'):
        return 16
    incompatible = sum(layouts.get(r)==2 or priorities[r][0]>0 for r in ordered)
    return 16 if incompatible*5>=len(ordered)*4 else 32


def album_hint(record, albums):
    releases=record.get('releases')
    return isinstance(releases,list) and any(isinstance(r,dict) and isinstance(r.get('title'),str)
        and matching.discovery_text(r['title']) in albums for r in releases)


def recording_order(keys, seeds, hits, records, albums, duration):
    """Search summaries affect scheduling only. Missing album lists are unknown."""
    hints={}
    for record in records:
        match=album_hint(record,albums)
        length=record.get('length')
        delta=abs(length-duration) if type(length) is int and length>0 and duration else float('inf')
        # Keep the strongest hint across repeated summaries. Within the
        # text-only tier, prioritize plausible timings on the tagged album.
        rank=(not match,delta)
        hints[record['id']]=min(rank,hints.get(record['id'],rank))
    return sorted(keys,key=lambda k:(k not in seeds,k not in hits,-hits.get(k,0),
                                      hints.get(k,(True,float('inf'))),k))


def cold_tail(config, tail):
    """A cache hint can schedule work, never replace membership validation."""
    from . import album_memberships as cache
    keys={cache.cache_key(config,k):k for k in tail}
    warm=cache.ProviderCache.objects.filter(pk__in=keys,provider=cache.PROVIDER,
        expires_at__gt=cache.timezone.now()).values_list('pk',flat=True)
    return set(tail)-{keys[k] for k in warm}


def recording_support(options, summary, hits, tags):
    """Preserve supported recordings on incomplete searches. Never set a winner."""
    if (not summary.get('incomplete') or not summary.get('search_gaps') or summary.get('conflicts')
            or summary.get('temporary_provider') or summary.get('supported_recording')
            or len(hits)!=1 or max(hits.values())<.98):
        return
    rid=next(iter(hits))
    if any(v.lower()!=rid for v in tags.get('musicbrainz_recordingid',())):
        return
    for o in options:
        if (o.get('recording_id')==rid and o.get('unique_acoustic') and o.get('title_relation')=='same'
                and {'title','artist'}<=set(o.get('matched_fields',()))
                and o.get('release_track_delta_ms') in range(1001)
                and o.get('provider_recording_delta_ms') in range(501)
                and not any(o.get(k) for k in ('invalid_identifiers','id_conflict','code_conflict',
                    'recording_conflict','version_conflict','track_isrc_conflict','identifier_disagreement',
                    'review_only_tracklist','manual_lookup','outside_tolerance','context_only'))):
            summary['supported_recording']=dict(recording=rid,position=False,
                reason='The fingerprint, title, artist and timing agree. Edition discovery is incomplete.')
            return
