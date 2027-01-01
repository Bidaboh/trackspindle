"""Best Match reuse of an occupied, verified slot. Never a new album vote."""
from django.db.models import Exists, OuterRef, Q

from . import (album_consensus, catalog_agreement, identification_policy, identification_routes,
               local_identity, pcm, upgrades)
from .models import AudioAsset, BestMatchPlacement, Location, PlacementReturn, Track


def occupied_copy_tolerance(tags, scores, recording, track):
    # Small encoder padding differences need independent slot and date support.
    from . import matching
    expected={'album':track.edition.title,'artist':track.recording.artist.name if track.recording.artist_id else '',
              'date':track.edition.date,'title':track.title}
    if (scores.get(recording,0)>=.99 and tags.get('tracknumber') and len(tags['tracknumber'])==1
            and matching.number_key(tags['tracknumber'][0])==str(track.position)
            and all(value and tags.get(key)==[value] for key,value in expected.items())
            and track.disc==1 and tags.get('discnumber',['1'])==['1']
            and not Track.objects.filter(edition=track.edition).exclude(disc=1).exists()):
        return 500
    return 250


def complete(edition_id,config):
    """A catalog signal only. Retention still validates the actual files."""
    from .publication import eligible_sources
    eligible=eligible_sources(config).filter(managed=True,track_id=OuterRef('pk'))
    tracks=Track.objects.filter(edition_id=edition_id)
    return tracks.exists() and not tracks.filter(~Exists(eligible)).exists()


def retained_slot(asset,data,policy,config,exact,audit,recording,*,lock):
    """Recognize a second encoding of one occupied position, never create a new slot."""
    from . import acoustid, catalog_search, matching, placement_proof
    tags=data['tags']
    sparse=not all(catalog_search.single(tags,key) for key in ('artist','album','tracknumber'))
    title=catalog_search.single(tags,'title')
    scores=acoustid.evidence(data['acoustid'])['scores']
    if (not title or tags.get('edition_version') or not data['acoustid'].get('binding')
            or scores.get(recording,0)<(.99 if sparse else .95)
            or any(score>=.80 for rid,score in scores.items() if rid!=recording)
            or data.get('scanner_error') or asset.quality.get('publication_derivative')
            or sparse and not upgrades.eligible_lossless(asset)
            or any(v.get('acoustic_overflow') or v.get('exact_overflow') for v in exact)
            or catalog_agreement.exact_rows(exact)
            or (data.get('disc_evidence') or {}).get('incomplete')
            or policy.get('IDENTIFY_FILENAME_HINTS') and (data.get('filename') or {}).get('conflicts')):
        return
    internal=catalog_agreement.mapped('recording',recording)
    if not internal:
        return
    audit.update(method='retained_acoustic',status='ambiguous')
    slots=list(Track.objects.filter(Q(recording_id=internal) | Q(
        edition__local_state__in=('draft','confirmed'),
        recording_id__in=catalog_search.linked_recordings([recording]))).values_list('pk',flat=True)[:2])
    if len(slots)!=1 or any(v.get('local_track_id')!=str(slots[0]) for v in exact):
        return
    rows=Location.objects.filter(track_id=slots[0],role='pre-share',present=True).select_related(
        'asset','track__recording__artist','track__edition__album_artist','track__edition__album')
    if lock:
        rows=rows.select_for_update(of=('self',))
    found=list(rows.order_by('pk')[:2])
    if len(found)!=1:
        audit['status']='ambiguous' if found else 'missing'
        return
    loc=found[0]
    track=loc.track
    audit.update(status='conflict',occupied=True)
    if (not loc.managed or loc.root!=config['PRE_SHARE_DIRECTORY_PATH'] or not loc.asset_id
            or not placement_proof.independent_locations(Location.objects.filter(pk=loc.pk)).exists()
            or track.edition.local_state or track.edition.album.merged_into_id
            or any(v.manual_fields for v in (track,track.recording,track.edition,track.edition.album))
            or track.provenance.get('preferred_pre_share_asset')
            or PlacementReturn.objects.filter(Q(asset=asset)|Q(track=track),restored_at=None).exists()
            or not complete(track.edition_id,config)):
        return
    if lock:
        locked=AudioAsset.objects.select_for_update().filter(pk__in=[asset.pk,loc.asset_id]).order_by('pk')
        assets={v.pk:v for v in locked}
        if len(assets)!=2 or assets[asset.pk].sha256!=asset.sha256:
            return
        asset,loc.asset=assets[asset.pk],assets[loc.asset_id]
    old=loc.asset
    now_ms=asset.technical.get('duration_ms')
    old_ms=old.technical.get('duration_ms')
    if (not upgrades.verified_genuine(old) or not upgrades.positive(now_ms) or not upgrades.positive(old_ms)
            or now_ms!=data['technical'].get('duration_ms') or abs(now_ms-old_ms)>occupied_copy_tolerance(tags,scores,recording,track)
            or asset.technical.get('channels')!=old.technical.get('channels')
            or not (upgrades.eligible_lossless(asset) or upgrades.lossy(asset))
            or upgrades.better(asset,old) or not sparse and not upgrades.better(old,asset)):
        return
    item=local_identity.candidate(track,data,'retained_acoustic')
    item.update(unique_acoustic=True,recording_match=True)
    identification_policy.assess_local([item],data,policy)
    link=item.get('provider_link')
    if (not link or link['recording_id']!=recording or item.get('filename_conflicts')
            or item.get('outside_tolerance') or item.get('code_conflict')
            or item.get('duration_delta_ms') is None or item['duration_delta_ms']>1000
            or item.get('title_relation')!='same' or matching.title_relation(title,track.recording.title)!='same'
            or not all(item['text'].get(k) for k in ('artist','album','title'))
            or catalog_agreement.local_block(item,data,policy)):
        return
    quality='weaker' if upgrades.better(old,asset) else 'compare'
    audit.update(status='matched',quality=quality,dependent=False,
                 recording=recording,edition=link['release_id'],track=link['track_id'])
    item.update(route='Catalog consensus',catalog_basis=[],
        catalog_agreement='Unique acoustic recording and timing agree with one retained position on a complete album.',
        copy_proof=dict(source=str(loc.pk),observation=album_consensus.retained_observation(loc),
                        dependent=False,sparse=sparse,quality=quality,relative_ms=abs(now_ms-old_ms)))
    return item


def propose(asset, data, policy, config, exact, audit, *, lock=False):
    """Prefer exact files or samples. Allow narrow, independently supported occupied slots."""
    from .provider_outage import acoustic_gap
    outage=acoustic_gap(data)
    if (policy.get('IDENTIFY_PROFILE')!='best_match' or not policy.get('IDENTIFY_CATALOG')
            or not policy.get('IDENTIFY_ACOUSTID') or (not outage and data.get('acoustid',{}).get('status')!='complete')
            or not (upgrades.eligible_lossless(asset) or upgrades.lossy(asset)) or asset.sha256!=data.get('sha256')
            or (data.get('sections') or {}).get('conflicts')):
        return
    hits=identification_routes.recording_hits(policy,data)
    if (not outage and len(hits)!=1) or (outage and data['acoustid'].get('matches')!=[]):
        return
    audit.update(status='missing')
    match=Q(asset_id=asset.pk)
    if asset.pcm_sha256 and asset.pcm_sha256==pcm.key(data.get('canonical_pcm')):
        match = Q(asset_id__in=AudioAsset.objects.filter(pcm_sha256=asset.pcm_sha256).values('pk'))
    rows=Location.objects.filter(match,role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],
        present=True,track__isnull=False).select_related('asset','track__recording__artist',
        'track__edition__album_artist','track__edition__album').order_by('pk')
    if lock:
        rows=rows.select_for_update(of=('self','asset'))
    retained=list(rows[:2])
    if not retained and not outage:
        return retained_slot(asset,data,policy,config,exact,audit,next(iter(hits)),lock=lock)
    if not retained or not upgrades.eligible_lossless(asset):
        return
    audit.update(occupied=True,status='ambiguous')
    if len(retained)!=1:
        return
    loc=retained[0]
    track=loc.track
    method='exact_bytes' if asset.pk==loc.asset_id else 'exact_pcm'
    audit.update(method=method,status='conflict')
    if (not loc.managed or not upgrades.eligible_lossless(loc.asset) or track.edition.local_state
            or track.manual_fields or track.recording.manual_fields or track.edition.manual_fields
            or track.edition.album.manual_fields or track.edition.album.merged_into_id
            or track.provenance.get('preferred_pre_share_asset')
            or PlacementReturn.objects.filter(track=track,restored_at=None).exists()
            or Location.objects.filter(track=track,role='pre-share',present=True).exclude(pk=loc.pk).exists()
            or any(o.get('exact_overflow') or o['local_track_id']!=str(track.pk)
                   for o in catalog_agreement.exact_rows(exact))):
        return
    item=local_identity.candidate(track,data,method)
    identification_policy.assess_local([item],data,policy)
    link=item.get('provider_link')
    if (not link or (not outage and {link['recording_id']}!=hits) or not local_identity.exact_enabled(item,policy)
            or item.get('filename_conflicts') or item.get('outside_tolerance') or item.get('code_conflict')
            or item.get('duration_delta_ms') is None or item['duration_delta_ms']>policy['IDENTIFY_DURATION_MS']):
        return
    audit.update(recording=link['recording_id'],edition=link['release_id'],track=link['track_id'])
    tags=data['tags']
    sparse=not all(len(tags.get(k,[]))==1 for k in ('title','artist','album','tracknumber'))
    if outage:
        # No inference from silence. Exact audio must independently agree
        # with the full tagged position on one uncontested managed source.
        from .placement_proof import independent_locations
        if (sparse or not independent_locations(Location.objects.filter(pk=loc.pk)).exists()
                or item.get('conflicts') or data['identifiers'].get('invalid')
                or Location.objects.filter(present=True,role__in=['pre-share','jellyfin'],
                    track__recording_id=track.recording_id).exclude(track=track).exists()):
            return
        audit['without_acoustid']=True
    if sparse:
        # Missing metadata cannot establish an edition. Reuse only an occupied
        # slot in a complete album without competing retained placements.
        if (tags.get('edition_version') or item.get('conflicts') or item.get('version_conflict')
                or not complete(track.edition_id,config)
                or Location.objects.filter(present=True,role__in=['pre-share','jellyfin'],
                    track__recording_id=track.recording_id).exclude(track=track).exists()):
            return
    # A single malformed catalog number contributes no evidence. The remaining
    # valid codes and every release and recording identifier still have to match.
    from .best_match import _bad_number_only
    codes=data['identifiers']
    malformed=_bad_number_only(codes) and all(tags.get(k) for k in (
        'musicbrainz_recordingid','musicbrainz_albumid','musicbrainz_releasetrackid')) and bool(codes.get('isrc'))
    audit.update(dependent=BestMatchPlacement.objects.filter(track=track,asset=loc.asset).exists(),
                 quality='equivalent' if asset.pk==loc.asset_id or upgrades.same_lossless_pcm(asset,loc.asset) else 'compare')
    item.update(route='Catalog consensus',recording_match=True,
        catalog_basis=sorted(o['local_track_id'] for o in catalog_agreement.exact_rows(exact)),
        catalog_agreement='Verified permanent copy at this position',
        copy_proof=dict(source=str(loc.pk),observation=album_consensus.retained_observation(loc),
                        dependent=audit['dependent'],malformed=malformed,sparse=sparse,without_acoustid=outage))
    if catalog_agreement.local_block(item,data,policy):
        return
    audit['status']='matched'
    return item


def recording_hint(options,summary,data,policy):
    """Describe one corroborated recording without authorizing its placement."""
    if (policy.get('IDENTIFY_PROFILE')!='best_match' or summary.get('supported_recording')
            or summary.get('conflicts') or summary.get('temporary_provider')
            or (data.get('acoustid') or {}).get('status')!='complete'):
        return
    hits=identification_routes.recording_hits(policy,data)
    if len(hits)!=1:
        return
    rid=next(iter(hits))
    if any(v.lower()!=rid for v in data['tags'].get('musicbrainz_recordingid',[])):
        return
    placements=[v for v in options if (v.get('recording_id') or v.get('evidence_recording_id'))==rid
                and v.get('title_relation')=='same' and not v.get('recording_conflict')
                and not v.get('version_conflict') and not v.get('track_isrc_conflict')
                and (v.get('identifiers') or {}).get('isrc')!='different'
                and v.get('duration_delta_ms') is not None and v['duration_delta_ms']<=500
                and (v.get('method') in ('exact_pcm','exact_bytes') and local_identity.exact_enabled(v,policy)
                     or 'artist' in v.get('matched_fields',[]) and v.get('unique_acoustic'))]
    if placements:
        summary['supported_recording']=dict(recording=rid,position=False,
            reason='Audio and timing support this recording. The release and position still need confirmation.')
