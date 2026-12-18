"""Provider evidence and conservative release placement; internal UUID registration."""
import uuid
from urllib.error import HTTPError
from django.db import connection, transaction
from . import providers, matching as m, release_pages
from .models import Album, Artist, Edition, ExternalIdentity, Recording, Track

def valid_id(value):
    return str(uuid.UUID(str(value)))

def first(tags,key):
    return (tags.get(key) or [''])[0]

def release_detail(config,rid):
    rid = valid_id(rid)
    try:
        d = providers.get(config,'release/'+rid,{'inc':'artist-credits+recordings+release-groups+media'})
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if d.get('id') != rid or not d.get('media'):
        raise ValueError('Incomplete release detail')
    positions = set()
    for medium in d['media']:
        tracks = medium.get('tracks') or []
        if medium.get('position') in positions or not isinstance(medium.get('position'),int) or medium['position']<1 or medium.get('track-count') != len(tracks) or not tracks:
            raise ValueError('Incomplete or inconsistent release tracklist')
        positions.add(medium['position'])
        used=set()
        for t in tracks:
            p=t.get('position')
            if not isinstance(p,int) or p<1 or p in used:
                raise ValueError('Invalid release track position')
            used.add(p)
            valid_id(t['id']);valid_id(t['recording']['id'])
    return d

def candidates(config,data,extra_release=None,manual_query=None):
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
    release_ids=set(ids['musicbrainz_albumid'])
    complete=True
    explicit=bool(release_ids)
    hints=data.get('filename',{})
    # A single bounded lookup budget is per job, never a catalog/history cap.
    # If provider results exceed it, review is mandatory, not partial acceptance.
    budget=[96]
    discovered_recordings=set(ids['musicbrainz_recordingid'])
    # Picard commonly uses MUSICBRAINZ_TRACKID for the recording UUID.
    discovered_recordings.update(ids['musicbrainz_trackid']-ids['musicbrainz_releasetrackid'])
    discovered_recordings.update(v['recording_id'] for v in data.get('acoustid',{}).get('matches',[]) if v['score']>=.8)
    manual_recordings=None
    if extra_release:
        release_ids={valid_id(extra_release)}
        complete=False
    elif manual_query:
        release_ids=set()
        recording_title=manual_query.get('recording_title','')
        recording_artist=manual_query.get('recording_artist','')
        if recording_title or recording_artist:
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
        album=existing['album'] or hints.get('album_hint','')
        artist=existing['artist'] or hints.get('artist_hint','')
        albumartist=existing['albumartist'] or hints.get('albumartist_hint','')
        try:
            # Search exact release text as well as full recording browse. Search
            # summaries can omit release memberships; never treat them as complete.
            if title and artist:
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('recording',title),('artist',artist)])
                records=release_pages.complete(lambda offset,limit:providers.get(config,'recording',{'query':query,'limit':limit,'offset':offset}),
                    item_key='recordings',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                discovered_recordings.update(r['id'] for r in records if m.normalize(r.get('title'))==m.normalize(title) and m.normalize(m.artist_credit(r.get('artist-credit')))==m.normalize(artist))
            if album and (albumartist or artist):
                query=' AND '.join(k+':'+m.lucene_quote(v) for k,v in [('release',album),('artist',albumartist or artist)])
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'query':query,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='count',offset_key='offset',allow_missing_offset=True,page_budget=budget)
                release_ids.update(v['id'] for v in releases if m.normalize(v.get('title'))==m.normalize(album))
            if len(discovered_recordings)>64:
                raise release_pages.DiscoveryError('Too many recording candidates')
            for rid in sorted(discovered_recordings):
                releases=release_pages.complete(lambda offset,limit:providers.get(config,'release',{'recording':rid,'limit':limit,'offset':offset}),
                    item_key='releases',count_key='release-count',offset_key='release-offset',page_budget=budget)
                release_ids.update(v['id'] for v in releases if not album or m.normalize(v.get('title'))==m.normalize(album))
        except release_pages.DiscoveryError:
            complete=False
    if len(release_ids)>96:
        return [],None,'Too many possible editions; narrow the manual search'
    duration=data['technical'].get('duration_ms') or float(data['technical'].get('duration') or 0)*1000
    options=[]
    for rid in sorted(release_ids):
        release=release_detail(config,rid)
        if not release:
            complete=False
            continue
        for medium in release['media']:
            for track in medium['tracks']:
                rec=track['recording']
                if manual_recordings is not None and rec['id'] not in manual_recordings:
                    continue
                text={'title':track.get('title') or rec.get('title',''),'artist':m.artist_credit(track.get('artist-credit') or rec.get('artist-credit') or release.get('artist-credit')),
                    'album':release.get('title',''),'albumartist':m.artist_credit(release.get('artist-credit')),
                    'date':(release.get('date') or ''),'tracknumber':str(track['position']),'discnumber':str(medium['position']),'releasecountry':(release.get('country') or '')}
                mismatches=[k for k,v in existing.items() if v and m.compare_tag(k,v,text[k]) is not True]
                known_duration=track.get('length') or rec.get('length') or 0
                delta=abs(known_duration-duration)
                hint_conflicts=[k for k,v in [('title',hints.get('title_hint')),('album',hints.get('album_hint')),('albumartist',hints.get('albumartist_hint')),('tracknumber',hints.get('track_hint')),('discnumber',hints.get('disc_hint')),('date',hints.get('year_hint'))] if v and m.compare_tag(k,v,text[k]) is not True]
                rid_match=rec['id'] in ids['musicbrainz_recordingid'] or rec['id'] in ids['musicbrainz_trackid']
                tid_match=track['id'] in ids['musicbrainz_releasetrackid'] or track['id'] in ids['musicbrainz_trackid']
                title_match=bool(existing['title']) and 'title' not in mismatches
                if not (rid_match or tid_match or title_match or extra_release or manual_query or rec['id'] in discovered_recordings or (not existing['title'] and m.normalize(text['title'])==m.normalize(hints.get('title_hint','')))):
                    continue
                id_conflict=bool((ids['musicbrainz_albumid'] and rid not in ids['musicbrainz_albumid']) or
                    (ids['musicbrainz_recordingid'] and rec['id'] not in ids['musicbrainz_recordingid']) or
                    (ids['musicbrainz_releasetrackid'] and track['id'] not in ids['musicbrainz_releasetrackid']) or
                    (ids['musicbrainz_trackid'] and not ids['musicbrainz_trackid'] & {rec['id'],track['id']}))
                corroborated_text=bool(existing['title'] and existing['artist'] and existing['album'])
                positioned=bool(existing['tracknumber'] and (existing['discnumber'] or len(release['media'])==1))
                corroborated_id=explicit and (rid_match or tid_match) and (positioned or bool(existing['title'] and (existing['artist'] or existing['album'])))
                eligible=not conflict and not mismatches and not id_conflict and duration>0 and known_duration>0 and delta<=2000 and (corroborated_text or corroborated_id) and bool(text['date'] and text['albumartist'])
                score=100-10*len(mismatches)-30*int(id_conflict)-min(30,delta/1000)-2*len(hint_conflicts)
                options.append({'release_id':rid,'track_id':track['id'],'recording_id':rec['id'],'disc':medium['position'],'position':track['position'],
                    'text':text,'mismatches':mismatches,'duration_delta_ms':delta if duration and known_duration else None,
                    'score':score,'eligible':eligible,'conflicting_tags':conflict,
                    'matched_fields':[k for k,v in existing.items() if v and k not in mismatches],
                    'recording_match':rid_match,'placement_match':tid_match,'edition_match':rid in ids['musicbrainz_albumid'],
                    'manual_lookup':bool(extra_release or manual_query),
                    'id_conflict':id_conflict,'filename_conflicts':hint_conflicts,'explicit_ids':bool(rid_match or tid_match)})
    viable=[c for c in options if c['eligible']]
    # Text-only automation requires independently populated, exact album-level
    # metadata, disc/track position, date and duration, and a single full result.
    strong_text=all(existing[k] for k in ('title','artist','album','albumartist','date','tracknumber','discnumber','releasecountry'))
    winner=None
    if complete and len(viable)==1:
        if explicit and viable[0]['explicit_ids']:
            winner=viable[0]
        elif not explicit and strong_text and existing['date']==viable[0]['text']['date'] and viable[0]['recording_id'] in discovered_recordings:
            winner=viable[0]
    if not complete and not (extra_release or manual_query):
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
    return sorted(options,key=lambda c:-c['score']),winner,reason

def lock_key(value):
    import hashlib
    key=int.from_bytes(hashlib.sha256(value.encode()).digest()[:8],'big',signed=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)',[key])

def mapped(kind,external,model,defaults):
    external=valid_id(external)
    row=ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,external_id=external,entity_id__isnull=False).first()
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
    row=ExternalIdentity.objects.filter(provider='musicbrainz-credit',kind='artist',external_id=key,entity_id__isnull=False).first()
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
    existing=ExternalIdentity.objects.filter(provider='musicbrainz',kind='album',external_id=group['id'],entity_id__isnull=False).first()
    album=Album.objects.get(pk=existing.entity_id) if existing else mapped('album',group['id'],Album,{'title':group.get('title') or release['title'],'artist':artist(release.get('artist-credit')),'provenance':provenance})
    edition_row=ExternalIdentity.objects.filter(provider='musicbrainz',kind='edition',external_id=release['id'],entity_id__isnull=False).first()
    release_artist=artist(release.get('artist-credit')) if not edition_row else None
    edition=mapped('edition',release['id'],Edition,{'album':album,'album_artist':release_artist,'album_artist_credit':m.artist_credit(release.get('artist-credit')),'title':release['title'],'date':(release.get('date') or ''),'country':(release.get('country') or ''),'provenance':provenance})
    if (not edition.album_artist_id or not edition.album_artist_credit or edition.provenance.get('album_artist_source')=='historical_album_credit') and 'album_artist' not in edition.manual_fields:
        edition.album_artist=release_artist or artist(release.get('artist-credit'))
        edition.album_artist_credit=m.artist_credit(release.get('artist-credit'))
        edition.provenance={**edition.provenance,'album_artist_source':'release_credit'}
        edition.publication_dirty=True
        edition.save(update_fields=['album_artist','album_artist_credit','provenance','publication_dirty'])
    if edition.album_id!=album.pk:
        raise ValueError('Existing edition belongs to a different album')
    selected=None
    selected_manifest=None
    for medium in release['media']:
        for t in medium['tracks']:
            r=t['recording']
            existing=ExternalIdentity.objects.filter(provider='musicbrainz',kind='recording',external_id=r['id'],entity_id__isnull=False).first()
            recording=Recording.objects.get(pk=existing.entity_id) if existing else mapped('recording',r['id'],Recording,{'title':r['title'],'artist':artist(r.get('artist-credit') or t.get('artist-credit') or release.get('artist-credit')),'duration_ms':r.get('length') or t.get('length') or 0,'provenance':provenance})
            credit=m.artist_credit(t.get('artist-credit') or r.get('artist-credit') or release.get('artist-credit'))
            placement=Track.objects.filter(edition=edition,disc=medium['position'],position=t['position']).first()
            if placement:
                if placement.recording_id!=recording.pk:
                    raise ValueError('Existing track placement conflicts with provider manifest')
                mapped_track=ExternalIdentity.objects.filter(provider='musicbrainz',kind='track',external_id=t['id'],entity_id__isnull=False).first()
                if mapped_track and mapped_track.entity_id!=placement.pk:
                    raise ValueError('Existing external track mapping conflicts')
                if not mapped_track:
                    ExternalIdentity.objects.create(provider='musicbrainz',kind='track',external_id=t['id'],entity_id=placement.pk,evidence=provenance)
            else:
                placement=mapped('track',t['id'],Track,{'edition':edition,'recording':recording,'disc':medium['position'],'position':t['position'],'title':t.get('title') or r['title'],'provenance':{**provenance,'track_artist_credit':credit}})
                if (placement.edition_id,placement.recording_id,placement.disc,placement.position)!=(edition.pk,recording.pk,medium['position'],t['position']):
                    raise ValueError('Conflicting track mapping')
            if credit and not placement.provenance.get('track_artist_credit') and 'artist' not in placement.manual_fields:
                placement.provenance={**placement.provenance,'track_artist_credit':credit}
                placement.save(update_fields=['provenance'])
            if t['id']==choice['track_id'] and r['id']==choice['recording_id']:
                if selected or (medium['position'],t['position'])!=(choice['disc'],choice['position']):
                    raise ValueError('Selected track position changed or is ambiguous. Review the edition again.')
                selected=placement
                selected_manifest=(medium,t)
    if not selected:
        raise ValueError('Selected placement is no longer in release')
    from .metadata_facts import capture_release
    capture_release(release,selected,*selected_manifest)
    return selected
