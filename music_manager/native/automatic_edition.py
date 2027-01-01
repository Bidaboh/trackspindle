"""Reconcile inferred placements after related work settles, never at startup."""
from dataclasses import replace
import logging

from django.db.models import F, Q

from . import (album_consensus, edition_reconciliation as er, identity, local_identity,
               placement_proof, restore_dispatch, return_review, upgrades)
from .accounts import maintenance_pending
from .identification_evidence import digest
from .models import (AlbumObservation, BestMatchPlacement, Control, Edition, Event, Job,
                     Location, PlacementReturn, ReviewDecision, Track)

log = logging.getLogger(__name__)


def allowed(config, control):
    return (config['IDENTIFY_PROFILE']=='best_match' and config['MEDIA_WRITE_ENABLED']
            and control.adoption_scanned and not control.adoption_error and not control.review_sweeping and not control.paused
            and not maintenance_pending() and not restore_dispatch.blocked())


class Unsettled(er.Error):
    pass


def require(condition):
    if not condition:
        raise er.Error('The automatic edition comparison is inconclusive or has changed.')


def roster(edition):
    tracks = list(Track.objects.filter(edition=edition).select_related('recording__artist')
                  .order_by('disc','position'))
    ids = local_identity.mappings(tracks)
    require(tracks and not edition.local_state and not edition.manual_fields and not edition.album.manual_fields
            and not edition.album.merged_into_id and edition.album_artist_id and not edition.album_artist.merged_into_id)
    for track in tracks:
        require(not track.manual_fields and not track.recording.manual_fields
                and len(ids.get(('recording',track.recording_id),()))==1
                and len(ids.get(('track',track.pk),()))==1)
    releases = ids.get(('edition',edition.pk),set())
    require(len(releases)==1)
    signature = digest([str(edition.album_id),str(edition.album_artist_id),edition.title.casefold(),
        edition.album_artist_credit.casefold(),
        [[str(t.recording_id),t.title.casefold(),local_identity.track_artist(t).casefold()] for t in tracks]])
    return tracks, next(iter(releases)), signature


def coverage(album_id, config):
    """Count distinct retained positions and recordings, never copies of the same file."""
    rows = placement_proof.uncontested(Location.objects.filter(track__edition__album_id=album_id,
        role='pre-share',managed=True,present=True,root=config['PRE_SHARE_DIRECTORY_PATH'],
        asset__isnull=False)).select_related('asset','track').order_by('pk')
    groups = {}
    for loc in rows:
        if upgrades.eligible_lossless(loc.asset):
            groups.setdefault(loc.track.edition_id,{}).setdefault(loc.track_id,loc)
    return groups


def winner(groups):
    scores = sorted(((len({loc.track.recording_id for loc in v.values()}),k) for k,v in groups.items()),reverse=True)
    if scores and scores[0][0]>=3 and (len(scores)==1 or scores[0][0]>scores[1][0]):
        return scores[0][1]


def anchors(group):
    return {str(pk):dict(source=str(loc.pk),observation=album_consensus.retained_observation(loc))
            for pk,loc in group.items()}


def verify_peers(correction,config):
    """Read relied-on pre-share files under the edition locks, outside the transaction."""
    target = correction.destination
    witnesses = anchors(coverage(target.edition.album_id,config).get(target.edition_id,{}))
    require(witnesses and digest(witnesses)==correction.automatic['witnesses']
            and album_consensus.retained_files_current(witnesses,config))


def origin(track, loc):
    # Only a worker's inferred, originally accepted Best Match placement may move.
    marker = BestMatchPlacement.objects.filter(track=track,asset_id=loc.asset_id,inferred=True,
        job__kind='raw',job__state='succeeded').select_related('job').first()
    require(marker and marker.explanation.get('profile')=='best_match')
    job = marker.job
    tags = job.result.get('analysis',{}).get('tags')
    require(isinstance(tags,dict) and not job.result.get('staff_placement')
            and not job.result.get('manual_return') and job.result.get('track_id')==str(track.pk)
            and not track.provenance.get('preferred_pre_share_asset')
            and not any(tags.get(k) for k in ('musicbrainz_albumid','musicbrainz_releasetrackid',
                'barcode','catalognumber','releasecountry','discogs_release_id'))
            and not ReviewDecision.objects.filter(review__job=job,actor__isnull=False,
                                                   decision__action='approve').exists())
    return marker


def compare(source, target, groups, marker):
    require(winner(groups)==target.edition_id and source.edition_id!=target.edition_id
            and source.recording_id==target.recording_id and source.disc==target.disc
            and source.position==target.position and er.available(target))
    old, srid, left = roster(source.edition)
    new, trid, right = roster(target.edition)
    require(left==right and old.index(source)==new.index(target)
            and marker.explanation.get('release_id')==srid
            and marker.explanation.get('position')==source.position
            and marker.explanation.get('disc')==source.disc)
    mapped = local_identity.mappings([source,target])
    legacy = marker.job.result['analysis']['tags'].get('musicbrainz_trackid',[])
    require(all(v==marker.explanation.get('recording_id') for v in legacy))
    require(mapped.get(('recording',source.recording_id))=={marker.explanation.get('recording_id')}
            and mapped.get(('track',source.pk))=={marker.explanation.get('track_id')})
    mapping = [(kind,str(pk),sorted(ids)) for (kind,pk),ids in mapped.items()]
    for kind,pk,ids in mapping:
        require(len(ids)==1)
        link = identity.unique_mapping(provider='musicbrainz',kind=kind,external_id=ids[0])
        require(link and str(link.entity_id)==pk)
    witnesses = digest(anchors(groups[target.edition_id]))
    return dict(source=srid,target=trid,disc=source.disc,position=source.position,witnesses=witnesses,
        source_count=len(groups.get(source.edition_id,{})),target_count=len(groups[target.edition_id]),
        alternatives=len(groups)-1,origin=str(marker.job_id),
        proof=digest([left,srid,trid,str(marker.job_id),str(source.pk),str(target.pk),
                      source.edition.roster_revision,target.edition.roster_revision,
                      witnesses,sorted(mapping)]))


def settled(marker):
    key = AlbumObservation.objects.filter(job=marker.job).values_list('album',flat=True).first()
    return not key or not AlbumObservation.objects.filter(album=key,job__state__in=['queued','running']).exists()


def validate(plan, target, config):
    source, loc = plan['track'],plan['source']
    require(loc.role=='pre-share' and loc.managed and upgrades.eligible_lossless(loc.asset)
            and all(l.managed or l.role=='raw' for l in plan['locations'])
            and not PlacementReturn.objects.filter(track=source).exists())
    marker = origin(source,loc)
    if not settled(marker):
        raise Unsettled('Related sources are still processing.')
    groups = coverage(source.edition.album_id,config)
    return compare(source,target,groups,marker)


def check_registration(review, track, config, expected):
    """The held source is detached. Check both mapped rosters and the leader again."""
    try:
        control = Control.objects.get(pk=1)
        require(allowed(config,control))
        held = PlacementReturn.objects.select_related('track__edition__album_artist','location').get(
            review=review,location_id=review.job.result['manual_return']['source'],restored_at=None)
        source = held.track
        require(held.location.generation==held.generation and held.location.asset_id==held.asset_id
                and held.location.track_id is None)
        marker = origin(source,held.location)
        groups = coverage(source.edition.album_id,config)
        fresh = compare(source,track,groups,marker)
        require(fresh['proof']==expected['proof'])
    except (er.Error,PlacementReturn.DoesNotExist):
        raise identity.SelectedPlacementError('Automatic edition comparison changed') from None


def proposal(album_id, config):
    """Pick one correction. Its retention will trigger another pass if needed."""
    groups = coverage(album_id,config)
    if len(groups)<2:
        return None, None, None
    leader = winner(groups)
    if not leader:
        return None, None, 'ambiguous'
    slots = Track.objects.filter(edition_id=leader)
    reason = 'ineligible'
    for source in Track.objects.filter(edition_id__in=set(groups)-{leader},
            pk__in=BestMatchPlacement.objects.filter(inferred=True,track__edition__album_id=album_id)
            .values('track_id')).order_by('edition_id','disc','position'):
        if source.pk not in groups[source.edition_id]:
            continue
        target = slots.filter(disc=source.disc,position=source.position,recording_id=source.recording_id).first()
        if not target:
            continue
        try:
            plan = return_review.preview(track_id=source.pk,actor=return_review.SYSTEM)
            auto = validate(plan,target,config)
            correction = er.compare(source,target,plan,auto['source'],auto['target'],config)
            return plan, replace(correction,automatic=auto), None
        except Unsettled:
            return None, None, 'unsettled'
        except (er.Error,identity.SelectedPlacementError):
            reason = 'protected'
    return None, None, reason


def queue(plan, correction, *, staff=None):
    return return_review.confirm(track_id=plan['track'].pk, actor=return_review.SYSTEM,
        revision=plan['revision'],reason='Best Match consolidated the same recording and position.',
        correction=correction,authorizer=staff)


def event(job, outcome, reason, **details):
    Event.objects.create(job=job,kind='edition_reconciliation',message='Best Match edition comparison',
                         data=dict(outcome=outcome,reason=reason,**details))


def after_job(job, config):
    # Keep failed background checks separate from the completed attempt.
    try:
        _after_job(job,config)
    except Exception:
        log.exception('Edition comparison deferred after completed work')


def _after_job(job, config):
    """Run only after a committed result and outside the original worker claim."""
    if job.kind not in ('raw','publish') or config['IDENTIFY_PROFILE']!='best_match':
        return
    try:
        row = Job.objects.filter(pk=job.pk,attempts=job.attempts,state__in=['succeeded','blocked','review']).only(
            'id','state','kind','edition_id').annotate(
                withdrawing=Q(result__has_key='review_withdrawal'),placed=F('result__track_id'),
                returned=Q(result__has_key='manual_return') | Q(result__analysis__return_source_checkpoint=True)).first()
        if not row or not allowed(config,Control.objects.get(pk=1)):
            return
        if row.kind=='publish':
            if row.withdrawing or row.state!='succeeded':
                return
            album = Edition.objects.filter(pk=row.edition_id).values_list('album_id',flat=True).first()
        else:
            track = row.placed
            if row.returned:
                automatic = ReviewDecision.objects.filter(review__job=row,actor__isnull=True,
                    decision__edition_reconciliation__automatic=True).values_list('decision__edition_reconciliation',flat=True).first()
                if not automatic:
                    return
                result = {'succeeded':'retained','blocked':'failed','review':'review'}[row.state]
                event(row,result,result,**automatic)
                if result!='retained':
                    return
            if track:
                if row.state=='succeeded':
                    from .identity_progress import album_notice
                    album_notice(row,track,config,regrouped=bool(row.returned))
                album = Track.objects.filter(pk=track).values_list('edition__album_id',flat=True).first()
            else:
                key = AlbumObservation.objects.filter(job=row).values_list('album',flat=True).first()
                if not key:
                    return
                albums = list(AlbumObservation.objects.filter(album=key,job__location__track__isnull=False)
                              .values_list('job__location__track__edition__album_id',flat=True).distinct()[:2])
                album = albums[0] if len(albums)==1 else None
        if not album or Edition.objects.filter(album_id=album).count()<2:
            return
        plan, correction, reason = proposal(album,config)
        if reason:
            event(row,'skipped',reason)
        if correction:
            queue(plan,correction)
    except er.Error:
        event(job,'skipped','changed')
