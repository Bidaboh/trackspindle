"""Provider evidence and conservative release placement; internal UUID registration."""
from functools import lru_cache
import uuid
import hashlib
import json
from urllib.error import HTTPError
from django.db import connection, transaction
from . import credit_comparison, identification_policy, edition_evidence, album_consensus, identification_routes as routes, disc_evidence, track_assignment, identifiers, providers, matching as m, release_pages
from .models import Album, Artist, ArtistAlias, Edition, ExternalIdentity, Recording, Track
from .catalog_manifest import artist, register_tracks
from .edition_date import observe as observe_date, valid_date, valid_territory, unresolved as unresolved_date, unresolved_rival

def valid_id(value):
    return str(uuid.UUID(str(value)))

def first(tags,key):
    return (tags.get(key) or [''])[0]

class ReleaseEvidenceError(providers.InvalidResponse):
    """A release cannot safely supply a complete registration manifest."""


class SelectedPlacementError(ValueError):
    """The selected external placement changed before registration."""


REJECTION_REASONS = frozenset({
    'Release not found',
    'Invalid or mismatched provider response',
    'Incomplete release detail',
    'Incomplete or inconsistent release tracklist',
    'Invalid release track position',
    'Invalid release track or recording identifier',
    'Duplicate release track identifier',
    'Invalid release metadata',
    'Nonconsecutive release track positions',
    'Nonconsecutive disc positions',
    'Inconsistent release count or offset',
    'Selected placement changed or disappeared',
})


def record_rejection(rejections, release_id, reason):
    if rejections is not None:
        item = {'release_id': valid_id(release_id), 'reason': reason}
        if reason in REJECTION_REASONS and item not in rejections:
            rejections.append(item)


def valid_external_id(value):
    try:
        return isinstance(value, str) and valid_id(value) == value
    except (ValueError, TypeError, AttributeError):
        return False


def manifest_key(release):
    return hashlib.sha256(json.dumps(release,sort_keys=True,separators=(',',':')).encode()).hexdigest()


RELEASE_PARAMS = {'inc':'artist-credits+recordings+release-groups+media+labels+isrcs+discids'}
RECORDING_ROWS_NOTICE = 'Recording search was incomplete. Compare available placements or search by release ID.'


def release_detail(config,rid,*,cache_only=False,sources=None):
    # Both provider paths enforce validate_release for this full detail request
    # before returning a body, including when joining an in-flight lookup.
    rid = valid_id(rid)
    resource = 'release/'+rid
    params = RELEASE_PARAMS
    if cache_only:
        _,_,key = providers.request_key(config,resource,params)
        return providers.cached_response(key,resource,params,sources)
    try:
        return providers.get(config,resource,params,sources=sources)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def validate_release(d,rid):
    # Validate a whole release, not just the track being considered. An empty
    # or partial medium cannot establish an album's complete expected list.
    if not isinstance(d,dict) or d.get('id') != rid or not isinstance(d.get('media'),list) or not d['media']:
        raise ReleaseEvidenceError('Incomplete release detail')
    def text(value, required=False):
        return isinstance(value,str) and (bool(value.strip()) or not required) or (value is None and not required)
    def credit(value):
        if value is None:
            return True
        if not isinstance(value,list):
            return False
        for entry in value:
            if isinstance(entry,str):
                continue
            if not isinstance(entry,dict):
                return False
            artist = entry.get('artist',{})
            if not isinstance(artist,dict) or not text(entry.get('name')) or not text(entry.get('joinphrase','')) or entry.get('joinphrase') is None or not text(artist.get('name')) or (not entry.get('name') and artist.get('name','') is None):
                return False
            if artist.get('id') is not None and not valid_external_id(artist['id']):
                return False
        return True
    def length(value):
        return value is None or (type(value) is int and 0 <= value < 2**31)
    def declared(row, key, expected):
        if key in row and (type(row[key]) is not int or row[key] != expected):
            raise ReleaseEvidenceError('Inconsistent release count or offset')
    for field in ('medium-count','media-count'):
        declared(d,field,len(d['media']))
    for field in ('medium-offset','media-offset','track-offset'):
        declared(d,field,0)
    group=d.get('release-group')
    if (not text(d.get('title'),True) or not isinstance(group,dict) or not valid_external_id(group.get('id'))
            or not text(group.get('title')) or not text(d.get('date')) or not text(d.get('country')) or not credit(d.get('artist-credit'))):
        raise ReleaseEvidenceError('Invalid release metadata')
    positions=set()
    track_ids=set()
    for medium in d['media']:
        if not isinstance(medium,dict):
            raise ReleaseEvidenceError('Incomplete or inconsistent release tracklist')
        position=medium.get('position')
        tracks=medium.get('tracks')
        count=medium.get('track-count')
        if (type(position) is not int or not 1 <= position < 2**31 or position in positions
                or not isinstance(tracks,list) or not tracks or type(count) is not int or count != len(tracks)):
            raise ReleaseEvidenceError('Incomplete or inconsistent release tracklist')
        positions.add(position)
        from .disc_evidence import valid_discs
        if not valid_discs(medium):
            raise ReleaseEvidenceError('Invalid release disc identifiers, sectors or offsets')
        declared(medium,'track-offset',0)
        used=set()
        for t in tracks:
            if not isinstance(t,dict):
                raise ReleaseEvidenceError('Incomplete or inconsistent release tracklist')
            p=t.get('position')
            if type(p) is not int or not 1 <= p < 2**31 or p in used:
                raise ReleaseEvidenceError('Invalid release track position')
            used.add(p)
            rec=t.get('recording')
            if not isinstance(rec,dict) or not valid_external_id(t.get('id')) or not valid_external_id(rec.get('id')):
                raise ReleaseEvidenceError('Invalid release track or recording identifier')
            if t['id'] in track_ids:
                raise ReleaseEvidenceError('Duplicate release track identifier')
            track_ids.add(t['id'])
            if (not text(t.get('title')) or not text(rec.get('title'),True)
                    or not credit(t.get('artist-credit')) or not credit(rec.get('artist-credit'))
                    or not length(t.get('length')) or not length(rec.get('length'))):
                raise ReleaseEvidenceError('Invalid release metadata')
        if max(used)!=len(tracks):
            raise ReleaseEvidenceError('Nonconsecutive release track positions')
    if max(positions)!=len(d['media']):
        raise ReleaseEvidenceError('Nonconsecutive disc positions')
    declared(d,'track-count',len(track_ids))
    return d


def credit_names(value):
    # Compare returned credits locally. Never transmit a private catalog alias.
    names={value}
    if value:
        matches=list(ArtistAlias.objects.filter(normalized_name=m.normalize(value),
            artist__merged_into__isnull=True).values_list('artist_id','artist__name').distinct()[:2])
        if len(matches)==1:
            names.add(matches[0][1])
    return names


# One point per measured second, capped at 30. Unknown timing ranks just
# below the maximum supported five-second tolerance, never as a measured gap.
MISSING_DURATION_PENALTY = 6


def excluded_membership(item, tags, codes):
    # Only an explicit, valid identifier contradiction can remove a fallback
    # from consideration. Unknown, malformed and inconsistent summaries stay.
    group = item.get('release-group')
    source = tags.get('musicbrainz_releasegroupid') or []
    if (len(source)==1 and valid_external_id(source[0]) and isinstance(group,dict)
            and valid_external_id(group.get('id')) and group['id']!=source[0]):
        return 'release_group'
    barcode = identifiers.canonical('barcode',item.get('barcode')) if isinstance(item.get('barcode'),str) else ''
    if barcode and codes.get('barcode') and barcode.zfill(13)!=codes['barcode']:
        return 'barcode'
    return ''


def manifest_exclusion(body, tags, codes, seeds):
    """Existing exact negative predicates, evaluated on a validated full manifest."""
    slots = tags.get('musicbrainz_releasetrackid') or []
    tagged = slots[0] if len(slots)==1 and valid_external_id(slots[0]) else None
    recordings = tags.get('musicbrainz_recordingid') or []
    claimed = recordings[0].lower() if len(recordings)==1 and valid_external_id(recordings[0]) else None
    contradiction = excluded_membership(body,tags,codes)
    if contradiction:
        return contradiction
    if not tagged and not seeds:
        return ''
    pairs=tuple((t['id'],t['recording']['id']) for disc in body['media'] for t in disc['tracks'])
    evaluate=_membership_check if len(pairs)<=128 and len(seeds or ())<=64 else _membership_check.__wrapped__
    return evaluate(pairs,tagged,claimed,frozenset(seeds or ()))


@lru_cache(maxsize=256)
def _membership_check(pairs, tagged, claimed, seeds):
    # Reuse only the pure track/recording comparison. The current provider
    # body, its certificate and release-level contradictions are checked on
    # every call. No source, policy, provider response or decision is cached.
    if tagged:
        matches={rid for track,rid in pairs if track==tagged}
        if not matches:
            return 'track'
        if (claimed and claimed not in matches) or (seeds and not matches.intersection(seeds)):
            return 'slot_recording'
    if seeds and not any(rid in seeds for _,rid in pairs):
        return 'membership'
    return ''


def cached_exclusions(config, ids, tags, codes, seeds, *, observations=None):
    """Only complete, currently cached tracklists can disprove membership."""
    from .models import ProviderCache
    from django.utils import timezone
    keys = {providers.request_key(config,'release/'+rid,RELEASE_PARAMS)[2]:rid for rid in ids[:96]}
    excluded = {}
    pending = {}
    cached = ProviderCache.objects.filter(provider='musicbrainz',pk__in=list(keys),
        expires_at__gt=timezone.now()).order_by('pk').values_list('pk','response','expires_at')[:96]
    for key,original,expiry in cached.iterator(chunk_size=4):
        rid = keys[key]
        body = original
        if isinstance(body,dict) and body.get('music_manager_cache')==1:
            body = body.get('body')
        if not providers.valid_response(body,'release/'+rid,RELEASE_PARAMS):
            continue
        reason = manifest_exclusion(body,tags,codes,seeds)
        if not reason:
            continue
        if observations is not None:
            from .provider_frontier import certify_response
            if original.get('origin') not in release_pages.ORIGINS or original.get('music_manager_cache')!=1:
                continue
            manifest = manifest_key(body)
            if original.get('manifest_digest') == manifest:
                # Hold only compact observations while streaming. The body was
                # validated and hashed here, independently of the cache stamp.
                pending[key] = (expiry, manifest, original['origin'], reason)
                continue
            expiry = certify_response(key,'release/'+rid,RELEASE_PARAMS,manifest,
                                      observed=(original,expiry),origin=original['origin'])
            if not expiry:
                continue
            observations[rid] = dict(cache_key=key,manifest=manifest,expires=expiry,origin=original['origin'])
        excluded[rid] = reason
    if pending:
        current = ProviderCache.objects.filter(pk__in=pending, provider='musicbrainz',
            expires_at__gt=timezone.now(), response__music_manager_cache=1,
            response__origin__in=release_pages.ORIGINS).values_list(
                'pk', 'expires_at', 'response__manifest_digest', 'response__origin')
        for key, expiry, manifest, origin in current:
            if (expiry, manifest, origin) != pending[key][:3]:
                continue
            rid = keys[key]
            observations[rid] = dict(cache_key=key, manifest=manifest, expires=expiry, origin=origin)
            excluded[rid] = pending[key][3]
        # Keep the same deterministic traversal order as the streamed query.
        excluded = {keys[k]: excluded[keys[k]] for k in sorted(keys) if keys[k] in excluded}
    return excluded


def membership_priority(item, tags, album, codes, duration=None):
    # Browse metadata orders detail requests only. Missing values are unknown.
    checks = []
    for key,remote in (('date','date'),('releasecountry','country')):
        value = item.get(remote)
        if first(tags,key) and isinstance(value,str) and value:
            checks.append(m.compare_tag(key,first(tags,key),value))
    barcode = identifiers.canonical('barcode',item.get('barcode')) if isinstance(item.get('barcode'),str) else ''
    if codes.get('barcode') and barcode:
        checks.append(codes['barcode']==barcode.zfill(13))
    group = item.get('release-group')
    if isinstance(group,dict) and group.get('id') and first(tags,'musicbrainz_releasegroupid'):
        checks.append(first(tags,'musicbrainz_releasegroupid').lower()==group['id'])
    count = item.get('track-count')
    disc_total = m.number_key(first(tags,'disctotal'))
    track_total = m.number_key(first(tags,'tracktotal'))
    media = item.get('media')
    remote_discs = item.get('medium-count')
    if type(remote_discs) is int and disc_total:
        checks.append(disc_total == str(remote_discs))
    if isinstance(media,list) and media and all(isinstance(v,dict) for v in media):
        # Browse media can be partial. Only explicit counts are comparisons.
        disc = m.number_key(first(tags,'discnumber')) or ('1' if disc_total=='1' else '')
        medium = next((v for v in media if str(v.get('position'))==disc),{})
        medium_count = medium.get('track-count')
        if track_total and type(medium_count) is int:
            checks.append(track_total==str(medium_count) or
                          type(count) is int and track_total==str(count))
    elif type(count) is int and disc_total=='1' and track_total:
        checks.append(track_total==str(count))
    title = m.discovery_text(item.get('title'))
    tokens = set(m.discovery_text(album).split())
    overlap = len(tokens.intersection(title.split()))
    position = m.number_key(first(tags,'tracknumber'))
    disc = m.number_key(first(tags,'discnumber')) or ('1' if disc_total=='1' else '')
    distance = float('inf')
    for part in media if isinstance(media,list) else []:
        if not isinstance(part,dict) or not disc or str(part.get('position'))!=disc:
            continue
        tracks = part.get('tracks')
        for t in tracks if isinstance(tracks,list) else []:
            if isinstance(t,dict) and position and str(t.get('position'))==position:
                checks.append(True)
                if duration and type(t.get('length')) is int and t['length']>0:
                    distance = min(distance,abs(t['length']-duration))
    return (checks.count(False), -checks.count(True), -int(bool(title) and title==m.discovery_text(album)), -overlap, -int(edition_evidence.copyright_hint(item,tags)), distance)


def remixer_evidence(config, rec, placement):
    """One explicit recording only. A relationship explains a name, never a placement."""
    try:
        detail = providers.get(config,'recording/'+rec['id'],{'inc':'artist-rels'})
    except providers.ProviderWait:
        return 'delayed'
    except (ValueError,OSError):
        return 'unavailable'
    if (detail.get('id')!=rec['id'] or detail.get('title')!=rec['title']
            or not isinstance(detail.get('relations'),list)):
        return 'unavailable'
    artists = set()
    for link in detail['relations']:
        if not isinstance(link,dict):
            return 'unavailable'
        if link.get('type')!='remixer' or link.get('target-type')!='artist':
            continue
        artist = link.get('artist')
        if (not isinstance(artist,dict) or not valid_external_id(artist.get('id'))
                or not isinstance(artist.get('name'),str) or not artist['name'].strip()):
            return 'unavailable'
        artists.add((artist['id'],artist['name']))
    if not artists:
        return 'missing'
    if len(artists)>1:
        return 'multiple'
    return 'corroborated' if m.expanded_mix(placement,rec['title'],[next(iter(artists))[1]]) else 'different'


def search_recordings(config, query, budget, summary, *, max_results=2000, advisory=False):
    """On a damaged search page retain usable leads without certifying the result set."""
    from .provider_frontier import discovery_get
    seen = {}
    def fetch(offset,limit):
        page=discovery_get(config,'recording',{'query':query,'limit':limit,'offset':offset},
                           None if advisory else summary)
        seen.update((row['id'],row) for row in page['recordings'])
        return page
    try:
        return release_pages.complete(fetch,item_key='recordings',count_key='count',
            offset_key='offset',allow_missing_offset=True,page_budget=budget,max_results=max_results)
    except providers.InvalidRecordingRows as exc:
        search_gap(summary,'invalid_recording_rows')
        summary['invalid_recording_rows']=summary.get('invalid_recording_rows',0)+exc.rejected
        for row in exc.leads:
            if len(seen)>=max_results:
                break
            seen.setdefault(row['id'],row)
        return list(seen.values())


def arrangement_memberships(config, title, artist, budget, album_artist=None, artist_ids=(), album='', *, summary):
    base = m.arrangement_base(title)
    if not base or not artist:
        return []
    found = set()
    credits = m.credit_variants(artist)[:2]
    if not credits:
        return []
    if len(credits)==1 and album_artist and m.discovery_text(album_artist) not in (
            '', 'various', 'various artists', m.discovery_text(artist)):
        credits.append(album_artist)
    # Shorten the query credit only for discovery. The returned artist
    # still has to match a full source credit.
    artist_id = artist_ids[0] if len(artist_ids)==1 and valid_external_id(artist_ids[0]) else None
    variants = [(base,'artist:'+m.lucene_quote(c)) for c in credits]
    if artist_id:
        variants.insert(0,(base,'arid:'+artist_id))
    if album:
        variants.append((base,'release:'+m.lucene_quote(album)))
    if base!=title:
        variants.append((title,'artist:'+m.lucene_quote(credits[-1])))
    variants.append((base,None))
    for name,credit in variants:
        query = 'recording:'+m.lucene_quote(name)
        if credit:
            query += ' AND '+credit
        elif len(m.discovery_text(base))<5:
            continue
        hits = search_recordings(config,query,budget,summary,advisory=True)
        def by_id(parts):
            return artist_id and [p['artist'].get('id') for p in parts
                if isinstance(p,dict) and isinstance(p.get('artist'),dict)]==[artist_id]
        found.update(r['id'] for r in hits if (
            by_id(r['artist-credit']) or any(
            m.credit_matches(r.get('artist-credit'),c) or m.search_credit(
                m.artist_credit(r.get('artist-credit')))==m.search_credit(c) for c in credits if m.search_credit(c)))
            and m.discovery_text(m.arrangement_base(r.get('title')) or r.get('title'))==m.discovery_text(base))
        if found:
            break
    return sorted(found)


def search_gap(summary, code):
    summary['incomplete'] = True
    gaps = summary.setdefault('search_gaps', {})
    gaps[code] = gaps.get(code, 0) + 1


def discovery_gap(exc):
    if isinstance(exc, providers.InvalidResponse):
        return 'invalid_response'
    for prefix, code in (('Provider page budget','page_budget'), ('Too many recording','recording_limit'),
                         ('Result count exceeds','result_limit'), ('Provider result count changed','page_drift'),
                         ('Duplicate','duplicate_page')):
        if str(exc).startswith(prefix):
            return code
    return 'invalid_page'


def provider_placements(options):
    """Resolve only the release track, never a same-recording placement."""
    result={}
    ids=sorted({o['track_id'] for o in options if valid_external_id(o.get('track_id'))})
    for start in range(0,len(ids),500):
        rows=ExternalIdentity.objects.filter(kind='track',provider='musicbrainz',
            external_id__in=ids[start:start+500],entity_id__isnull=False)
        for external,local in rows.values_list('external_id','entity_id'):
            result.setdefault(external,set()).add(str(local))
    return result


def provider_tracks_current(options):
    """Check track overrides in bulk, including additions since the comparison."""
    mapped=provider_placements(options)
    ids={pk for values in mapped.values() for pk in values}
    stamps=identification_policy.track_isrc_stamps(ids) if ids else {}
    for option in options:
        placements=mapped.get(option.get('track_id'),set())
        if len(placements)>1 or option.get('ambiguous_track_mapping'):
            return False
        pk=next(iter(placements),None)
        if option.get('mapped_track_id') and option['mapped_track_id']!=pk:
            return False
        saved=(option.get('compared_facts') or {}).get('track_isrc')
        if saved is not None:
            if not isinstance(saved,list) or len(saved)!=3 or saved[1]!=pk or saved[2]!=stamps.get(pk):
                return False
        elif stamps.get(pk) is not None:
            # Older comparisons and newly registered siblings may lack a
            # mapping. They cannot authorize an unseen effective override.
            return False
    return True


def review_binding(data, option, request_key):
    """Tie a proposal to the source, provider scope and complete reviewed release."""
    if not data.get('sha256') or not option.get('manifest_key'):
        return None
    placement={field:option.get(field) for field in (
        'manifest_key','release_id','recording_id','track_id','disc','position','text')}
    if 'mapped_track_id' in option:
        placement.update(mapped_track_id=option['mapped_track_id'],
            track_isrc=(option.get('compared_facts') or {}).get('track_isrc'))
    return manifest_key(dict(version=1,source=data['sha256'],request=request_key,placement=placement))


def review_bound(config, data, option):
    saved = option.get('review_binding')
    text = option.get('text')
    if (not isinstance(text, dict)
            or text.get('date') != '' and not valid_date(text.get('date'))
            or text.get('releasecountry') != '' and not valid_territory(text.get('releasecountry'))):
        return False
    if not saved or not all(valid_external_id(option.get(k)) for k in ('release_id','recording_id','track_id')):
        return False
    key = providers.request_key(config, 'release/'+option['release_id'], RELEASE_PARAMS)[2]
    return saved == review_binding(data, option, key)


def release_certificates(config, manifests):
    """Certify selected provider responses before entering the catalog transaction."""
    from .provider_frontier import certify_cache, current_certificates
    inputs = {}
    for rid, manifest in sorted(manifests.items()):
        key = providers.request_key(config, 'release/'+rid, RELEASE_PARAMS)[2]
        expiry = certify_cache(key, rid, RELEASE_PARAMS, manifest)
        if not expiry:
            return {}
        inputs[rid] = dict(cache_key=key, manifest=manifest, expires=expiry.isoformat())
    return inputs if current_certificates(inputs) else {}


def require_current_releases(config, manifests, certificates):
    """Only read and lock current cache rows here. Never fetch a release under lock."""
    from .provider_frontier import current_certificates
    if (not manifests or {rid:cert.get('manifest') for rid,cert in certificates.items()} != manifests
            or any(providers.request_key(config,'release/'+rid,RELEASE_PARAMS)[2] != cert['cache_key']
                   for rid,cert in certificates.items())
            or not current_certificates(certificates, lock=True)):
        raise SelectedPlacementError('Release evidence changed before registration')


def candidates(config,data,extra_release=None,manual_query=None,*,rejections=None,validated_release=None, context=None, frontier_job=None):
    if validated_release is not None and (not extra_release or validated_release['id'] != extra_release):
        raise ValueError('Expected the requested release')
    tags=data['tags']
    def count_value(key):
        values = tags.get(key) or []
        if len(values)==1 and isinstance(values[0],str):
            raw = values[0].strip()
            if raw.isascii() and raw.isdecimal() and len(raw)<=9:
                return int(raw)
        return None
    totals = dict(source_track_total=count_value('tracktotal'),source_disc_total=count_value('disctotal'))
    existing={k:first(tags,k) for k in ('title','artist','album','albumartist','date','tracknumber','discnumber','releasecountry')}
    conflict=any(len(set(tags.get(k,[])))>1 for k in existing)
    ids={}
    for k in ('musicbrainz_albumid','musicbrainz_recordingid','musicbrainz_trackid','musicbrainz_releasetrackid'):
        try:
            ids[k]={valid_id(v) for v in tags.get(k,[]) if v}
        except ValueError:
            ids[k]=set()
            conflict=True
        if len(ids[k])>1:
            conflict=True
    codes=identifiers.claims(tags)
    stages=[]
    release_ids=set(ids['musicbrainz_albumid'])
    complete=True
    explicit=bool(release_ids)
    background = not (extra_release or manual_query)
    mode = config.get('IDENTIFY_MUSICBRAINZ','standard') if background else 'standard'
    if mode == 'off' or (mode == 'ids' and not explicit):
        return [],None,'Background MusicBrainz search skipped by identification settings'
    hints=data.get('filename',{}) if config.get('IDENTIFY_FILENAME_HINTS', True) else {}
    # A single bounded lookup budget is per job, never a catalog/history cap.
    # If provider results exceed it, review is mandatory, not partial acceptance.
    budget=[96]
    discovered_recordings=set(ids['musicbrainz_recordingid'])
    # Picard commonly uses MUSICBRAINZ_TRACKID for the recording UUID.
    discovered_recordings.update(ids['musicbrainz_trackid']-ids['musicbrainz_releasetrackid'])
    # Manual searches compare saved hits but never broaden the requested search.
    from . import acoustid
    competition = acoustid.competition(data.get('acoustid'), config)
    acoustic_hits = set(competition['hits'])
    high_confidence_hit = None
    if len(acoustic_hits) == 1:
        scores = acoustid.evidence(data.get('acoustid'))['scores']
        only = next(iter(acoustic_hits))
        if scores.get(only, 0) >= .95 and sum(score >= .80 for score in scores.values()) == 1:
            high_confidence_hit = only
    if background:
        discovered_recordings.update(acoustic_hits)
    recording_seeds = discovered_recordings.copy()
    suggestions=set()
    memberships=set()
    priorities={}
    from . import discovery_priority
    scheduling={}
    layouts={}
    position_leads=set()
    focused = background and mode=='standard' and config.get('IDENTIFY_PROFILE')=='best_match'

    def schedule(item):
        rid = item['id']
        hint = discovery_priority.hint(item,existing['album'])
        scheduling[rid] = min(hint,scheduling.get(rid,hint))
        if focused and discovery_priority.position_fit(item,tags):
            position_leads.add(rid)
        fit = discovery_priority.layout(item,tags)
        if fit!=1:
            layouts[rid] = min(fit,layouts.get(rid,fit))

    scheduling_names={m.discovery_text(existing['album'])}
    if focused:
        from .album_discovery import numbered_names
        scheduling_names.update(m.discovery_text(name) for name in numbered_names(existing['album']))
    recording_priority=set()
    album_matches=set()
    anchored_editions=set()
    exclusions={}
    variants=set()
    def remember_memberships(releases):
        for item in releases:
            rid = item['id']
            memberships.add(rid)
            schedule(item)
            if existing['album'] and m.discovery_text(item.get('title')) in scheduling_names:
                album_matches.add(rid)
            group=item.get('release-group')
            if (isinstance(group,dict) and group.get('id')
                    and group['id']==first(tags,'musicbrainz_releasegroupid').lower()):
                anchored_editions.add(rid)
            exclusion = excluded_membership(item,tags,codes) if not conflict and not codes['invalid'] else ''
            if exclusions.setdefault(rid,exclusion)!=exclusion:
                exclusions[rid]=''
            priority = membership_priority(item,tags,existing['album'],codes,data['technical'].get('duration_ms'))
            priorities[rid] = min(priority, priorities.get(rid,priority))
    country_keys={}
    domestic={}
    domestic_year={}
    manifest_sections={}
    edition_profiles={}
    manual_recordings=None
    rows, summary = context or ([], {})
    from .album_memberships import complete as recording_memberships
    from .provider_frontier import discovery_get, discovery_current, retain_response
    def discovery_page(resource,params):
        page = discovery_get(config,resource,params,summary)
        if focused and resource=='release':
            for item in page.get('releases',[]):
                if isinstance(item,dict) and valid_external_id(item.get('id')):
                    schedule(item)
        return page
    common=set()
    artist_ids_found=set()
    sparse_only=set()
    sparse_recordings=set()
    if (rows and background and not explicit and mode in ('standard','suggest')
            and complete and not conflict and not summary['incomplete']
            and (not all(existing.values()) or (config.get('IDENTIFY_PROFILE')=='best_match'
                 and not codes.get('barcode') and not tags.get('musicbrainz_releasegroupid')))
            and not summary['conflicts']):
        try:
            common=album_consensus.discover(config,rows,summary,budget)
        except providers.ProviderWait:
            raise
        except OSError as exc:
            if not hasattr(exc,'code') or exc.code in providers.TRANSIENT:
                summary['temporary_provider']='musicbrainz'
            search_gap(summary, 'peer_lookup')
        except (release_pages.DiscoveryError,providers.InvalidResponse) as exc:
            search_gap(summary, 'peer_lookup')
            search_gap(summary, discovery_gap(exc))
    if common:
        stages.append('Shared album tracklists')
        from .album_discovery import metrics as album_metrics
        album_metrics(summary)['peer_editions']=len(common)
    if extra_release:
        release_ids={valid_id(extra_release)}
        complete=False
    elif manual_query:
        release_ids=set()
        recording_title=manual_query.get('recording_title','')
        recording_artist=manual_query.get('recording_artist','')
        recording_id = manual_query.get('recording_id')
        if recording_id:
            manual_recordings = {valid_id(recording_id)}
            releases = release_pages.complete(lambda offset,limit: providers.get(config,'release',
                {'recording':valid_id(recording_id),'limit':limit,'offset':offset}),
                item_key='releases',count_key='release-count',offset_key='release-offset',page_budget=budget)
            release_ids.update(v['id'] for v in releases)
            if len(release_ids)>96:
                raise release_pages.DiscoveryError('Too many possible editions. Search by exact release UUID.')
        elif recording_title or recording_artist:
            if not recording_title or not recording_artist:
                raise ValueError('Enter both recording title and recording artist')
            query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('recording',recording_title),('artist',recording_artist)])
            records=search_recordings(config,query,budget,summary,advisory=True)
            manual_recordings={r['id'] for r in records if m.normalize(r.get('title'))==m.normalize(recording_title) and m.normalize(m.artist_credit(r.get('artist-credit')))==m.normalize(recording_artist)}
            if len(manual_recordings)>64:
                raise release_pages.DiscoveryError('Too many recording candidates; use an exact album or release UUID')
            for rid in sorted(manual_recordings):
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'recording':rid,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='release-count',offset_key='release-offset',page_budget=budget)
                release_ids.update(v['id'] for v in releases)
                if len(release_ids)>96:
                    raise release_pages.DiscoveryError('Too many possible editions; search by exact album or release UUID')
        else:
            query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('release',manual_query.get('album','')),('artist',manual_query.get('artist','')),('date',manual_query.get('date',''))] if v)
            if not query:
                raise ValueError('Enter an album title or album artist')
            releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'query':query,'limit':limit,'offset':offset}),
                item_key='releases',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
            release_ids.update(v['id'] for v in releases)
        complete=False
    elif not explicit:
        title=existing['title'] or hints.get('title_hint','')
        original_album=existing['album'] or hints.get('album_hint','')
        album, suffix = edition_evidence.split_type(original_album)
        if not suffix and m.description_base('album', original_album) != original_album:
            album, suffix = m.description_base('album', original_album), 'soundtrack'
        album_names = {m.discovery_text(original_album), m.discovery_text(album)}
        if focused:
            from .album_discovery import numbered_names
            album_names.update(m.discovery_text(name) for name in numbered_names(album))
        if suffix:
            stages.append('Soundtrack title variant' if suffix=='soundtrack' else 'Single or EP title variant')
        artist=existing['artist'] or hints.get('artist_hint','')
        albumartist=existing['albumartist'] or hints.get('albumartist_hint','')
        try:
            group_ids=tags.get('musicbrainz_releasegroupid') or []
            if len(group_ids)==1 and valid_external_id(group_ids[0]):
                groups=release_pages.complete(lambda offset,limit:discovery_page('release',
                    {'release-group':group_ids[0],'limit':limit,'offset':offset}),item_key='releases',
                    count_key='release-count',offset_key='release-offset',page_budget=budget)
                release_ids.update(r['id'] for r in groups)
                stages.append('Release group')
            barcode_hits=set()
            for resource, fields in sorted(identifiers.searches(codes),key=lambda item:item[0]!='release'):
                if resource=='recording' and barcode_hits:
                    continue
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in fields)
                if resource=='recording':
                    hits=search_recordings(config,query,budget,summary)
                else:
                    hits=release_pages.complete(
                        lambda offset,limit:discovery_page(resource,{'query':query,'limit':limit,'offset':offset}),
                        item_key=resource+'s',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                stages.append('Identifier search')
                if fields[0][0]=='barcode':
                    barcode_hits.update(hit['id'] for hit in hits)
                if resource == 'recording':
                    recording_seeds.update(hit['id'] for hit in hits)
                target = suggestions if resource == 'recording' else release_ids
                target.update(hit['id'] for hit in hits)
            # Only a complete, independently bound release search can
            # replace broad membership enumeration.
            bound=bool(barcode_hits and codes.get('barcode') and not codes['multiple'] and not codes['invalid'])
            compilation=m.discovery_text(albumartist) in ('various','va','various artists') or first(tags,'compilation').lower() in ('1','yes','true')
            # Keep literal titles searchable too, including genuine titles
            # ending in a type word. Both queries share the original page cap.
            if not bound and suffix and (albumartist or artist):
                query='release:'+m.lucene_quote(original_album)
                if not compilation:
                    query+=' AND artist:'+m.lucene_quote(albumartist or artist)
                literal=release_pages.complete(lambda offset,limit:discovery_page('release',
                    {'query':query,'limit':limit,'offset':offset}),item_key='releases',count_key='count',
                    offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in literal if m.discovery_text(v.get('title')) in album_names)
            if not bound and album and compilation:
                query='release:'+m.lucene_quote(album)
                if valid_date(existing['date']):
                    query+=' AND date:'+m.lucene_quote(existing['date'][:4])
                releases=release_pages.complete(lambda offset,limit:discovery_page('release',{'query':query,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.discovery_text(v.get('title')) in album_names)
                stages.append('Compilation album')
            elif not bound and album and (albumartist or artist):
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('release',album),('artist',albumartist or artist)])
                releases=release_pages.complete(lambda offset,limit:discovery_page('release',{'query':query,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.normalize(v.get('title'))==m.normalize(album) or m.discovery_text(v.get('title')) in album_names)
                stages.append('Album and credit')
            if focused and not bound and album and (albumartist or artist) and not release_ids and budget[0]>=5:
                from .album_discovery import numbered_names, pages
                for name in numbered_names(album):
                    query='release:'+m.lucene_quote(name)
                    if not compilation:
                        query+=' AND artist:'+m.lucene_quote(albumartist or artist)
                    for item in pages(config,{'query':query},budget,summary):
                        if m.discovery_text(item.get('title'))==m.discovery_text(name):
                            schedule(item)
                            release_ids.add(item['id'])
                    if release_ids or budget[0]<5:
                        break
            # Probe the tagged layout before potentially large recording membership lists.
            total = discovery_priority.source_number(tags,'tracktotal')
            if (focused and not bound and not conflict and not group_ids and album and total
                    and (albumartist or artist) and not any(layouts.get(k)==0 for k in release_ids)
                    and budget[0]>=4 and (len(release_ids)>1 or not release_ids)):
                from .album_discovery import focused_releases
                targets = focused_releases(config,album,albumartist or artist,total,compilation,budget,summary)
                for item in targets:
                    schedule(item)
                    release_ids.add(item['id'])
                if targets:
                    stages.append('Album and track count')
            if (background and rows and not release_ids and not bound and not compilation
                    and existing['album'] and (existing['albumartist'] or existing['artist'])
                    and not conflict and not codes['invalid'] and not summary.get('incomplete')
                    and not summary.get('conflicts')):
                from . import album_discovery
                album_credit=existing['albumartist'] or existing['artist']
                artist_keys=tags.get('musicbrainz_albumartistid') or (
                    tags.get('musicbrainz_artistid') if album_credit==existing['artist'] else []) or []
                rescued=album_discovery.scoped(config,existing['album'],album_credit,
                    existing['date'],artist_keys,budget,summary)
                if rescued:
                    expanded=album_discovery.expand(config,rescued,budget,summary)
                    release_ids.update(expanded)
                    anchored_editions.update(rescued)
                    stages.append('Album and release variants')
            if focused and not bound and not compilation and not group_ids and not conflict and not codes['invalid']:
                from .album_discovery import version_queries, pages, version_base
                for query in version_queries(album,title,albumartist or artist,existing['date']):
                    base = m.discovery_text(version_base(album) or album)
                    for item in pages(config,{'query':query},budget,summary):
                        if m.discovery_text(item.get('title'))==base:
                            schedule(item)
                            release_ids.add(item['id'])
                    stages.append('Remaster year')
            records=[]
            # Search exact release text as well as full recording browse. Search
            # summaries can omit release memberships; never treat them as complete.
            if not bound and title and artist:
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('recording',title),('artist',artist)])
                records=search_recordings(config,query,budget,summary)
                discovered_recordings.update(r['id'] for r in records if m.normalize(r.get('title'))==m.normalize(title) and m.normalize(m.artist_credit(r.get('artist-credit')))==m.normalize(artist))
                stages.append('Recording and artist')
                aliases=credit_names(artist)
                suggestions.update(r['id'] for r in records
                                   if m.title_relation(title, r.get('title')) == 'same'
                                   and any(m.credit_matches(r.get('artist-credit'), name) or
                                           m.search_credit(m.artist_credit(r.get('artist-credit')))==m.search_credit(name)
                                           for name in aliases))
            if not bound and title and not discovered_recordings and not suggestions:
                artist_ids = tags.get('musicbrainz_artistid') or []
                if len(artist_ids)==1 and valid_external_id(artist_ids[0]):
                    query='recording:'+m.lucene_quote(title)+' AND arid:'+artist_ids[0]
                    records=search_recordings(config,query,budget,summary)
                    stages.append('Recording and artist ID')
                    for record in records:
                        credits=record.get('artist-credit')
                        if (m.title_relation(title,record.get('title'))=='same' and isinstance(credits,list)
                                and any(isinstance(c,dict) and isinstance(c.get('artist'),dict)
                                        and c['artist'].get('id')==artist_ids[0] for c in credits)):
                            suggestions.add(record['id'])
            if not bound and title and artist and not discovered_recordings and not suggestions:
                for lead in m.credit_variants(artist)[1:]:
                    query='recording:'+m.lucene_quote(title)+' AND artist:'+m.lucene_quote(lead)
                    stages.append('Primary credit')
                    hits=search_recordings(config,query,budget,summary)
                    suggestions.update(r['id'] for r in hits if m.title_relation(title,r.get('title'))=='same'
                                       and m.credit_matches(r.get('artist-credit'),lead))
            if not bound and len(discovered_recordings | suggestions)>64:
                raise release_pages.DiscoveryError('Too many recording candidates')
            if bound:
                stages.append('Barcode release set')
            ordered_recordings=[] if bound else discovery_priority.recording_order(
                discovered_recordings | suggestions,recording_seeds,competition['hits'],
                records if focused else [],album_names,data['technical'].get('duration_ms'))
            secondary=[k for k in ordered_recordings if k not in recording_seeds]
            skipped=set()
            secondary_cap=None
            original_releases=set(release_ids)
            for rid in ordered_recordings:
                if (focused and album and rid not in recording_seeds and rid==secondary[0]
                        and config.get('IDENTIFY_SEARCH_EFFORT','standard')=='standard'):
                    secondary_cap=discovery_priority.secondary_limit(len(secondary),len(memberships),
                        anchored=bool(album_matches or anchored_editions or release_ids),
                        over_budget=len(acoustic_hits)>routes.MAX_SHARED_RECORDINGS)
                if (secondary_cap==16 and len(secondary)>32 and len(memberships)>96
                        and rid==secondary[8] and not release_ids-original_releases
                        and len(acoustic_hits)>routes.MAX_SHARED_RECORDINGS):
                    # Only shorten an already incomplete, unproductive tail.
                    # Warm, tagged album and direct recording leads still run.
                    secondary_cap=8
                if (focused and album and rid not in recording_seeds
                        and config.get('IDENTIFY_SEARCH_EFFORT','standard')=='standard'
                        and secondary_cap and rid==secondary[secondary_cap]):
                    # Matching editions do not make a long tail of text-only
                    # namesakes productive. Keep every original seed, explicit
                    # album lead and warm membership available for comparison.
                    hinted={v['id'] for v in records if discovery_priority.album_hint(v,album_names)}
                    skipped=discovery_priority.cold_tail(config,[k for k in secondary[secondary_cap:] if k not in hinted])
                    if skipped:
                        from . import search_metrics
                        search_metrics.count('membership_leads_deferred',len(skipped))
                        search_gap(summary,'membership_limit')
                        summary['search_gaps']['membership_limit']=len(skipped)
                        complete=False
                if rid in skipped:
                    continue
                releases=recording_memberships(config,rid,summary,budget)
                if focused and rid not in recording_seeds and album:
                    for item in releases:
                        if m.discovery_text(item.get('title')) in album_names:
                            schedule(item)
                release_ids.update(v['id'] for v in releases if not album or m.discovery_text(v.get('title')) in album_names)
                if rid in recording_seeds:
                    if rid in competition['top'] or routes.explicit_recording(tags,rid):
                        recording_priority.update(item['id'] for item in releases)
                    remember_memberships(releases)
            if not bound and (discovered_recordings or suggestions):
                stages.append('Recording memberships')
            # Broaden only an exhausted empty search. Never relax acceptance.
            if not release_ids and album and len(m.normalize(album))>=4:
                fields=[('release',album)]
                if valid_date(existing['date']):
                    fields.append(('date',existing['date'][:4]))
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in fields)
                stages.append('Album without artist constraint')
                releases=release_pages.complete(lambda offset,limit:discovery_page('release',
                    {'query':query,'limit':limit,'offset':offset}),item_key='releases',count_key='count',
                    offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.discovery_text(v.get('title')) in album_names)
            if (not release_ids and not bound and background and mode in ('standard','suggest')
                    and not conflict and not codes['invalid'] and not summary.get('incomplete')):
                from .sparse_discovery import artist_editions, leads
                found,sparse_recordings=leads(config,title,original_album,artist,albumartist,
                    tags.get('musicbrainz_artistid') or [],budget,summary)
                sparse_only.update(sorted(found)[:16])
                release_ids.update(sparse_only)
                metrics=summary['sparse_discovery']
                metrics['unexamined']+=max(0,len(found)-16)
                # Keep all previous advisory results review-only, including
                # overlaps. Only independent full-album discoveries can enter
                # the ordinary release pipeline. Never clear a search gap.
                if (existing['title'] and existing['album'] and existing['artist']
                        and not compilation and not group_ids and not codes.get('barcode')
                        and not summary.get('conflicts')):
                    editions, related_editions = artist_editions(config, existing['albumartist'] or existing['artist'],
                                               existing['album'], budget, metrics,summary)
                    # Only show version-related albums as alternatives when
                    # no exact edition was found. Never strip a version for proof.
                    if not editions:
                        extra = sorted(related_editions - found)
                        room = max(0, 16-len(sparse_only))
                        sparse_only.update(extra[:room])
                        release_ids.update(extra[:room])
                        metrics['related_editions'] = min(room, len(extra))
                        metrics['unexamined'] += max(0, len(extra)-room)
                    artist_ids_found = editions - found
                    metrics['new_editions'] = len(artist_ids_found)
                    release_ids.update(artist_ids_found)
                    if metrics.get('artist_pages'):
                        stages.append('Artist release browse')
                    if metrics.get('artist_incomplete'):
                        search_gap(summary,'artist_browse')
                        complete=False
                if metrics['queries']:
                    stages.append('Sparse discovery suggestions')
                if sparse_only or metrics['capped'] or metrics['unexamined']:
                    search_gap(summary,'sparse_limit' if metrics['capped'] or metrics['unexamined'] else 'sparse_advisory')
                    complete=False
        except (release_pages.DiscoveryError, providers.InvalidResponse) as exc:
            search_gap(summary, discovery_gap(exc))
            complete=False
    if background and not explicit and len(release_ids)>96:
        # Keep bounded review leads rather than discarding every result. This
        # is deliberately incomplete; never treat a ranked subset as exhaustive.
        metrics=summary.setdefault('sparse_discovery',dict(queries=0,recordings=0,releases=0,capped=0,unexamined=0))
        metrics['releases']+=len(release_ids)
        metrics['unexamined']+=len(release_ids)-16
        sparse_only=set(discovery_priority.order(release_ids,scheduling,lambda rid:(
            layouts.get(rid,1),priorities.get(rid,(0,0,0,0,0,float('inf')))))[:16])
        sparse_recordings.update(discovered_recordings | suggestions | recording_seeds)
        release_ids=sparse_only.copy()
        search_gap(summary,'release_limit')
        complete=False
    if rows:
        summary['search_stages']=list(dict.fromkeys(stages)) if not explicit else ['Embedded release']
    primary = release_ids - sparse_only
    if rows and background and not explicit and mode in ('standard','suggest'):
        from .album_discovery import confirmed_leads
        leads = confirmed_leads(rows) if focused and not conflict else set()
        seeds = sorted((common | leads | {row['release'] for row in rows if row['release']}) - release_ids,
                       key=lambda key:(key not in common,key not in leads,key))
        room = max(0, min(8,96-len(release_ids)))
        release_ids.update(seeds[:room])
        if len(seeds)>room:
            search_gap(summary, 'context_limit')
    manifests={}
    reports=[]
    comparison_budget=[12000000]
    if len(release_ids)>96:
        search_gap(summary, 'release_limit')
        return [],None,'Too many possible editions; narrow the manual search'
    duration=data['technical'].get('duration_ms') or float(data['technical'].get('duration') or 0)*1000
    options=[]
    additional=[]
    tagged_slots=[]
    expand = background and config.get('IDENTITY_REVIEW_ACTION') == 'expand' and len(release_ids) == 1
    from .album_discovery import version_base
    discovery_title=version_base(existing['title']) if background else ''
    arrangement = m.arrangement_base(existing['title']) if background else ''
    rejected=0
    resume = summary.pop('membership_resume',{})
    if not isinstance(resume,dict):
        resume = {}
    cached_only = set()
    fresh_pending = set()
    arrangement_editions = set()
    frontier = None
    certificates = {}
    live_compared = set()
    rechecked = set()
    reused_compared = set()
    positive_certificates = {}
    positive_built = set()
    positive_scope = ''
    proof_scope = None
    outside_groups=set()
    def probe_competition():
        if ('recording_competition' in summary or not background or not context or mode!='standard'
                or conflict or codes['invalid'] or not existing['title'] or not existing['artist']
                or duration<=0 or len(acoustic_hits)<2 or (data.get('acoustid') or {}).get('status')!='complete'
                or config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
                or (summary.get('acoustic_comparison') or {}).get('competition_version')):
            return
        from .recording_competition import advisory
        preferred={o['recording_id'] for o in options if o['recording_id'] in acoustic_hits
                   and not o.get('version_conflict') and o.get('title_relation')=='same'
                   and not {'album','tracknumber','discnumber'}.intersection(o.get('mismatches') or ())
                   and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=2000}
        if (focused and len(acoustic_hits)>routes.MAX_SHARED_RECORDINGS
                and summary.get('search_gaps',{}).get('membership_limit')):
            # advisory() retains the entire expected set and still evaluates
            # explicit recording IDs. Do not time an unresolvable subset.
            if preferred and not any(routes.explicit_recording(tags,k) for k in competition['top']):
                from . import search_metrics
                search_metrics.count('advisory_leads_deferred',routes.MAX_SHARED_RECORDINGS)
            preferred.clear()
        summary['recording_competition']=advisory(config,data,competition,duration,preferred)

    def discovery_order():
        nonlocal frontier, complete, proof_scope, positive_scope
        def initial_priority(key):
            return (key not in primary, key not in anchored_editions,layouts.get(key,1) if focused else 1,
                    key not in position_leads,key not in album_matches,key not in common)
        yield from discovery_priority.order(release_ids,scheduling if focused else {},initial_priority)
        if (outside_groups and complete and not options and not conflict and not summary.get('incomplete')
                and not summary.get('conflicts') and background and mode in ('standard','suggest')
                and validated_release is None and len(release_ids)<96):
            from . import album_discovery
            summary.setdefault('search_stages',[]).append('Additional soundtrack and bonus positions')
            stats=album_discovery.metrics(summary)
            try:
                extensions=album_discovery.additional(config,outside_groups,existing,budget,summary)-release_ids
                leads=sorted(extensions)[:min(16,96-len(release_ids))]
                stats['extended_editions']=len(leads)
                stats['unexamined']+=len(extensions)-len(leads)
                if leads or stats['unexamined']:
                    # Never append virtual slots or transfer a placement to
                    # a different edition on the strength of this lookup.
                    complete=False
                    search_gap(summary,'sparse_limit' if stats['unexamined'] else 'sparse_advisory')
                    release_ids.update(leads)
                    sparse_only.update(leads)
                    yield from leads
            except (release_pages.DiscoveryError,providers.InvalidResponse) as exc:
                complete=False
                search_gap(summary,discovery_gap(exc))
        # Reuse complete recording memberships. Additional detail requests
        # stay inside the per-job release budget and are suggestions only.
        gaps = set(summary.get('search_gaps') or {})
        defective = (background and not explicit and not conflict and gaps
                     and gaps <= {'missing_release','invalid_manifest','tracklist_shape'})
        if not defective and (not complete or any(o['eligible'] and (o['joint_assignment'] or not rows) for o in options)):
            return
        if background and rows and not explicit and complete and not conflict and not rejected:
            from . import search_proof
            if search_proof.resolved(options,reports,summary,data,config,release_ids,manifests):
                return
        if (background and not explicit and mode in ('standard','suggest')
                and not bound and existing['artist'] and (m.arrangement_base(existing['title'])
                    or not recording_seeds and existing['album'])):
            summary.setdefault('search_stages', []).append('Arrangement suggestions')
            try:
                hits = arrangement_memberships(config,existing['title'],existing['artist'],budget,
                    existing.get('albumartist'),tags.get('musicbrainz_artistid') or [],existing['album'],
                    summary=summary) if m.arrangement_base(existing['title']) else []
                summary['arrangement_hits'] = len(hits)
                if not hits and existing['album']:
                    # Search releases directly when the recording index has
                    # no suitable credit. Validate actual tracks below.
                    artists = tags.get('musicbrainz_artistid') or []
                    credit = ('arid:'+artists[0] if len(artists)==1 and valid_external_id(artists[0])
                              else 'artist:'+m.lucene_quote(existing['albumartist'] or existing['artist']))
                    query = 'release:'+m.lucene_quote(existing['album'])+' AND '+credit
                    found = release_pages.complete(lambda offset,limit:providers.get(config,'release',
                        {'query':query,'limit':limit,'offset':offset}),item_key='releases',count_key='count',
                        offset_key='offset',allow_missing_offset=True,page_budget=budget)
                    leads = [v for v in found if m.discovery_text(v.get('title'))==m.discovery_text(existing['album'])
                             and v['id'] not in release_ids and v['id'] not in memberships]
                    arrangement_editions.update(v['id'] for v in leads)
                    summary['arrangement_editions'] = len(leads)
                    remember_memberships(leads)
                room = max(0,min(4,64-len(discovered_recordings | suggestions)))
                if len(hits)>room:
                    search_gap(summary,'arrangement_limit')
                for mid in hits[:room]:
                    variants.add(mid)
                    remember_memberships(recording_memberships(config,mid,summary,budget))
            except (release_pages.DiscoveryError,providers.InvalidResponse) as exc:
                search_gap(summary,discovery_gap(exc))
        # A matching group or independently shared album is a priority,
        # never an exclusion. Only a certified full manifest can eliminate.
        peers = discovery_priority.cached_peers(rows,memberships-release_ids,config,RELEASE_PARAMS)
        if peers:
            summary.setdefault('targeted_discovery',{})['cached_peers']=len(peers)
        def priority(rid):
            return (rid not in anchored_editions,rid not in album_matches,layouts.get(rid,1) if focused else 1,rid not in position_leads,rid not in common,
                    rid not in peers,rid not in recording_priority,priorities[rid][2],
                    priorities[rid][0],priorities[rid][1],priorities[rid][3],
                    priorities[rid][5],priorities[rid][4])
        extra = discovery_priority.diverse(memberships-release_ids,scheduling,priority)
        limit = min(16, 96-len(release_ids))
        if extra and frontier_job is not None and background:
            from .provider_frontier import Frontier, scope, exclusion_scope, certificate
            if options and len(extra)>32:
                probe_competition()
            frontier = Frontier(frontier_job, scope(config,data,mode,RELEASE_PARAMS))
            ordered = extra
            frontier.discover(ordered)
            room = 96-len(release_ids)
            proof_scope = exclusion_scope(frontier.key, recording_seeds | variants, arrangement_editions)
            # A browse summary alone cannot certify an omitted alternative.
            # Only a current full-manifest exclusion may remove an ID here.
            for candidate in ordered:
                exclusions.pop(candidate,None)
            if not conflict and not codes['invalid']:
                certificates.update(frontier.reusable(config,ordered,RELEASE_PARAMS,proof_scope,arrangement_editions))
                exclusions.update({rid:v['reason'] for rid,v in certificates.items()})
            reused = len(certificates)
            # Inspect the next unresolved IDs first, not a mutable offset.
            # Prior negative certificates require the exact current source,
            # seed scope and cache digest; all other candidates compare live.
            probe, replay, _, _ = frontier.window(ordered,exclusions,min(96,room),96)
            if not conflict and not codes['invalid']:
                observations = {}
                inspected=[r for r in (probe+replay)[:96] if r not in arrangement_editions]
                # Probe additional already cached, unexamined releases. No
                # extra network requests and no browse-only exclusions.
                if rows and not explicit:
                    from .models import ProviderCache
                    from django.utils import timezone
                    keys={providers.request_key(config,'release/'+r,RELEASE_PARAMS)[2]:r
                          for r in ordered if r not in arrangement_editions and r not in certificates
                          and not frontier.current(r) and r not in inspected}
                    present=set()
                    initial_count=len(inspected)
                    key_list=list(keys)
                    for start in range(0,len(keys),256):
                        present.update(ProviderCache.objects.filter(pk__in=key_list[start:start+256],
                            provider='musicbrainz',expires_at__gt=timezone.now()).values_list('pk',flat=True))
                    inspected.extend([rid for key,rid in keys.items() if key in present][:192])
                    summary.setdefault('targeted_discovery',{}).update(cached_probe=len(inspected),cached_extra=len(inspected)-initial_count)
                validated={}
                for start in range(0,len(inspected),96):
                    validated.update(cached_exclusions(config,inspected[start:start+96],
                        tags,codes,recording_seeds | variants,observations=observations))
                if 'targeted_discovery' in summary:
                    summary['targeted_discovery']['certified_negative']=len(validated)
                exclusions.update(validated)
                for candidate, reason in validated.items():
                    frontier.record(candidate,'excluded',reason=reason,exclusion_scope=proof_scope,**observations[candidate])
                    certificates[candidate] = certificate(frontier.rows[candidate],observations[candidate]['origin'])
            shortlist = [r for r in ordered if not exclusions.get(r)]
            # Only pure fallback comparisons are reusable: no embedded-slot
            # special proof, remixer lookup, manual action or provisional vote.
            if rows and not explicit and not conflict and not codes['invalid']:
                from .frontier_comparison import scope as comparison_scope
                try:
                    components={}
                    positive_scope=comparison_scope(config,data,rows,summary,frontier=frontier.key,components=components,
                        primary=primary,releases=release_ids,recordings=discovered_recordings,
                        suggestions=suggestions,seeds=recording_seeds,variants=variants,
                        arrangements=arrangement_editions,common=common,expand=expand)
                except (TypeError,ValueError):
                    positive_scope=''
            saved={}
            if positive_scope:
                saved,proofs,not_reused,used_bytes=frontier.reusable_comparisons(
                    config,shortlist,RELEASE_PARAMS,positive_scope)
                positive_certificates.update(proofs)
                for candidate,payload in saved.items():
                    reports.append(payload['report'])
                    options.extend(payload['options'])
                    additional.extend(payload['additional'])
                    edition_profiles[candidate]=payload['profile']
                    country_keys[candidate]=payload['country']
                    if payload['domestic'] is not None:
                        domestic[candidate]=payload['domestic']
                    if payload['domestic_year'] is not None:
                        domestic_year[candidate]=payload['domestic_year']
                    manifests[candidate]=proofs[candidate]['manifest']
                    reused_compared.add(candidate)
                summary['positive_comparisons']=dict(reused=len(saved),built=0,
                    not_reused=not_reused,reused_bytes=used_bytes,uncertified=0,not_stored=0)
            if positive_scope:
                from .identification_evidence import digest
                campaign=digest([positive_scope,sorted(ordered)])
                prior=frontier_job.result.get('frontier_search') or {}
                previous=prior.get('components') or {}
                components['membership']=digest([components['membership'],sorted(ordered)])
                changes={'changed_'+key:int(previous[key]!=value) for key,value in components.items()
                         if key in previous}
                from .identification_wait import effort,allowance
                fresh,replay,done,remaining,cached=frontier.adaptive_window(config,
                    [r for r in ordered if r not in reused_compared],exclusions,RELEASE_PARAMS,room,
                    recheck=True,campaign=campaign,
                    cold_limit=discovery_priority.cold_limit(config,ordered,layouts,priorities,prior,campaign))
                cached_only.update(cached)
                rechecked.update(replay)
                campaign_allowance=allowance(config,frontier_job,campaign)
                summary['positive_comparisons'].update(campaign=campaign,components=components,
                    effort=effort(config),allowance=campaign_allowance,extension=campaign_allowance if prior.get('extension')
                    and prior.get('campaign')==campaign and prior.get('effort')==effort(config) else 0,
                    cache_only=len(cached),rejected_projection=not_reused,**frontier.invalidations,**changes)
            else:
                fresh,replay,done,remaining = frontier.window(ordered,exclusions,limit,room)
            requested = fresh+replay
            cached_only.update(replay)
            fresh_pending.update(fresh)
            summary.setdefault('search_stages', []).append('Recording fallback')
            summary['fallback'] = dict(shown=len(requested),available=len(extra),
                offset=0,window=len(fresh),replayed=len(replay),scanned=done,
                ordered=len(ordered),remaining=remaining,pending_fresh=len(fresh),
                replay_omitted=done-len(replay),filtered=len(extra)-len(shortlist),
                requested=len(requested),compared=0,capped=len(shortlist)-len(requested)-len(saved),
                unexamined=len(shortlist)-len(saved),frontier_compared=done+len(saved),
                frontier_remaining=remaining,frontier_live_omitted=len(shortlist)-len(requested)-len(saved),
                frontier_reused_excluded=reused,
                excluded_barcode=sum(exclusions.get(r)=='barcode' for r in extra),
                excluded_group=sum(exclusions.get(r)=='release_group' for r in extra),
                excluded_slot_recording=sum(exclusions.get(r)=='slot_recording' for r in extra),
                excluded_track=sum(exclusions.get(r)=='track' for r in extra),
                excluded_membership=sum(exclusions.get(r)=='membership' for r in extra),
                provisional=sum(priorities[r][0]>0 for r in shortlist),
                conflicting=sum(priorities[r][0]>0 for r in extra),
                supported=sum(priorities[r][0]==0 and priorities[r][1]<0 for r in shortlist))
            yield from requested
            return
        if extra:
            # Offset is in the ordered browse list, before cache-dependent
            # filtering. New cache entries must not reset or skip the next page.
            ordered = extra
            # Keep the same order while new cached contradictions are learned.
            # The cursor covers the raw sorted list, not a changing filter.
            signature_data = [data.get('sha256'),sorted(release_ids),ordered,sorted(recording_seeds | variants),mode]
            if arrangement_editions:
                signature_data.append(sorted(arrangement_editions))
            signature = manifest_key(signature_data)
            same = resume.get('signature')==signature
            start = resume.get('next',0) if same else 0
            if type(start) is not int or not 0<=start<=len(ordered):
                start=0
            previous_pending = resume.get('pending',[]) if same else []
            if not isinstance(previous_pending,list):
                previous_pending=[]
            pending = [r for r in ordered[:start] if r in previous_pending]
            if start==len(ordered) and not pending:
                start=0
            room = 96-len(release_ids)
            previous = resume.get('best') if same else None
            if not isinstance(previous,list):
                previous=[]
            prior = set(ordered[:start])
            preferred = [rid for rid in previous[:8] if isinstance(rid,str) and rid in prior]
            # Keep the best previously compared leads and the most recent
            # chunk in view even after passing the full-assignment budget.
            earlier = list(dict.fromkeys(preferred+ordered[:start][-8:]+ordered[:start]))
            inspect = (ordered[start:start+limit]+earlier[:16]+ordered[start+limit:start+96]+earlier[16:])[:96]
            if background and not conflict and not codes['invalid']:
                exclusions.update(cached_exclusions(config,[r for r in inspect if r not in arrangement_editions],
                                                        tags,codes,recording_seeds | variants))
            shortlist = [rid for rid in ordered if not exclusions.get(rid)]
            cursor=start
            # On interruption the cursor alone must not mark those requests
            # complete. Reserve up to four slots for unfinished prior requests
            # while still allowing the search to advance.
            fresh=[r for r in pending if not exclusions.get(r)][:min(4,limit)]
            while cursor<len(ordered) and len(fresh)<limit:
                rid=ordered[cursor]
                cursor+=1
                if not exclusions.get(rid):
                    fresh.append(rid)
            # No hidden network calls for replay. Reserve space for new work;
            # expired evidence never counts toward completed comparisons.
            replay = [r for r in earlier if not exclusions.get(r) and r not in pending and r not in fresh][:room-len(fresh)]
            cached_only.update(replay)
            requested = fresh + replay
            # Persist the uncompleted window before I/O. A failed provider
            # request never becomes a cache-only replay solely from its cursor.
            fresh_pending.update(r for r in pending if not exclusions.get(r))
            fresh_pending.update(fresh)
            if cursor>0:
                summary['membership_resume']=dict(signature=signature,next=cursor,
                    pending=[r for r in ordered if r in fresh_pending])
            summary.setdefault('search_stages', []).append('Recording fallback')
            summary['fallback'] = dict(shown=len(requested),available=len(extra),
                offset=start,replayed=len(replay),window=len(fresh),scanned=cursor,
                pending_fresh=len(fresh_pending),
                ordered=len(ordered),remaining=len(ordered)-cursor,
                replay_omitted=sum(not exclusions.get(r) for r in earlier)-len(replay),
                excluded_slot_recording=sum(exclusions.get(r)=='slot_recording' for r in extra),
                excluded_track=sum(exclusions.get(r)=='track' for r in extra),
                excluded_membership=sum(exclusions.get(r)=='membership' for r in extra),
                filtered=len(extra)-len(shortlist),requested=len(requested),compared=0,
                excluded_barcode=sum(exclusions.get(r)=='barcode' for r in extra),
                excluded_group=sum(exclusions.get(r)=='release_group' for r in extra),
                provisional=sum(priorities[r][0]>0 for r in shortlist),
                conflicting=sum(priorities[r][0]>0 for r in extra),
                supported=sum(priorities[r][0]==0 and priorities[r][1]<0 for r in extra),
                capped=len(shortlist)-len(requested),unexamined=len(shortlist))
            if len(shortlist)>len(requested):
                search_gap(summary, 'fallback_limit')
            yield from requested

    recovery_available=background and validated_release is None and mode=='standard'
    from . import search_metrics

    def checked_order():
        try:
            yield from discovery_order()
        except Exception as exc:
            # Keep discoveries for inspection. They never authorize a retry placement.
            search_metrics.comparisons(summary)
            exc.identification_snapshot = dict(options=len(options), editions=len(release_ids),
                                               stages=len(summary.get('search_stages') or []))
            raise

    fresh_candidates = []
    for rid in checked_order():
        start_options,start_additional=len(options),len(additional)
        if frontier is not None and rid in fresh_pending:
            frontier.record(rid,'in_progress')
        try:
            sources=[]
            try:
                release=validated_release if validated_release is not None else release_detail(
                    config,rid,cache_only=rid in cached_only,sources=sources)
            except ReleaseEvidenceError as fault:
                if getattr(fault,'backup_attempted',False):
                    summary['manifest_recovery']='exhausted'
                    raise
                # One fresh full response per pass. Never splice partial lists,
                # bypass cooldowns or convert a cache-only read into a request.
                if not recovery_available or rid in cached_only:
                    raise
                recovery_available=False
                summary['manifest_recovery']='attempted'
                sources=[]
                release=release_detail(config,rid,sources=sources)
                if release is not None:
                    summary['manifest_recovery']='recovered'
            if release is None and rid in cached_only:
                search_gap(summary,'expired_membership')
                if frontier is not None and rid in frontier.rows:
                    frontier.record(rid,'retryable',reason='cache_expired')
                fresh_pending.add(rid)
                continuation = summary.get('membership_resume')
                if continuation is not None and rid not in continuation['pending']:
                    continuation['pending'].append(rid)
                summary['fallback']['pending_fresh']=len(fresh_pending)
                complete=False
                continue
        except ReleaseEvidenceError as exc:
            if frontier is not None and rid in frontier.rows:
                frontier.record(rid,'unresolved',reason='invalid_manifest')
            search_gap(summary, 'invalid_manifest')
            complete=False;rejected+=1
            record_rejection(rejections,rid,str(exc))
            continue
        except providers.InvalidResponse:
            if frontier is not None and rid in frontier.rows:
                frontier.record(rid,'retryable',reason='invalid_response')
            search_gap(summary, 'invalid_response')
            complete=False;rejected+=1
            record_rejection(rejections,rid,'Invalid or mismatched provider response')
            continue
        if not release:
            if frontier is not None and rid in frontier.rows:
                frontier.record(rid,'unresolved',reason='missing_release')
            search_gap(summary, 'missing_release')
            complete=False;rejected+=1
            record_rejection(rejections,rid,'Release not found')
            continue
        # A validated rival can determine uniqueness without producing a
        # placement. Keep the exact observation before any exclusion.
        expires=None
        origin=release_pages.origin(sources)
        if background and rows and rid not in sparse_only and rid not in arrangement_editions:
            expires=retain_response(config,summary,'release/'+rid,RELEASE_PARAMS,release,sources)
        elif frontier is not None and rid in frontier.rows:
            # Advisory leads may advance acquisition without becoming decision inputs.
            from .provider_frontier import response_certificate
            _,expires=response_certificate(config,'release/'+rid,RELEASE_PARAMS,release,sources,require_origin=True)
        if (frontier is not None and rid in frontier.rows and rid not in arrangement_editions
                and not conflict and not codes['invalid']):
            from .provider_frontier import certificate
            negative = manifest_exclusion(release,tags,codes,recording_seeds | variants)
            if negative and expires:
                key = providers.request_key(config,'release/'+rid,RELEASE_PARAMS)[2]
                manifest = manifest_key(release)
                frontier.record(rid,'excluded',reason=negative,cache_key=key,manifest=manifest,
                                expires=expires,origin=origin,exclusion_scope=proof_scope)
                certificates[rid] = certificate(frontier.rows[rid],origin)
                search_metrics.compared_release(rid,[],excluded=True)
                exclusions[rid] = negative
                fresh_pending.discard(rid)
                continue
        report = {}
        if (background and rows and rid in release_ids and existing['album']
                and m.discovery_text(release.get('title'))==m.discovery_text(existing['album'])):
            position=m.number_key(existing['tracknumber'])
            disc=m.number_key(existing['discnumber']) or ('1' if len(release['media'])==1 else '')
            if position.isdecimal() and len(position)<=6 and any(
                    str(d['position'])==disc and int(position)>len(d['tracks']) for d in release['media']):
                outside_groups.add(release['release-group']['id'])
        alias = edition_evidence.album_alias(existing['album'], release)
        facts = edition_evidence.release_facts(release, tags)
        year_match = edition_evidence.folder_year(hints, tags, release)
        fallback = rid not in release_ids
        if fallback and 'fallback' in summary:
            if rid in fresh_pending:
                fresh_pending.remove(rid)
                continuation=summary.get('membership_resume')
                if continuation:
                    continuation['pending']=[r for r in continuation['pending'] if r!=rid]
                summary['fallback']['pending_fresh']=len(fresh_pending)
            summary['fallback']['compared'] += 1
            summary['fallback']['unexamined'] -= 1
        proof = {}
        manifests[rid] = manifest_key(release)
        if rows:
            variants_needed = not explicit and len(release_ids)>1
            comparison = edition_evidence.comparison_facts(
                release, manifests[rid], background=background, domestic=variants_needed,
                sections=variants_needed and rid in primary)
            country_keys[rid] = comparison['country_key']
            if background:
                edition_profiles[rid] = comparison['profile']
            if comparison['domestic'] is not None:
                domestic[rid] = comparison['domestic']
                domestic_year[rid] = comparison['domestic_year']
            if comparison['sections'] is not None:
                manifest_sections[rid] = comparison['sections']
            del comparison
            compared_rows = rows
            proof = {}
            if (background and explicit and mode == 'standard' and rid in primary and complete
                    and ids['musicbrainz_albumid'] == {rid}
                    and not conflict and existing['artist'] and existing['title']
                    and 'isrc' in codes['multiple'] and len(acoustic_hits) > 1
                    and config.get('IDENTIFY_PROFILE') in ('balanced','permissive','best_match')):
                proof = routes.compare_competition(config, data, release, competition, duration, rows)
                summary['acoustic_comparison'] = proof
                if len(acoustic_hits) > routes.MAX_SHARED_RECORDINGS:
                    proof['over_budget'] = True
                if proof.get('delayed') and proof.get('provider_wait'):
                    wait=proof['provider_wait']
                    summary.update(temporary_provider=wait['provider'],provider_wait=wait,
                                   shared_cooldown=not wait['requested'])
                if proof['resolved'] and (proof['basis'] != 'timing' or routes.timing_supported(proof)):
                    # Never persist this allowance on a peer observation.
                    anchors = proof.get('anchors',{}) if proof.get('album_basis') else {}
                    compared_rows = [dict(rows[0], shared_slot=proof['track']), *[
                        dict(p, retained_slot=anchors[p['job']]['track']) if p['job'] in anchors else p
                        for p in rows[1:]]]
            inspect_track = proof.get('track') if (not proof.get('resolved') or proof.get('repeated_guest')
                                                    or proof.get('album_basis') or proof.get('title_equivalence')
                                                    or proof.get('basis') in ('slot_disjoint','slot_mixed')) else None
            if (background and mode=='standard' and ids['musicbrainz_albumid']=={rid}
                    and 'isrc' in codes['multiple'] and len(ids['musicbrainz_releasetrackid'])==1
                    and (not acoustic_hits or len(acoustic_hits)>routes.MAX_SHARED_RECORDINGS)):
                inspect_track = next(iter(ids['musicbrainz_releasetrackid']))
            short_slot = ''
            if background and explicit and mode=='standard' and rid in primary and complete and not conflict:
                short_slot = routes.short_track_slot(config,data,release,summary=summary)
                if summary.get('short_track_issue'):
                    search_gap(summary,'short_track_credit')
                    complete=False
                if short_slot:
                    compared_rows = [dict(rows[0],short_slot=short_slot),*rows[1:]]
                    inspect_track = short_slot
            if fallback and positive_scope:
                row_count=1+sum(not p['release'] or p['release']==rid for p in compared_rows[1:])
                slots=sum(len(d['tracks']) for d in release['media'])
                if 2*row_count*row_count*(slots+row_count)>comparison_budget[0] and positive_built and track_assignment.shape_valid(release):
                    frontier.record(rid,'retryable',reason='assignment_budget')
                    break
            report = track_assignment.assess(compared_rows,release,config,comparison_budget,
                bases=summary.get('bases'), inspect_track=inspect_track)
            if background and config.get('IDENTIFY_PROFILE')=='best_match':
                from .best_match import observe as observe_assignment
                observe_assignment(report, rows, release)
            if proof.get('neighbors'):
                from .recording_constraints import conditional_assignment
                conditional_assignment(rows,release,config,proof,comparison_budget,summary.get('bases'))
                # Report the actual solve separately from pre-solve eligibility.
                assigned_slots = {p['job']:(str(p['disc']),str(p['track']),p.get('recording_id'),p.get('track_id'))
                                  for p in report.get('positions',[]) if p.get('evidence_scope') in ('unique_acoustic','retained_replay')}
                for peer in proof['neighbors']:
                    if peer['recording']:
                        peer['assigned'] = assigned_slots.get(peer['job'])==(peer['disc'],peer['position'],
                            peer.get('recording_id'),peer.get('track_id'))
                proof['assigned_peer_count'] = sum(p.get('assigned',False) for p in proof['neighbors'])
            if report.get('incomplete'):
                search_gap(summary, report.get('incomplete_reason','tracklist_shape'))
            if not conflict and not report.get('incomplete') and len(ids['musicbrainz_releasetrackid'])==1:
                tagged_track = next(iter(ids['musicbrainz_releasetrackid']))
                report['missing_tagged_track'] = not any(t['id']==tagged_track
                    for medium in release['media'] for t in medium['tracks'])
            if rid in common:
                report['witnesses']=album_consensus.support(rows,release,report,config)
            reports.append(report)
        date_evidence=observe_date(release)
        event_date=(date_evidence.get('source')=='release_event' and date_evidence.get('status')=='corroborated'
                    and rid in primary and len(tags.get('date') or [])==1
                    and edition_evidence.compatible_dates([existing['date'],date_evidence['date']])
                    and not codes['invalid'] and not codes['multiple'] and m.compare_tag('date',existing['date'],date_evidence['date']) is True
                    and background and bool(rows) and mode=='standard' and not conflict
                    and config.get('IDENTIFY_PROFILE') in ('balanced','permissive','best_match'))
        release_date = date_evidence['date'] if event_date or date_evidence['status']=='present' else ''
        country = release['country'] if valid_territory(release.get('country')) else ''
        # A missing or malformed value cannot establish a contradiction.
        calendar_conflicts = [field for field, value in (('date', release_date), ('releasecountry', country))
                              if len(tags.get(field) or [])==1 and m.compare_tag(field, existing[field], value) is False]
        from .edition_layout import profile as layout_profile
        layout_context=layout_profile(tags,release,rows,config)
        rights_hint = edition_evidence.copyright_hint(release,tags)
        album_track_count = sum(len(m['tracks']) for m in release['media'])
        for medium in release['media']:
            total_scope = routes.total_scope(tags, medium, release)
            totals_conflict = total_scope != 'consistent'
            for track in medium['tracks']:
                rec=track['recording']
                if manual_recordings is not None and rec['id'] not in manual_recordings:
                    continue
                text={'title':track.get('title') or rec.get('title',''),'artist':m.artist_credit(track.get('artist-credit') or rec.get('artist-credit')),
                    'album':release.get('title',''),'albumartist':m.artist_credit(release.get('artist-credit')),
                    'date':release_date,'tracknumber':str(track['position']),'discnumber':str(medium['position']),'releasecountry':country}
                # Embedded tags require positive agreement for automatic placement.
                mismatches=[k for k,v in existing.items() if v and m.compare_tag(k,v,text[k]) is not True]
                if alias and 'album' in mismatches:
                    mismatches.remove('album')
                known_duration=track.get('length') or rec.get('length') or 0
                delta = abs(known_duration-duration) if known_duration > 0 and duration > 0 else None
                # Path evidence is advisory. Missing provider values are not contradictions.
                hint_fields = (('artist','artist_hint'), ('title','title_hint'), ('album','album_hint'),
                               ('albumartist','albumartist_hint'), ('tracknumber','track_hint'),
                               ('discnumber','disc_hint'), ('date','year_hint'))
                differences = {key for key, field in hint_fields
                               if m.compare_tag(key, hints.get(field), text[key]) is False}
                if 'album' in differences and edition_evidence.album_alias(hints.get('album_hint',''), release):
                    differences.remove('album')
                differences.update(hints.get('conflicts', []))
                if year_match == 'original':
                    differences.discard('date')
                hint_conflicts = sorted(differences)
                rid_match=rec['id'] in ids['musicbrainz_recordingid'] or rec['id'] in ids['musicbrainz_trackid']
                tid_match=track['id'] in ids['musicbrainz_releasetrackid'] or track['id'] in ids['musicbrainz_trackid']
                title_match=bool(existing['title']) and 'title' not in mismatches
                matched = (rid_match or tid_match or title_match or extra_release or manual_query
                           or rec['id'] in discovered_recordings or (not existing['title'] and
                           m.normalize(text['title'])==m.normalize(hints.get('title_hint',''))))
                relation, version_sources = m.compare_titles(tags, hints, text['title'], rec['title'])
                suggested=rec['id'] in suggestions or relation in ('same', 'fragment') or (rid in sparse_only and rec['id'] in sparse_recordings)
                assigned=report.get('focus')==track['id']
                # A base-title match on an already discovered edition can
                # be shown even if the original title includes several suffixes.
                base = (arrangement or existing['title']) if rid in arrangement_editions else (arrangement if not matched and not suggested else '')
                related = bool(base and m.credit_matches(track.get('artist-credit') or rec.get('artist-credit'),
                    existing['artist']) and m.discovery_text(base)==m.discovery_text(
                        m.arrangement_base(text['title']) or text['title']))
                if rid in arrangement_editions and not related:
                    continue
                # Search-only suffix removal cannot authorize a performance.
                version_lead=bool(discovery_title and not matched and not suggested
                    and m.title_relation(discovery_title,text['title'])=='same'
                    and m.credit_matches(track.get('artist-credit') or rec.get('artist-credit'),existing['artist']))
                corroborated=(report.get('best_match_inputs',{}).get('album_support') or {}).get('track')==track['id']
                variant = related or (version_lead and not corroborated) or (fallback and rec['id'] in variants)
                suggested=suggested or version_lead
                suggested=suggested or assigned or variant
                # Keep a missing tagged slot separate until every automatic
                # comparison has finished. It cannot enter ranking or consensus.
                tagged_slot = (background and explicit and rid in ids['musicbrainz_albumid']
                    and not conflict and rows and not report.get('incomplete')
                    and m.number_key(existing['tracknumber']) == str(track['position'])
                    and (m.number_key(existing['discnumber']) == str(medium['position'])
                         or not existing['discnumber'] and len(release['media']) == 1))
                if not matched and not suggested and not expand and not tagged_slot:
                    continue
                id_conflict=bool((ids['musicbrainz_albumid'] and rid not in ids['musicbrainz_albumid']) or
                    (ids['musicbrainz_recordingid'] and rec['id'] not in ids['musicbrainz_recordingid']) or
                    (ids['musicbrainz_releasetrackid'] and track['id'] not in ids['musicbrainz_releasetrackid']) or
                    (ids['musicbrainz_trackid'] and not ids['musicbrainz_trackid'] & {rec['id'],track['id']}))
                corroborated_text=bool(existing['title'] and existing['artist'] and existing['album'])
                positioned=bool(existing['tracknumber'] and (existing['discnumber'] or len(release['media'])==1))
                corroborated_id=explicit and (rid_match or tid_match) and (positioned or bool(existing['title'] and (existing['artist'] or existing['album'])))
                tolerance = config.get('IDENTIFY_DURATION_MS',2000)
                if not corroborated_id:
                    tolerance = min(tolerance, 2000)
                credit = credit_comparison.compare(tags, release, track, rec)
                if credit['status'] in ('partial','contradictory') and 'artist' not in mismatches:
                    mismatches.append('artist')
                identifier_values = {}
                code_evidence=identifiers.compare(codes, release, rec, snapshot=identifier_values)
                code_evidence.update(facts)
                code_evidence.update(identifiers.credits(tags,release,track,rec, snapshot=identifier_values))
                code_evidence.update(disc_evidence.compare(data.get('disc_evidence',{}),medium))
                code_conflict = (not explicit and bool(codes.get('barcode')) and code_evidence.get('barcode') != 'match'
                                 or 'different' in code_evidence.values()
                                 or identifiers.unresolved(codes, code_evidence))
                recording_conflict=bool(acoustic_hits and rec['id'] not in acoustic_hits)
                version_conflict=m.version_conflict(tags,text['title'],rec['title'])
                # Preserve competing preliminary matches until the final version gate.
                eligible=background and not recording_conflict and not totals_conflict and relation!='version difference' and rid in primary and not code_conflict and bool(matched) and not conflict and not mismatches and not id_conflict and delta is not None and delta<=tolerance and (corroborated_text or corroborated_id) and bool(text['date'] and text['albumartist'])
                if fallback and not variant and rec['id'] not in recording_seeds:
                    continue
                timing_penalty = MISSING_DURATION_PENALTY if delta is None else min(30, delta/1000)
                score=100-10*len(mismatches)-30*int(id_conflict)-timing_penalty-2*len(hint_conflicts)
                destination = options if matched or suggested else tagged_slots if tagged_slot else additional
                destination.append({'release_id':rid,'track_id':track['id'],'recording_id':rec['id'],'disc':medium['position'],'position':track['position'],
                    'version_conflict':version_conflict, 'invalid_identifiers':codes['invalid'],
                    'text':text,'title_relation':relation,'identifiers':code_evidence,'mismatches':mismatches,'duration_delta_ms':delta,
                    'code_conflict':code_conflict or totals_conflict,'totals_conflict':totals_conflict,
                    'identifier_disagreement':bool(code_conflict), 'total_scope':total_scope,
                    'duration_source':'MusicBrainz release track' if track.get('length') else 'MusicBrainz recording',
                    'release_track_delta_ms':abs(track['length']-duration) if track.get('length') and duration else None,
                    'provider_recording_delta_ms':abs(rec['length']-duration) if rec.get('length') and duration else None,
                    'acoustic_class':acoustid.classification(competition, rec['id']),
                    'unique_acoustic':acoustic_hits=={rec['id']},'recording_conflict':recording_conflict,
                    'single_medium':len(release['media'])==1,
                    'score':score,'outside_tolerance':delta is not None and delta>tolerance,'eligible':eligible,'joint_assignment':assigned,'context_only':rid not in primary,'conflicting_tags':conflict,
                    'matched_fields':[k for k,v in existing.items() if v and k not in mismatches],
                    'placement_conflict':bool(ids['musicbrainz_releasetrackid'] and not conflict
                        and track['id'] not in ids['musicbrainz_releasetrackid']),
                    'explicit_recording_conflict':bool(ids['musicbrainz_recordingid'] and not conflict
                        and rec['id'] not in ids['musicbrainz_recordingid']),
                    'recording_match':rid_match,'placement_match':tid_match,'edition_match':rid in ids['musicbrainz_albumid'],
                    'type_alias':alias, 'recording_fallback':fallback,
                    'copyright_label_hint':rights_hint,
                    'release_group':release['release-group']['id'],
                    'confirmed_single':release['release-group'].get('primary-type')=='Single'
                        and credit['status']=='exact' and m.title_relation(text['title'],rec['title'])=='same',
                    'medium_format':medium.get('format') if isinstance(medium.get('format'),str) else '', 'track_count':len(medium['tracks']),
                    'disc_count':len(release['media']),
                    'album_track_count':album_track_count, **totals,
                    'manual_lookup':bool(extra_release or manual_query),
                    'id_conflict':id_conflict,'filename_conflicts':hint_conflicts,'explicit_ids':bool(rid_match or tid_match)})
                from .version_evidence import observe, wording_proof
                option = destination[-1]
                option['date_evidence']=dict(date_evidence,used=event_date)
                if calendar_conflicts:
                    option['calendar_conflicts'] = calendar_conflicts
                if event_date:
                    option['release_event_date']=True
                if destination is tagged_slots:
                    option.update(tagged_slot_suggestion=True,review_only_tracklist=True,eligible=False,context_only=True)
                    if identifier_values:
                        option['identifier_values']=identifier_values
                    if version_sources:
                        option['version_sources']=version_sources
                    continue
                if config.get('IDENTIFY_PROFILE')=='best_match' and 'albumartist' in mismatches:
                    # Compare complete named contributors, never a substring.
                    album_credit = credit_comparison.members(release.get('artist-credit'))
                    option['album_credit_overlap'] = bool(
                        len(album_credit)==1 and credit['status']=='exact'
                        and existing['albumartist']==existing['artist']
                        and album_credit[0]['id'] in {m['id'] for m in credit['members']})
                if mismatches == ['albumartist'] and rid in ids['musicbrainz_albumid'] and tid_match and rid_match:
                    member = credit_comparison.album_member(tags,release)
                    if member and credit['status']=='exact' and not credit['incomplete_ids']:
                        option['album_member']=member
                if rid in primary and background and tid_match:
                    from .recording_constraints import timing
                    option['placement_timing']=timing(dict(source_ms=duration,
                        recording_ms=rec.get('length'),release_track_ms=track.get('length')),config)
                if totals_conflict and total_scope=='disc_conflict':
                    from .edition_layout import observe as observe_layout
                    layout=observe_layout(layout_context,medium,track)
                    if layout:
                        option['layout_evidence']=layout
                option['version_evidence'] = observe(tags,hints,text['title'],rec['title'],text['album'])
                if version_sources==['recording'] and credit['status']=='exact':
                    structured = wording_proof(text['title'],rec['title'])
                    if structured:
                        option['structured_version_proof'] = structured
                        option['structured_high_confidence'] = rec['id']==high_confidence_hit
                if variant:
                    destination[-1].update(arrangement_suggestion=True, review_only_tracklist=True,eligible=False,context_only=True)
                if rid in artist_ids_found:
                    option['artist_browse'] = True
                if rid in sparse_only:
                    option.update(sparse_suggestion=True,review_only_tracklist=True,eligible=False,context_only=True)
                if rows and inspect_track == track['id'] and report.get('slot_check'):
                    destination[-1]['slot_check'] = report['slot_check']
                if rows and short_slot == track['id']:
                    destination[-1].update(short_track_exact=True,provisional_assignment=True)
                if rows and proof.get('track') == track['id']:
                    if 'peer_count' in proof:
                        destination[-1]['peer_count'] = proof['peer_count']
                    if proof.get('resolved'):
                        destination[-1]['provisional_assignment'] = True
                        if proof.get('album_basis'):
                            destination[-1].update(album_supported=True, consensus_jobs=proof['witnesses'],
                                retained_anchors=proof.get('anchors',{}),
                                album_basis=proof['album_basis'], recording_delta_ms=proof['rows'][rec['id']]['delta'])
                        if proof.get('repeated_guest'):
                            destination[-1].update(repeated_guest=True, slot_check=report.get('slot_check',''))
                    elif not assigned:
                        destination[-1]['assignment_waiting'] = True

                if year_match:
                    destination[-1].update(folder_year_match=year_match, folder_year=hints['year_hint'])
                if 'isrc' in codes['multiple'] and code_evidence.get('isrc') == 'match':
                    destination[-1]['isrc_set_match'] = True
                    destination[-1]['explicit_recording'] = routes.explicit_recording(tags, rec['id'])
                    destination[-1]['isrc_corroborated'] = (
                        routes.explicit_recording(tags, rec['id']) and acoustic_hits == {rec['id']})
                if ('artist' in mismatches or len(credit['members']) > 1 or credit['incomplete_ids']
                        or credit['recording'] != credit['track']):
                    destination[-1]['credit_comparison'] = credit
                    if credit['incomplete_ids']:
                        destination[-1]['incomplete_artist_ids'] = True
                if (hints.get('title_hint') and hints['title_hint'] != text['title']
                        and m.medley_relation(hints['title_hint'], text['title']) == 'same'):
                    destination[-1]['medley_agreement'] = True
                if identifier_values:
                    destination[-1]['identifier_values'] = identifier_values
                if (assigned and background and complete and explicit and total_scope == 'whole_release'
                        and len(release_ids)==1 and rec['id']==high_confidence_hit
                        and (data.get('acoustid') or {}).get('status')=='complete'
                        and credit['status']=='exact' and not codes['multiple']
                        and routes.supported_total(destination[-1],tags,config,report,summary)):
                    destination[-1].update(totals_conflict=False,code_conflict=False,
                                           whole_release_total=True,eligible=bool(text['date'] and matched))
                if background and rows and totals['source_disc_total']==1 and len(release['media'])>1:
                    from . import search_proof
                    search_proof.observe(destination[-1],release,rows,report,data,config,code_conflict)
                if assigned:
                    destination[-1]['exclusion_values'] = edition_evidence.exclusion_values(destination[-1], tags, release)
                if version_sources == ['recording'] and credit['status'] == 'exact':
                    option = destination[-1]
                    kind = m.remix_relation(text['artist'], text['title'], rec['title'], tags.get('remixer'))
                    if not kind:
                        option['mix_difference'] = m.mix_difference(text['title'],rec['title'])
                        if (option['mix_difference']=='extra_credit' and not tags.get('remixer')
                                and background and mode=='standard' and not conflict and not summary.get('provider_wait')
                                and ids['musicbrainz_albumid']=={rid} and ids['musicbrainz_releasetrackid']=={track['id']}
                                and routes.explicit_recording(tags,rec['id']) and not id_conflict):
                            option['remixer_evidence'] = remixer_evidence(config,rec,text['title'])
                    if kind:
                        option['remix_relation'] = kind
                        option['remix_alias' if kind == 'alias' else 'remix_spelling'
                               if kind == 'spelling' else 'remix_credit'] = True
                        option['remix_high_confidence'] = rec['id'] == high_confidence_hit
                    if rec.get('length') and duration:
                        option['recording_delta_ms'] = abs(rec['length'] - duration)
                # Focus-only alias resolution follows the ordinary complete
                # shared comparison, never makes a general alias or a witness.
                option = destination[-1]
                if (proof.get('resolved') and proof.get('basis') == 'timing'
                        and proof.get('track') == track['id'] and proof.get('title_equivalence')
                        and version_sources == ['recording'] and not version_conflict
                        and option.get('remix_relation') == proof['title_equivalence']
                        and not option.get('context_only') and not option.get('recording_fallback')
                        and not option.get('id_conflict') and not option.get('code_conflict')
                        and not option.get('recording_conflict') and not option.get('conflicting_tags')
                        and not option.get('mismatches') and not option.get('filename_conflicts')
                        and not option.get('outside_tolerance') and bool(text['date'] and text['albumartist'])
                        and option.get('duration_delta_ms') is not None and option['duration_delta_ms'] <= 1000):
                    option.update(remix_exception=True, original_title_relation=relation,
                                  title_relation='same', eligible=True)
                if (proof.get('resolved') and proof.get('basis') == 'slot_mixed'
                        and proof.get('track') == track['id'] and not tags.get('date') and not text['date']
                        and date_evidence['status']=='missing' and not date_evidence.get('invalid_country')
                        and bool(text['albumartist']) and relation=='same' and not version_conflict
                        and not any(option.get(k) for k in ('context_only','recording_fallback','id_conflict',
                            'code_conflict','recording_conflict','conflicting_tags','mismatches',
                            'filename_conflicts','outside_tolerance')) and option.get('duration_delta_ms') is not None
                        and all(option['identifiers'].get(k)=='match' for k in
                                ('barcode','musicbrainz_artistid','musicbrainz_albumartistid','musicbrainz_releasegroupid'))):
                    option.update(eligible=True, dateless_exact=True)
                if version_sources or version_conflict:
                    destination[-1]['version_sources'] = version_sources
                    if version_conflict or 'recording' in version_sources:
                        destination[-1]['version_recording_title'] = rec['title']
                if delta is None:
                    destination[-1]['missing_duration_penalty'] = timing_penalty
        if not report.get('incomplete'):
            search_metrics.compared_release(rid,options[start_options:])
        if frontier is not None and rid in frontier.rows:
            if report.get('incomplete'):
                reason=report.get('incomplete_reason','tracklist_shape')
                frontier.record(rid,'retryable' if reason=='assignment_budget' else 'unresolved',reason=reason)
            else:
                live_compared.add(rid)
                if rid not in rechecked:
                    fresh_candidates.extend(options[start_options:])
                manifest=manifests[rid]
                projection={}
                if positive_scope:
                    from .frontier_comparison import encode
                    projection=encode(rid,positive_scope,manifest,report,options[start_options:],
                        additional[start_additional:],edition_profiles.get(rid),country_keys.get(rid),
                        domestic.get(rid),domestic_year.get(rid))
                cert=frontier.compared(config,rid,RELEASE_PARAMS,manifest,origin=origin,expiry=expires,
                    comparison_scope=positive_scope,comparison=projection)
                if positive_scope:
                    metrics=summary['positive_comparisons']
                    if cert:
                        positive_certificates[rid]=dict(cert,comparison_scope=positive_scope,
                            comparison_digest=projection.get('digest'),reused=False)
                        if projection:
                            positive_built.add(rid)
                            metrics['built']+=1
                        else:
                            metrics['not_stored']+=1
                    else:
                        metrics['uncertified']+=1
                        search_gap(summary,'expired_membership')
                        complete=False
    if frontier is not None and summary.get('fallback'):
        # Distinguish durable acquisition progress from actual current
        # coverage: a fresh or certified exact-scope comparison is required.
        from .provider_frontier import current_certificates
        if not current_certificates(certificates):
            search_gap(summary,'expired_membership')
            complete = False
        if certificates:
            summary['frontier_exclusions'] = certificates
        if positive_scope:
            if not current_certificates(positive_certificates):
                search_gap(summary,'expired_membership')
                complete=False
            if positive_certificates:
                summary['frontier_comparisons']=positive_certificates
            if reused_compared:
                summary['comparison_peer_jobs']=[row['job'] for row in rows[1:]]
        active = [r for r in frontier.rows if not exclusions.get(r)]
        completed = sum(frontier.current(r) for r in active)
        facts = summary['fallback']
        previous = facts['frontier_compared']
        covered=live_compared | reused_compared
        omitted = len(set(active)-covered)
        facts.update(frontier_new=max(max(0,completed-previous),len(positive_built))+len(certificates)-facts['frontier_reused_excluded'],
            frontier_compared=completed, frontier_certified_excluded=len(certificates),
            frontier_remaining=omitted if positive_scope else len(active)-completed, frontier_live_omitted=omitted,
            unexamined=omitted, filtered=len(frontier.rows)-len(active),
            pending_fresh=len(fresh_pending), compared=len(covered),
            frontier_live_compared=len(live_compared),frontier_reused_compared=len(reused_compared))
        # Unresolved manifest defects remain rivals, never exclusions. Report
        # them independently of work still available for an advancing campaign.
        from .provider_frontier import MANIFEST_DEFECTS
        defects={rid:frontier.rows[rid].reason for rid in active if rid not in covered
                 and frontier.rows[rid].state=='unresolved' and frontier.rows[rid].reason in MANIFEST_DEFECTS}
        summary['frontier_defects']=defects
        remaining = set(active)-covered
        summary['frontier_work']=dict(defective=len(defects),searchable=max(0,omitted-len(defects)),
            remaining_supported=sum(priorities[r][0]==0 and priorities[r][1]<0 for r in remaining),
            remaining_layout_match=sum(layouts.get(r)==0 for r in remaining),
            remaining_layout_conflict=sum(layouts.get(r)==2 for r in remaining),
            **{reason:sum(v==reason for v in defects.values()) for reason in MANIFEST_DEFECTS})
        if positive_scope:
            summary['positive_comparisons'].update(required=len(active),covered=len(covered),
                unresolved=omitted,certified_excluded=len(certificates),live=len(live_compared))
            stats=summary['positive_comparisons']
            # Count historical repeats even if the frontier key changed.
            # Only immutable, earlier observations for this job are relevant.
            from .models import Evidence
            repeats=Evidence.objects.filter(job=frontier_job,kind='provider_frontier_v1',
                payload__attempt__lt=frontier_job.attempts,payload__state='compared',
                payload__release_id__in=sorted(live_compared)).values_list('payload__release_id',flat=True).distinct().count()
            all_keys = discovery_priority.productive(options)
            prior_ids = reused_compared | rechecked
            previous_keys = discovery_priority.productive(o for o in options if o.get('release_id') in prior_ids)
            stats.update(new_hypotheses=len((all_keys-previous_keys) & discovery_priority.productive(fresh_candidates)),
                         viable_hypotheses=len(all_keys))
            stats.update(new_comparisons=len(live_compared)-repeats,repeated_comparisons=repeats,
                         cache_rechecked=len(live_compared & rechecked),charged=len(live_compared-rechecked))
            stats['effort_reached']=bool(omitted and stats['effort']!='exhaustive'
                and stats['charged']>=stats['allowance'])
        for reason, key in (('barcode','barcode'),('release_group','group'),('track','track'),
                            ('slot_recording','slot_recording'),('membership','membership')):
            facts['excluded_'+key] = sum(exclusions.get(r)==reason for r in frontier.rows)
        if omitted:
            if not summary.get('search_gaps',{}).get('fallback_limit'):
                search_gap(summary,'fallback_limit')
            complete = False
    if summary.get('membership_resume') and summary.get('fallback'):
        # Ranking can only order the next cache replay. Never carry a prior
        # placement, authorization or identifier verdict into the next solve.
        scores = {}
        for o in options:
            if o.get('recording_fallback'):
                rid=o['release_id']
                scores[rid]=max(scores.get(rid,float('-inf')),o['score'])
        summary['membership_resume']['best']=sorted(scores,key=lambda k:(-scores[k],k))[:8]
    from .album_memberships import summary_current
    if summary.get('invalid_recording_rows'):
        complete=False
    if not summary_current(config,summary):
        search_gap(summary,'membership_changed')
        complete=False
    for option in options+additional:
        evidence = option.get('date_evidence', {})
        if option.get('sparse_suggestion') or unresolved_date(evidence):
            option['eligible']=False
    if rows:
        edition_evidence.mark_conflicts(options, reports, summary)
    calendar_rivals = {o['release_id'] for o in options+additional if unresolved_rival(o)}
    if calendar_rivals:
        summary['unresolved_calendar_editions'] = len(calendar_rivals)
        complete = False
    if rows:
        summary['incomplete'] |= not complete
        ranked=track_assignment.rank(reports,summary)
        index={r['release']:r for r in ranked}
        if edition_profiles:
            from .edition_comparison import observe as compare_editions
            summary['edition_comparison'] = compare_editions(edition_profiles,ranked)
        for option in options:
            report=index[option['release_id']]
            option['album_rank']=report.get('rank')
            if option['joint_assignment'] and report.get('numbering_run'):
                option['numbering_run'] = report['numbering_run']
            if option['joint_assignment']:
                if report.get('protected_jobs'):
                    option['collision_peers'] = report['protected_jobs']
                option['assignment_margin']=report['margin']
                option['assignment_tied']=report['tied'] or report['competing']
                if len(rows)>1 and not (summary['incomplete'] or option['assignment_tied']
                        or report['collisions'] or report['order_breaks']):
                    option['score']+=min(8, report['matched'])*1.0/report['rank']
    viable=[c for c in options if c['eligible']]
    # Text-only automation requires independently populated, exact album-level
    # metadata, disc/track position, date and duration, and a single full result.
    strong_text=all(existing[k] for k in ('title','artist','album','albumartist','date','tracknumber','discnumber','releasecountry'))
    winner=None
    if complete and len(viable)==1:
        if explicit and viable[0]['explicit_ids']:
            winner=viable[0]
            winner['route']='Embedded IDs and album-wide track count' if winner.get('whole_release_total') else 'Embedded IDs'
        elif not explicit and strong_text and existing['date']==viable[0]['text']['date'] and viable[0]['recording_id'] in discovered_recordings:
            winner=viable[0]
            winner['route']='Complete metadata'
    if (not viable and explicit and complete and background and rows and mode in ('standard','ids')
            and not conflict and not summary.get('incomplete')):
        aliases = [o for o in options if routes.verified_remix(o, tags, summary, config)]
        matches = [o for o in options if routes.verified_credit(o, tags, summary, config, hints)]
        structured = [o for o in options if routes.verified_structured_version(o,tags,summary,config)
                      and o not in aliases] if mode=='standard' else []
        if len(aliases) == 1 and not matches and not structured:
            winner = aliases[0]
            winner.update(remix_exception=True, original_title_relation=winner['title_relation'],
                          title_relation='same', eligible=True, route='Corroborated remix name')
            summary['remix_exception'] = True
            summary['remix_relation'] = winner['remix_relation']
            if winner.get('remix_relation') == 'remix hyphen':
                winner['route'] = 'Corroborated remix punctuation'
            if winner.get('remix_relation') == 'remixer word order':
                winner['route'] = 'Corroborated remixer word order'
            if winner.get('remix_spelling'):
                winner['route'] = 'Corroborated remix spelling'
                summary['remix_spelling'] = True
        if len(matches) == 1 and not aliases and not structured:
            winner = matches[0]
            status = winner['credit_comparison']['status']
            winner.update(credit_exception=status, original_mismatches=['artist'],
                          mismatches=[], eligible=True, route='Corroborated '+status+' artist credit')
            summary['credit_exception'] = status
        if len(structured)==1 and not aliases and not matches:
            winner=structured[0]
            winner.update(structured_version_exception=True,original_title_relation=winner['title_relation'],
                          title_relation='same',eligible=True,route='Corroborated structured version wording')
    # Resolve one narrow textual discrepancy only after exhaustive ranking.
    # Keep both raw tags and the original mismatch for audit and approval.
    if (not winner and not viable and explicit and complete and background and rows and mode in ('standard','ids')
            and not conflict and not summary.get('incomplete')):
        supported = [(c, routes.descriptive_route(c,tags,summary,codes,config)) for c in options]
        supported = [(c, field) for c,field in supported if field]
        if len(supported)==1:
            candidate,field = supported[0]
            hint = hints.get(field+'_hint')
            if field not in hints.get('conflicts',[]) and routes.description_hint(field,hint,candidate,tags):
                if (field == 'album' and hint and not m.description_difference(field,hint,candidate['text'][field])
                        and m.compare_tag(field,hint,candidate['text'][field]) is not True):
                    candidate['album_hint_colon']=True
                winner = candidate
                winner.update(description_field=field, original_mismatches=list(candidate['mismatches']),
                              mismatches=[], eligible=True, route='Corroborated '+field+' description')
                summary['description_field']=field
    if (not winner and not viable and explicit and complete and background and rows
            and not conflict and not summary.get('incomplete') and mode=='standard'
            and (data.get('acoustid') or {}).get('status')=='complete'):
        supported = [c for c in options if routes.verified_album_member(c,tags,summary,config,hints)]
        if len(supported)==1:
            winner=supported[0]
            winner.update(album_member_exception=True,original_mismatches=['albumartist'],
                          mismatches=[],eligible=True,route='Corroborated album credit member')
    # Only the separately checked country exception can resolve tied viable editions.
    if (not winner and background and rows and complete and not summary['incomplete']
            and mode in ('standard','ids') and len(viable)<=1):
        alternatives=[(c,routes.route(c,existing,codes)) for c in options]
        supported=[(c,route) for c,route in alternatives if route]
        if len(supported)==1 and (not viable or supported[0][0] is viable[0]):
            candidate,route=supported[0]
            if not any(other is not candidate and routes.compatible(other)
                       and other.get('joint_assignment') and other.get('album_rank')==1
                       for other in options):
                winner=candidate
                winner.update(route=route,eligible=True)
    if (not winner and rows and background and complete and not explicit and not conflict
            and len(viable)==1 and len(reports)==1 and not codes['invalid'] and not codes['multiple']
            and not any(reports[0].get(k) for k in ('incomplete','collisions','order_breaks','competitors','unmatched'))
            and not competition['hits'] and not acoustid.evidence(data.get('acoustid'))['scores']
            and (data.get('acoustid') or {}).get('status') in ('too_short','complete')
            and routes.single_without_hit(viable[0], tags, config, summary)):
        winner = viable[0]
        winner.update(route='Single with track ID, barcode and ISRC', single_without_hit=True)
    if (not winner and rows and background and complete and not explicit and not conflict
            and not codes['invalid'] and not codes['multiple']):
        winner=edition_evidence.decide(options,ranked,summary,tags,config,country_keys,manifests,domestic,domestic_year)
        if summary.get('territory_check') == 'assignment':
            summary['assignment_differences'] = edition_evidence.assignment_differences(ranked,viable,options)
        if summary.get('territory_check') == 'manifest':
            compared = [o for o in options if o['eligible']]
            if compared:
                mode_index = int(len({o['text']['releasecountry'] for o in compared})==1)
                base = manifest_sections.get(compared[0]['release_id'],(None,None))[mode_index]
                summary['manifest_differences'] = sorted({field for o in compared[1:]
                    for field in edition_evidence.manifest_differences(base,
                        manifest_sections.get(o['release_id'],(None,None))[mode_index])})
    if (not winner and common and mode=='standard' and complete and not conflict and rows
            and all(c['release_id'] in common for c in viable) and len(viable)<=1):
        winner=album_consensus.select(options,summary,common,rows)
    if rejected:
        reason=f'Incomplete release lookup: {rejected} release(s) rejected. Compare valid placements or identify manually.'
    elif calendar_rivals:
        reason='A possible release has an invalid date, conflicting events or an invalid territory. Compare the editions manually.'
    elif summary.get('invalid_recording_rows'):
        reason=RECORDING_ROWS_NOTICE
    elif summary.get('short_track_issue'):
        reason=summary['short_track_issue']
    elif not complete and not (extra_release or manual_query):
        reason='Incomplete release lookup. Compare the available placements or retry analysis.'
    elif conflict:
        reason='Conflicting tag values or malformed MusicBrainz identifiers'
    elif len(viable)>1:
        reason=f'{len(viable)} placements fit the evidence. Choose an exact edition and track.'
    elif not options:
        reason='No matching placement found. Search by recording or release.'
    elif not viable and all(o.get('mismatches') == ['artist'] and
                            (o.get('credit_comparison') or {}).get('status') == 'partial' for o in options):
        reason='The file lists only part of the track credit. Check contributors and placement evidence.'
    elif not viable and codes['multiple'] and all(
            identifiers.unresolved(codes, o['identifiers']) for o in options):
        reason='No placement confirms all identifier values together. Compare the saved identifiers.'
    elif not viable:
        reason='No placement meets all tag, identifier, duration and release requirements'
    else:
        reason='The placement needs independent recording or edition evidence'
    if (winner and complete and len(viable) == 1 and winner is viable[0]
            and mode == 'standard' and routes.shared_placement(winner, summary, tags, config)):
        winner['shared_resolution'] = True
        winner['shared_basis'] = summary['acoustic_comparison']['basis']
        winner['route'] = ('Tagged slot, exact ISRCs and recording timing'
                           if winner['shared_basis'] == 'timing' else 'Recording resolved by release slot and ISRC set')
        if winner['shared_basis'] == 'album':
            winner['route'] = 'Tagged recording and independent album tracks'
        elif winner['shared_basis'] == 'slot_disjoint':
            winner['route'] = 'Tagged recording with distinct competing edition slot'
        elif winner['shared_basis'] == 'slot_mixed':
            winner['route'] = 'Tagged recording with distinct slots and competitor timing'
        elif winner.get('remix_exception'):
            winner['route'] = 'Corroborated remix name and competitor timing'
    if background and context:
        summary['acoustic_status'] = ((data.get('acoustid') or {}).get('status','unavailable')
                                      if config.get('IDENTIFY_ACOUSTID',True) else 'disabled')
    if winner and winner.get('short_track_exact'):
        if routes.short_track_placement(winner,summary) and complete and len(viable)==1:
            winner['route']='Short track with exact provider placement'
        else:
            winner['short_track_exact']=False
    if winner and winner.get('isrc_set_match') and not (winner.get('shared_resolution') or winner.get('isrc_corroborated') or winner.get('short_track_exact')):
        winner['acoustic_block'] = routes.unresolved_reason(winner, summary, config)
    if background and winner and len(acoustic_hits)>1 and not winner.get('shared_resolution'):
        reason = winner.get('acoustic_block') or 'Multiple acoustic recordings qualify. Compare the unresolved alternatives.'
        winner.update(acoustic_block=reason,automatic_block=reason)
        winner=None
    if winner and mode == 'suggest':
        winner['automatic_block'] = 'MusicBrainz suggestions require review under the identification settings'
        winner=None
        reason='MusicBrainz suggestions require review under the identification settings'
    if winner and config.get('IDENTIFY_FILENAME_REVIEW', False) and winner.get('filename_conflicts'):
        winner['automatic_block'] = 'Filename evidence differs from the proposed MusicBrainz placement'
        winner=None
        reason='Filename evidence differs from the proposed MusicBrainz placement'
    if winner and winner.get('sparse_suggestion'):
        winner['eligible']=False
        winner=None
        reason='Sparse discovery suggestions require a manual placement.'
    if winner and winner.get('arrangement_suggestion'):
        winner['eligible']=False
        winner=None
        reason='Arrangement search results require a manual placement.'
    if winner and unresolved_date(winner.get('date_evidence', {})):
        reason='The provider release date or territory needs review.'
        winner.update(eligible=False,automatic_block=reason)
        winner=None
    # Advisory-only observations across all ISRC claim scopes. They never
    # enter the placement proof, assignment override or eligibility gates.
    if (background and context and mode=='standard' and not conflict and not codes['invalid']
            and config.get('IDENTIFY_PROFILE') in ('balanced','permissive','best_match')
            and duration>0 and existing['title'] and existing['artist']
            and len(acoustic_hits)>1 and (data.get('acoustid') or {}).get('status')=='complete'
            and (not winner or winner.get('acoustic_block'))
            and not (summary.get('acoustic_comparison') or {}).get('competition_version')):
        probe_competition()
    if winner and rows:
        winner['manifest_key']=manifests[winner['release_id']]
        selected = {**(winner.get('country_peers') or {}), winner['release_id']:winner['manifest_key']}
        inputs = release_certificates(config, selected)
        observed=summary.get('discovery_inputs',{})
        if (not inputs or not discovery_current(config,summary)
                or any(rid not in manifests or observed.get(
                    providers.request_key(config,'release/'+rid,RELEASE_PARAMS)[2],{}).get('manifest')!=manifests[rid]
                    for rid in primary)):
            winner['automatic_block']='Release evidence changed before registration'
            reason=winner['automatic_block']
            search_gap(summary,'expired_membership')
            winner=None
        else:
            winner['comparison_certificates']=inputs
    if not winner and additional:
        if not options:
            reason='No matching placement found. Compare the full release tracklist.'
        for option in additional:
            option['review_only_tracklist'] = True
        options.extend(additional)
    # Only adjust review ordering after the automatic decision.
    if not winner:
        for option in options:
            if option.get('title_relation')=='version difference':
                option['score'] -= 20
                option['version_penalty']=20
        if len(tagged_slots)==1:
            # A position-only suggestion cannot outrank an existing comparison.
            slot=tagged_slots[0]
            slot['comparison_score']=slot['score']
            if options:
                slot['score']=min(slot['score'],min(o['score'] for o in options)-1)
            options.append(slot)
    release_keys = {rid:providers.request_key(config, 'release/'+rid, RELEASE_PARAMS)[2] for rid in manifests}
    compared=options + ([winner] if winner and all(winner is not item for item in options) else [])
    mapped=provider_placements(compared)
    for item in compared:
        # Reused provider comparisons do not own today's catalog facts.
        for name in ('track_isrc','track_isrc_conflict','ambiguous_track_mapping'):
            item.pop(name,None)
        if 'compared_facts' in item:
            item['compared_facts']={k:v for k,v in item['compared_facts'].items() if k!='track_isrc'}
        placements=mapped.get(item['track_id'],set())
        if len(placements)>1:
            item['ambiguous_track_mapping']=True
        item['mapped_track_id']=next(iter(placements)) if len(placements)==1 else None
        identification_policy.assess(item,data)
    identification_policy.compare_track_isrc([item for item in compared if item['mapped_track_id']],
                                             codes,key='mapped_track_id')
    for option in options:
        # This includes manual and grouped searches, tagged slots and reused
        # observations. A replay is already tied to the identical full manifest.
        option['manifest_key'] = manifests[option['release_id']]
        option['review_binding'] = review_binding(data, option, release_keys[option['release_id']])
    if (background and context and rows and complete and not conflict and not rejected
            and mode in ('standard','ids') and config.get('IDENTIFY_PROFILE')=='best_match'):
        from . import best_match, catalog_agreement
        # Preserve an already valid ordinary choice. Only an unresolved
        # decision needs additional, deliberately dependent evidence.
        if winner is None or catalog_agreement.final_reason(winner,data,config,summary):
            alternative = best_match.select(options,data,summary,config,manifests)
            if alternative:
                winner = alternative
                options = [winner if o['track_id']==winner['track_id'] and o['release_id']==winner['release_id']
                           else o for o in options]
                reason = winner['best_match']['reason']
            elif summary.get('supported_recording'):
                reason = summary['supported_recording']['reason']
    if (not winner and background and context and mode=='standard' and not conflict
            and config.get('IDENTIFY_PROFILE')=='best_match' and not codes['invalid']
            and (data.get('acoustid') or {}).get('status')=='complete'):
        from .best_match import provisional
        provisional(options,summary,competition['hits'])
        discovery_priority.recording_support(options,summary,competition['hits'],tags)
        from .recording_competition import wait_for_slot
        wait_for_slot(summary,options,competition['hits'])
    if artist_ids_found:
        metrics = summary['sparse_discovery']
        metrics['new_candidates'] = sum(o.get('release_id') in artist_ids_found for o in options)
        metrics['selected_from_browse'] = int(bool(winner and winner.get('release_id') in artist_ids_found))
    return sorted(options,key=lambda c:-c['score']),winner,reason

def lock_key(value):
    import hashlib
    key=int.from_bytes(hashlib.sha256(value.encode()).digest()[:8],'big',signed=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)',[key])

def unique_mapping(**filters):
    rows=list(ExternalIdentity.objects.filter(**filters,entity_id__isnull=False)
              .order_by('entity_id').distinct('entity_id')[:2])
    if len(rows)>1:
        raise SelectedPlacementError('Competing external mappings')
    return rows[0] if rows else None


def mapped(kind,external,model,defaults,*,evidence):
    external=valid_id(external)
    row=unique_mapping(provider='musicbrainz',kind=kind,external_id=external)
    if row:
        entity = model.objects.filter(pk=row.entity_id).first()
        if entity is None:
            raise SelectedPlacementError('Mapped catalog entity is unavailable')
        return entity
    entity=model.objects.create(**defaults)
    ExternalIdentity.objects.create(provider='musicbrainz',kind=kind,external_id=external,entity_id=entity.pk,evidence=evidence)
    return entity


@transaction.atomic
def register(release,choice,*,automatic=False,remixers=(),source_tags=None):
    try:
        validate_release(release, choice['release_id'])
    except ReleaseEvidenceError as exc:
        raise SelectedPlacementError('A complete release is required') from exc
    lock_key('native-catalog-identity')
    provenance={'provider':'musicbrainz','release':release['id']}
    proof = observe_date(release)
    edition_date = proof['date'] if proof['status']=='present' else ''
    country = release['country'] if valid_territory(release.get('country')) else ''
    if automatic and (unresolved_date(proof) or choice.get('dateless_exact') and proof['status']!='missing'):
        raise SelectedPlacementError('Provider release date or territory requires review')
    if choice.get('release_event_date'):
        if (proof.get('source')!='release_event' or proof.get('status')!='corroborated'
                or dict(proof,used=True)!=choice.get('date_evidence')
                or proof.get('date')!=choice.get('text',{}).get('date')
                or (automatic and (len((source_tags or {}).get('date') or [])!=1
                    or not edition_evidence.compatible_dates([first(source_tags or {},'date'),proof.get('date')])))):
            raise SelectedPlacementError('Release event date changed')
        edition_date=proof['date']
        provenance['release_date_evidence']=proof
    # A review may explicitly accept a placement with missing data. Never
    # import a stale, malformed or unreviewed calendar value from the manifest.
    reviewed = choice.get('text') or {}
    if reviewed.get('date') != edition_date or reviewed.get('releasecountry') != country:
        raise SelectedPlacementError('Release date or territory changed since comparison')
    group=release.get('release-group') or {}
    if not group.get('id'):
        raise ValueError('Release group unavailable')
    credit = release.get('artist-credit')
    name = m.artist_credit(credit)
    members = credit_comparison.members(credit)
    album_row = unique_mapping(provider='musicbrainz', kind='album', external_id=group['id'])
    edition_row = unique_mapping(provider='musicbrainz', kind='edition', external_id=release['id'])
    if edition_row and not album_row:
        raise SelectedPlacementError('Existing edition has no matching release group')
    if edition_row:
        album = Album.objects.select_for_update().filter(pk=album_row.entity_id).first()
        edition = Edition.objects.select_for_update().filter(pk=edition_row.entity_id).first()
        if not album or not edition or edition.album_id != album.pk or edition.local_state:
            raise SelectedPlacementError('Existing edition belongs to a different album or requires review')
        from .catalog_manifest import check_relations
        # The migration's inherited album artist is a provisional display
        # value only. Never replace a protected or actual release relation.
        inherited=(edition.provenance.get('album_artist_source')=='historical_album_credit'
                   and 'album_artist' not in edition.manual_fields)
        check_relations([(None if inherited else edition.album_artist_id,
                          edition.provenance.get('album_credit_members'),members)],'release')
        if 'album_artist' not in edition.manual_fields:
            if name and (not edition.album_artist_id or not edition.album_artist_credit
                         or edition.provenance.get('album_artist_source') == 'historical_album_credit'):
                edition.album_artist = artist(credit)
                edition.album_artist_credit = name
                edition.provenance = {**edition.provenance, 'album_artist_source': 'release_credit',
                                      'album_credit_members': members}
                edition.publication_dirty = True
                edition.save(update_fields=['album_artist', 'album_artist_credit', 'provenance', 'publication_dirty'])
            elif name and not members and edition.album_artist_id != artist(credit).pk:
                raise SelectedPlacementError('Incomplete release credit needs catalog comparison')
            elif (members and edition.album_artist_credit == name
                  and 'album_credit_members' not in edition.provenance):
                edition.provenance = {**edition.provenance, 'album_credit_members': members}
                edition.save(update_fields=['provenance'])
    else:
        release_artist = artist(credit)
        proof_of_release = {'source': 'validated release manifest', 'release': release['id']}
        album = mapped('album', group['id'], Album, {
            'title': group.get('title') or release['title'], 'artist': release_artist, 'provenance': provenance},
            evidence=proof_of_release)
        edition = mapped('edition', release['id'], Edition, {
            'album': album, 'album_artist': release_artist, 'album_artist_credit': name,
            'title': release['title'], 'date': edition_date, 'country': country,
            'provenance': {**provenance, 'album_credit_members': members}}, evidence=proof_of_release)
    selected, selected_manifest = register_tracks(release, choice, edition, bool(edition_row), provenance)
    if automatic:
        _, current = selected_manifest
        # Existing catalog names may differ from the provider. Compare like
        # roles before considering any already proven track/recording exception.
        if (m.title_relation(selected.title, current.get('title') or current['recording']['title']) == 'version difference'
                or m.title_relation(selected.recording.title, current['recording']['title']) == 'version difference'
                or m.version_conflict(source_tags or {}, selected.title, selected.recording.title)):
            raise SelectedPlacementError('Catalog version conflicts with the selected recording')
    if automatic and (choice.get('best_match') or choice.get('album_supported') or choice.get('shared_basis') in ('slot_disjoint','slot_mixed') or choice.get('whole_release_total') or choice.get('single_without_hit') or choice.get('short_track_exact')
                      or choice.get('repeated_guest') or choice.get('remix_exception') or choice.get('remix_relation') in ('remix hyphen','expanded credit','expanded initials')
                      or choice.get('album_member_exception') or choice.get('album_hint_colon')
                      or choice.get('country_peers') or choice.get('structured_version_exception') or choice.get('release_event_date')):
        _, source_track = selected_manifest
        recording = selected.recording
        if (selected.manual_fields or recording.manual_fields or recording.provenance.get('local_link')
                or edition.local_state or edition.manual_fields or album.manual_fields or album.merged_into_id
                or selected.title != choice['text']['title'] or recording.title != source_track['recording']['title']
                or edition.title != choice['text']['album'] or edition.date != choice['text']['date']
                or edition.country != choice['text']['releasecountry']
                or edition.album_artist_credit != choice['text']['albumartist']
                or selected.provenance.get('track_artist_credit') != choice['text']['artist']):
            raise SelectedPlacementError('Protected or different catalog details require comparison')
    if automatic and choice.get('album_supported') and (
            not choice.get('shared_resolution') or choice.get('slot_check')!='unopposed'
            or len(set(choice.get('consensus_jobs',[])))<2):
        raise SelectedPlacementError('Independent album evidence is incomplete')
    if automatic and choice.get('repeated_guest'):
        _, current_track = selected_manifest
        if (not choice.get('shared_resolution') or choice.get('slot_check') != 'unopposed'
                or not routes.repeated_guest(source_tags or {}, current_track, current_track['recording'])
                or not routes.saved_guest(source_tags or {}, choice['text'], selected.recording,
                    credit_comparison.members(current_track['artist-credit']), selected)
                or selected.title != current_track.get('title')
                or selected.recording.title != current_track['recording']['title']):
            raise SelectedPlacementError('The credited recording or release title changed')
    if automatic and choice.get('remix_exception'):
        _, selected_track = selected_manifest
        current_title = selected_track.get('title') or ''
        current_recording = selected_track['recording']['title']
        kind = m.remix_relation(choice['text']['artist'], current_title, current_recording, remixers)
        same_mix = bool(kind and kind == choice.get('remix_relation'))
        if (current_title != choice['text']['title'] or current_recording != choice['version_recording_title']
                or selected.title != current_title or selected.recording.title != current_recording
                or not same_mix):
            raise SelectedPlacementError('Remix titles differ from the catalog or release')
    if automatic and choice.get('structured_version_exception'):
        from .version_evidence import wording_proof
        _,current_track=selected_manifest
        title=current_track.get('title') or current_track['recording']['title']
        recording_title=current_track['recording']['title']
        if (title!=choice['text']['title'] or recording_title!=choice.get('version_recording_title')
                or selected.title!=title or selected.recording.title!=recording_title
                or wording_proof(title,recording_title)!=choice.get('structured_version_proof')):
            raise SelectedPlacementError('Structured version wording changed')
    if automatic and choice.get('album_member_exception'):
        current = credit_comparison.album_member(source_tags or {},release)
        if not current or current != choice.get('album_member'):
            raise SelectedPlacementError('Album credit membership changed')
    if automatic and choice.get('credit_exception'):
        # This route depends on one precise release-track credit. An older
        # catalog credit or a protected edit must never be silently replaced.
        saved = choice.get('credit_comparison') or {}
        _, selected_track = selected_manifest
        current = credit_comparison.members(selected_track.get('artist-credit'))
        if (not current or current != saved.get('members') or
                credit_comparison.key(selected.provenance.get('track_artist_credit')) !=
                credit_comparison.key(saved.get('track'))):
            raise SelectedPlacementError('Selected artist credit differs from the catalog or release')
    from .metadata_facts import capture_release
    capture_release(release,selected,*selected_manifest)
    return selected

