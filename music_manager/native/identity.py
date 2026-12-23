"""Provider evidence and conservative release placement; internal UUID registration."""
import uuid
import hashlib
import json
from urllib.error import HTTPError
from django.db import connection, transaction
from . import edition_evidence, album_consensus, identification_routes as routes, disc_evidence, track_assignment, identifiers, providers, matching as m, release_pages
from .models import Album, Artist, ArtistAlias, Edition, ExternalIdentity, Recording, Track

def valid_id(value):
    return str(uuid.UUID(str(value)))

def first(tags,key):
    return (tags.get(key) or [''])[0]

class ReleaseEvidenceError(ValueError):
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


def release_detail(config,rid,*,cache_only=False):
    rid = valid_id(rid)
    resource = 'release/'+rid
    params = {'inc':'artist-credits+recordings+release-groups+media+labels+isrcs+discids'}
    if cache_only:
        _,_,key = providers.request_key(config,resource,params)
        d = providers.cached_response(key,resource,params,None)
        return validate_release(d,rid) if d is not None else None
    try:
        d = providers.get(config,resource,params)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    return validate_release(d,rid)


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


def candidates(config,data,extra_release=None,manual_query=None,*,rejections=None,validated_release=None, context=None):
    if validated_release is not None and (not extra_release or validated_release['id'] != extra_release):
        raise ValueError('Expected the requested release')
    tags=data['tags']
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
    hints=data.get('filename',{}) if not background or config.get('IDENTIFY_FILENAME_HINTS', True) else {}
    # A single bounded lookup budget is per job, never a catalog/history cap.
    # If provider results exceed it, review is mandatory, not partial acceptance.
    budget=[96]
    discovered_recordings=set(ids['musicbrainz_recordingid'])
    # Picard commonly uses MUSICBRAINZ_TRACKID for the recording UUID.
    discovered_recordings.update(ids['musicbrainz_trackid']-ids['musicbrainz_releasetrackid'])
    acoustic_hits=routes.recording_hits(config,data) if background else set()
    discovered_recordings.update(acoustic_hits)
    recording_seeds = discovered_recordings.copy()
    suggestions=set()
    memberships=set()
    country_keys={}
    manual_recordings=None
    rows, summary = context or ([], {})
    common=set()
    if (rows and background and not explicit and mode in ('standard','suggest')
            and complete and not conflict and not summary['incomplete']
            and not all(existing.values()) and not summary['conflicts']):
        try:
            common=album_consensus.discover(config,rows,summary,budget)
        except providers.ProviderWait:
            raise
        except OSError as exc:
            if not hasattr(exc,'code') or exc.code in providers.TRANSIENT:
                summary['temporary_provider']='musicbrainz'
            summary['incomplete']=True
        except (release_pages.DiscoveryError,providers.InvalidResponse):
            summary['incomplete']=True
    if common:
        stages.append('Shared album tracklists')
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
            records=release_pages.complete(lambda offset,limit:providers.get(config,'recording',{'query':query,'limit':limit,'offset':offset}),
                item_key='recordings',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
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
        if suffix:
            stages.append('Soundtrack title variant' if suffix=='soundtrack' else 'Single or EP title variant')
        artist=existing['artist'] or hints.get('artist_hint','')
        albumartist=existing['albumartist'] or hints.get('albumartist_hint','')
        try:
            group_ids=tags.get('musicbrainz_releasegroupid') or []
            if len(group_ids)==1 and valid_external_id(group_ids[0]):
                groups=release_pages.complete(lambda offset,limit:providers.get(config,'release',
                    {'release-group':group_ids[0],'limit':limit,'offset':offset}),item_key='releases',
                    count_key='release-count',offset_key='release-offset',page_budget=budget)
                release_ids.update(r['id'] for r in groups)
                stages.append('Release group')
            barcode_hits=set()
            for resource, fields in sorted(identifiers.searches(codes),key=lambda item:item[0]!='release'):
                if resource=='recording' and barcode_hits:
                    continue
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in fields)
                hits=release_pages.complete(
                    lambda offset,limit:providers.get(config,resource,{'query':query,'limit':limit,'offset':offset}),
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
                literal=release_pages.complete(lambda offset,limit:providers.get(config,'release',
                    {'query':query,'limit':limit,'offset':offset}),item_key='releases',count_key='count',
                    offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in literal if m.discovery_text(v.get('title')) in album_names)
            if not bound and album and compilation:
                query='release:'+m.lucene_quote(album)
                if existing['date'][:4].isdigit():
                    query+=' AND date:'+m.lucene_quote(existing['date'][:4])
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'query':query,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.discovery_text(v.get('title')) in album_names)
                stages.append('Compilation album')
            elif not bound and album and (albumartist or artist):
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('release',album),('artist',albumartist or artist)])
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'query':query,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.normalize(v.get('title'))==m.normalize(album) or m.discovery_text(v.get('title')) in album_names)
                stages.append('Album and credit')
            # Search exact release text as well as full recording browse. Search
            # summaries can omit release memberships; never treat them as complete.
            if not bound and title and artist:
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('recording',title),('artist',artist)])
                records=release_pages.complete(lambda offset,limit:providers.get(config,'recording',{'query':query,'limit':limit,'offset':offset}),
                    item_key='recordings',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                discovered_recordings.update(r['id'] for r in records if m.normalize(r.get('title'))==m.normalize(title) and m.normalize(m.artist_credit(r.get('artist-credit')))==m.normalize(artist))
                stages.append('Recording and artist')
                aliases=credit_names(artist)
                suggestions.update(r['id'] for r in records
                                   if m.title_relation(title, r.get('title')) == 'same'
                                   and any(m.credit_matches(r.get('artist-credit'), name) or
                                           m.search_credit(m.artist_credit(r.get('artist-credit')))==m.search_credit(name)
                                           for name in aliases))
            if not bound and title and artist and not discovered_recordings and not suggestions:
                for lead in m.credit_variants(artist)[1:]:
                    query='recording:'+m.lucene_quote(title)+' AND artist:'+m.lucene_quote(lead)
                    stages.append('Primary credit')
                    hits=release_pages.complete(lambda offset,limit:providers.get(config,'recording',
                        {'query':query,'limit':limit,'offset':offset}),item_key='recordings',count_key='count',
                        offset_key='offset',allow_missing_offset=True,page_budget=budget)
                    suggestions.update(r['id'] for r in hits if m.title_relation(title,r.get('title'))=='same'
                                       and m.credit_matches(r.get('artist-credit'),lead))
            if not bound and len(discovered_recordings | suggestions)>64:
                raise release_pages.DiscoveryError('Too many recording candidates')
            if bound:
                stages.append('Barcode release set')
            for rid in ([] if bound else sorted(discovered_recordings | suggestions)):
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'recording':rid,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='release-count',offset_key='release-offset',page_budget=budget)
                release_ids.update(v['id'] for v in releases if not album or m.discovery_text(v.get('title')) in album_names)
                if rid in recording_seeds:
                    memberships.update(v['id'] for v in releases)
            if not bound and (discovered_recordings or suggestions):
                stages.append('Recording memberships')
            # Broaden only an exhausted empty search. Never relax acceptance.
            if not release_ids and album and len(m.normalize(album))>=4:
                fields=[('release',album)]
                if existing['date'][:4].isdigit():
                    fields.append(('date',existing['date'][:4]))
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in fields)
                stages.append('Album without artist constraint')
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',
                    {'query':query,'limit':limit,'offset':offset}),item_key='releases',count_key='count',
                    offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.discovery_text(v.get('title')) in album_names)
        except (release_pages.DiscoveryError, providers.InvalidResponse):
            complete=False
    if rows:
        summary['search_stages']=list(dict.fromkeys(stages)) if not explicit else ['Embedded release']
    primary = release_ids.copy()
    if rows and background and not explicit and mode in ('standard','suggest'):
        seeds = sorted((common | {row['release'] for row in rows if row['release']}) - primary,
                       key=lambda key:(key not in common,key))
        room = max(0, min(8,96-len(primary)))
        release_ids.update(seeds[:room])
        if len(seeds)>room:
            summary['incomplete']=True
    manifests={}
    reports=[]
    comparison_budget=[12000000]
    if len(release_ids)>96:
        summary['incomplete']=True
        return [],None,'Too many possible editions; narrow the manual search'
    duration=data['technical'].get('duration_ms') or float(data['technical'].get('duration') or 0)*1000
    options=[]
    additional=[]
    expand = background and config.get('IDENTITY_REVIEW_ACTION') == 'expand' and len(release_ids) == 1
    rejected=0
    def discovery_order():
        yield from sorted(release_ids, key=lambda key:(key not in primary,key))
        # Reuse complete recording memberships. Additional detail requests
        # stay inside the per-job release budget and are suggestions only.
        if not complete or not memberships or any(o['eligible'] and (o['joint_assignment'] or not rows) for o in options):
            return
        extra = sorted(memberships - release_ids)
        limit = min(8, 96-len(release_ids))
        if extra:
            summary.setdefault('search_stages', []).append('Recording fallback')
            summary['fallback'] = {'shown':min(limit,len(extra)), 'available':len(extra)}
            if len(extra)>limit:
                summary['incomplete']=True
            yield from extra[:limit]

    for rid in discovery_order():
        try:
            release=validated_release if validated_release is not None else release_detail(config,rid)
        except ReleaseEvidenceError as exc:
            complete=False;rejected+=1
            record_rejection(rejections,rid,str(exc))
            continue
        except providers.InvalidResponse:
            complete=False;rejected+=1
            record_rejection(rejections,rid,'Invalid or mismatched provider response')
            continue
        if not release:
            complete=False;rejected+=1
            record_rejection(rejections,rid,'Release not found')
            continue
        report = {}
        alias = edition_evidence.album_alias(existing['album'], release)
        facts = edition_evidence.release_facts(release, tags)
        fallback = rid not in release_ids
        if rows:
            country_keys[rid] = edition_evidence.country_key(release)
            manifests[rid]=manifest_key(release)
            report = track_assignment.assess(rows,release,config,comparison_budget)
            if rid in common:
                report['witnesses']=album_consensus.support(rows,release,report,config)
            reports.append(report)
        for medium in release['media']:
            totals_conflict=routes.totals_conflict(tags,medium,release)
            for track in medium['tracks']:
                rec=track['recording']
                if manual_recordings is not None and rec['id'] not in manual_recordings:
                    continue
                text={'title':track.get('title') or rec.get('title',''),'artist':m.artist_credit(track.get('artist-credit') or rec.get('artist-credit') or release.get('artist-credit')),
                    'album':release.get('title',''),'albumartist':m.artist_credit(release.get('artist-credit')),
                    'date':(release.get('date') or ''),'tracknumber':str(track['position']),'discnumber':str(medium['position']),'releasecountry':(release.get('country') or '')}
                # Embedded tags require positive agreement for automatic placement.
                mismatches=[k for k,v in existing.items() if v and m.compare_tag(k,v,text[k]) is not True]
                if alias and 'album' in mismatches:
                    mismatches.remove('album')
                known_duration=track.get('length') or rec.get('length') or 0
                delta=abs(known_duration-duration)
                # Path evidence is advisory. Missing provider values are not contradictions.
                hint_fields = (('artist','artist_hint'), ('title','title_hint'), ('album','album_hint'),
                               ('albumartist','albumartist_hint'), ('tracknumber','track_hint'),
                               ('discnumber','disc_hint'), ('date','year_hint'))
                differences = {key for key, field in hint_fields
                               if m.compare_tag(key, hints.get(field), text[key]) is False}
                if 'album' in differences and edition_evidence.album_alias(hints.get('album_hint',''), release):
                    differences.remove('album')
                hint_conflicts = sorted(differences.union(hints.get('conflicts', [])))
                rid_match=rec['id'] in ids['musicbrainz_recordingid'] or rec['id'] in ids['musicbrainz_trackid']
                tid_match=track['id'] in ids['musicbrainz_releasetrackid'] or track['id'] in ids['musicbrainz_trackid']
                title_match=bool(existing['title']) and 'title' not in mismatches
                matched = (rid_match or tid_match or title_match or extra_release or manual_query
                           or rec['id'] in discovered_recordings or (not existing['title'] and
                           m.normalize(text['title'])==m.normalize(hints.get('title_hint',''))))
                relation=m.title_relation(existing['title'] or hints.get('title_hint'), text['title'], hints.get('fragment_hint'))
                path_relation=m.title_relation(hints.get('title_hint'),text['title'])
                if path_relation=='version difference' or m.title_relation(text['title'],rec['title'])=='version difference':
                    relation='version difference'
                suggested=rec['id'] in suggestions or relation in ('same', 'fragment')
                assigned=report.get('focus')==track['id']
                suggested=suggested or assigned
                if not matched and not suggested and not expand:
                    continue
                id_conflict=bool((ids['musicbrainz_albumid'] and rid not in ids['musicbrainz_albumid']) or
                    (ids['musicbrainz_recordingid'] and rec['id'] not in ids['musicbrainz_recordingid']) or
                    (ids['musicbrainz_releasetrackid'] and track['id'] not in ids['musicbrainz_releasetrackid']) or
                    (ids['musicbrainz_trackid'] and not ids['musicbrainz_trackid'] & {rec['id'],track['id']}))
                corroborated_text=bool(existing['title'] and existing['artist'] and existing['album'])
                positioned=bool(existing['tracknumber'] and (existing['discnumber'] or len(release['media'])==1))
                corroborated_id=explicit and (rid_match or tid_match) and (positioned or bool(existing['title'] and (existing['artist'] or existing['album'])))
                tolerance = config.get('IDENTIFY_DURATION_MS',2000) if background else 2000
                if not corroborated_id:
                    tolerance = min(tolerance, 2000)
                code_evidence=identifiers.compare(codes, release, rec)
                code_evidence.update(facts)
                code_evidence.update(identifiers.credits(tags,release,track,rec))
                code_evidence.update(disc_evidence.compare(data.get('disc_evidence',{}),medium))
                code_conflict=(background and not explicit and bool(codes.get('barcode')) and code_evidence.get('barcode')!='match') or 'different' in code_evidence.values() or bool(codes['multiple'])
                recording_conflict=bool(acoustic_hits and rec['id'] not in acoustic_hits)
                eligible=not recording_conflict and not totals_conflict and relation!='version difference' and rid in primary and not code_conflict and bool(matched) and not conflict and not mismatches and not id_conflict and duration>0 and known_duration>0 and delta<=tolerance and (corroborated_text or corroborated_id) and bool(text['date'] and text['albumartist'])
                if fallback and rec['id'] not in recording_seeds:
                    continue
                score=100-10*len(mismatches)-30*int(id_conflict)-min(30,delta/1000)-2*len(hint_conflicts)
                destination = options if matched or suggested else additional
                destination.append({'release_id':rid,'track_id':track['id'],'recording_id':rec['id'],'disc':medium['position'],'position':track['position'],
                    'text':text,'title_relation':relation,'identifiers':code_evidence,'mismatches':mismatches,'duration_delta_ms':delta if duration and known_duration else None,
                    'code_conflict':code_conflict or totals_conflict,'totals_conflict':totals_conflict,
                    'unique_acoustic':acoustic_hits=={rec['id']},'recording_conflict':recording_conflict,
                    'single_medium':len(release['media'])==1,
                    'score':score,'outside_tolerance':bool(duration and known_duration and delta>tolerance),'eligible':eligible,'joint_assignment':assigned,'context_only':rid not in primary,'conflicting_tags':conflict,
                    'matched_fields':[k for k,v in existing.items() if v and k not in mismatches],
                    'recording_match':rid_match,'placement_match':tid_match,'edition_match':rid in ids['musicbrainz_albumid'],
                    'type_alias':alias, 'recording_fallback':fallback,
                    'release_group':release['release-group']['id'],
                    'medium_format':medium.get('format') if isinstance(medium.get('format'),str) else '', 'track_count':len(medium['tracks']),
                    'disc_count':len(release['media']),
                    'manual_lookup':bool(extra_release or manual_query),
                    'id_conflict':id_conflict,'filename_conflicts':hint_conflicts,'explicit_ids':bool(rid_match or tid_match)})
    if rows:
        summary['incomplete'] |= not complete
        edition_evidence.mark_conflicts(options, reports, summary)
        ranked=track_assignment.rank(reports,summary)
        index={r['release']:r for r in ranked}
        for option in options:
            report=index[option['release_id']]
            option['album_rank']=report.get('rank')
            if option['joint_assignment'] and report.get('numbering_run'):
                option['numbering_run'] = report['numbering_run']
            if option['joint_assignment']:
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
            winner['route']='Embedded IDs'
        elif not explicit and strong_text and existing['date']==viable[0]['text']['date'] and viable[0]['recording_id'] in discovered_recordings:
            winner=viable[0]
            winner['route']='Complete metadata'
    # Resolve one narrow textual discrepancy only after exhaustive ranking.
    # Keep both raw tags and the original mismatch for audit and approval.
    if (not viable and explicit and complete and background and rows and mode in ('standard','ids')
            and not conflict and not summary.get('incomplete')):
        supported = [(c, routes.descriptive_route(c,tags,summary,codes,config)) for c in options]
        supported = [(c, field) for c,field in supported if field]
        if len(supported)==1:
            candidate,field = supported[0]
            hint = hints.get(field+'_hint')
            if field not in hints.get('conflicts',[]) and (not hint or m.compare_tag(field,hint,candidate['text'][field]) is True
                    or m.description_difference(field,hint,candidate['text'][field])):
                winner = candidate
                winner.update(description_field=field, original_mismatches=list(candidate['mismatches']),
                              mismatches=[], eligible=True, route='Corroborated '+field+' description')
                summary['description_field']=field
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
            and not codes['invalid'] and not codes['multiple']):
        winner=edition_evidence.decide(options,ranked,summary,tags,config,country_keys,manifests)
    if (not winner and common and mode=='standard' and complete and not conflict and rows
            and all(c['release_id'] in common for c in viable) and len(viable)<=1):
        winner=album_consensus.select(options,summary,common,rows)
    if rejected:
        reason=f'Incomplete release lookup: {rejected} release(s) rejected. Compare valid placements or identify manually.'
    elif not complete and not (extra_release or manual_query):
        reason='Incomplete release lookup. Compare the available placements or retry analysis.'
    elif conflict:
        reason='Conflicting tag values or malformed MusicBrainz identifiers'
    elif len(viable)>1:
        reason=f'{len(viable)} placements fit the evidence. Choose an exact edition and track.'
    elif not options:
        reason='No matching placement found. Search by recording or release.'
    elif not viable:
        reason='No placement meets all tag, identifier, duration and release requirements'
    else:
        reason='The placement needs independent recording or edition evidence'
    if winner and mode == 'suggest':
        winner=None
        reason='MusicBrainz suggestions require review under the identification settings'
    if winner and config.get('IDENTIFY_FILENAME_REVIEW', False) and winner.get('filename_conflicts'):
        winner=None
        reason='Filename evidence differs from the proposed MusicBrainz placement'
    if winner and rows:
        winner['manifest_key']=manifests[winner['release_id']]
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


def mapped(kind,external,model,defaults):
    external=valid_id(external)
    row=unique_mapping(provider='musicbrainz',kind=kind,external_id=external)
    if row:
        return model.objects.get(pk=row.entity_id)
    entity=model.objects.create(**defaults)
    ExternalIdentity.objects.create(provider='musicbrainz',kind=kind,external_id=external,entity_id=entity.pk,evidence={'source':'validated release manifest'})
    return entity

def artist(credit):
    name=m.artist_credit(credit)
    entries=[v for v in credit or [] if isinstance(v,dict) and v.get('artist',{}).get('id')]
    if len(entries)==1:
        return mapped('artist',entries[0]['artist']['id'],Artist,{'name':name,'normalized_name':m.normalize(name)[:512]})
    # Use exact credit members as an internal composite evidence key, not name alone.
    import hashlib,json
    key=hashlib.sha256(json.dumps(credit or [],sort_keys=True).encode()).hexdigest()
    row=unique_mapping(provider='musicbrainz-credit',kind='artist',external_id=key)
    if row:
        return Artist.objects.get(pk=row.entity_id)
    entity=Artist.objects.create(name=name,normalized_name=m.normalize(name)[:512],provenance={'credit':credit or []})
    ExternalIdentity.objects.create(provider='musicbrainz-credit',kind='artist',external_id=key,entity_id=entity.pk,evidence={'credit':credit or []})
    return entity

@transaction.atomic
def register(release,choice):
    lock_key('native-catalog-identity')
    provenance={'provider':'musicbrainz','release':release['id']}
    group=release.get('release-group') or {}
    if not group.get('id'):
        raise ValueError('Release group unavailable')
    existing=unique_mapping(provider='musicbrainz',kind='album',external_id=group['id'])
    album=Album.objects.get(pk=existing.entity_id) if existing else mapped('album',group['id'],Album,{'title':group.get('title') or release['title'],'artist':artist(release.get('artist-credit')),'provenance':provenance})
    edition_row=unique_mapping(provider='musicbrainz',kind='edition',external_id=release['id'])
    release_artist=artist(release.get('artist-credit')) if not edition_row else None
    edition=mapped('edition',release['id'],Edition,{'album':album,'album_artist':release_artist,'album_artist_credit':m.artist_credit(release.get('artist-credit')),'title':release['title'],'date':(release.get('date') or ''),'country':(release.get('country') or ''),'provenance':provenance})
    if (not edition.album_artist_id or not edition.album_artist_credit or edition.provenance.get('album_artist_source')=='historical_album_credit') and 'album_artist' not in edition.manual_fields:
        edition.album_artist=release_artist or artist(release.get('artist-credit'))
        edition.album_artist_credit=m.artist_credit(release.get('artist-credit'))
        edition.provenance={**edition.provenance,'album_artist_source':'release_credit'}
        edition.publication_dirty=True
        edition.save(update_fields=['album_artist','album_artist_credit','provenance','publication_dirty'])
    if edition.album_id!=album.pk:
        raise SelectedPlacementError('Existing edition belongs to a different album')
    selected=None
    selected_manifest=None
    for medium in release['media']:
        for t in medium['tracks']:
            r=t['recording']
            existing=unique_mapping(provider='musicbrainz',kind='recording',external_id=r['id'])
            recording=Recording.objects.get(pk=existing.entity_id) if existing else mapped('recording',r['id'],Recording,{'title':r['title'],'artist':artist(r.get('artist-credit') or t.get('artist-credit') or release.get('artist-credit')),'duration_ms':r.get('length') or t.get('length') or 0,'provenance':provenance})
            credit=m.artist_credit(t.get('artist-credit') or r.get('artist-credit') or release.get('artist-credit'))
            placement=Track.objects.filter(edition=edition,disc=medium['position'],position=t['position']).first()
            if placement:
                if placement.recording_id!=recording.pk:
                    raise SelectedPlacementError('Existing track placement conflicts with provider manifest')
                mapped_track=unique_mapping(provider='musicbrainz',kind='track',external_id=t['id'])
                if mapped_track and mapped_track.entity_id!=placement.pk:
                    raise SelectedPlacementError('Existing external track mapping conflicts')
                if not mapped_track:
                    ExternalIdentity.objects.create(provider='musicbrainz',kind='track',external_id=t['id'],entity_id=placement.pk,evidence=provenance)
            else:
                placement=mapped('track',t['id'],Track,{'edition':edition,'recording':recording,'disc':medium['position'],'position':t['position'],'title':t.get('title') or r['title'],'provenance':{**provenance,'track_artist_credit':credit}})
                if (placement.edition_id,placement.recording_id,placement.disc,placement.position)!=(edition.pk,recording.pk,medium['position'],t['position']):
                    raise SelectedPlacementError('Conflicting track mapping')
            if credit and not placement.provenance.get('track_artist_credit') and 'artist' not in placement.manual_fields:
                placement.provenance={**placement.provenance,'track_artist_credit':credit}
                placement.save(update_fields=['provenance'])
            if t['id']==choice['track_id'] and r['id']==choice['recording_id']:
                if selected or (medium['position'],t['position'])!=(choice['disc'],choice['position']):
                    raise SelectedPlacementError('Selected track position changed or is ambiguous. Review the edition again.')
                selected=placement
                selected_manifest=(medium,t)
    if not selected:
        raise SelectedPlacementError('Selected placement is no longer in release')
    from .metadata_facts import capture_release
    capture_release(release,selected,*selected_manifest)
    return selected
