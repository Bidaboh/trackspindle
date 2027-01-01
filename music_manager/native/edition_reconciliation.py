"""Explicit reassignment of one retained recording between sibling releases."""
from dataclasses import dataclass

from django.db.models import Q
from django.utils import timezone

from . import configuration, identification_policy, identity, local_identity, return_review, review_withdrawal
from .identification_evidence import digest
from .models import Event, FileOperation, Location, PlacementReturn, ReviewCandidate, ReviewDecision, Track

Error = return_review.ReturnReviewError


def slot(release, disc, position):
    mapping = identity.unique_mapping(provider='musicbrainz',kind='edition',external_id=release)
    track = mapping and Track.objects.select_related('edition__album_artist','edition__album','recording__artist').filter(
        edition_id=mapping.entity_id,disc=disc,position=position).first()
    if not track:
        raise Error('Both releases must already have this position in the catalog.')
    return track


@dataclass(frozen=True)
class Correction:
    source: str
    target: str
    disc: int
    position: int
    destination: Track
    revision: str
    automatic: dict | None = None

    def recheck(self, plan, config):
        source = slot(self.source,self.disc,self.position)
        target = slot(self.target,self.disc,self.position)
        current = compare(source,target,plan,self.source,self.target,config)
        if self.automatic:
            from .automatic_edition import validate
            if validate(plan,target,config)!=self.automatic:
                raise Error(return_review.STALE)
        if current.revision!=self.revision or current.destination.pk!=self.destination.pk:
            raise Error(return_review.STALE)

    def approve(self, review, actor, config):
        # A system decision always carries its exact proof. No staff identity is borrowed.
        if (actor is None)!=bool(self.automatic):
            raise Error(return_review.STALE)
        job = review.job
        data = job.result['analysis']
        option = local_identity.candidate(self.destination,data,'manual_catalog')
        if option.get('version_conflict'):
            raise Error('Conflicting versions require a manual review.')
        identification_policy.assess_local([option],data,config)
        option.update(manual_lookup=not bool(self.automatic),eligible=False)
        if self.automatic:
            option.update(route='Best match',best_match=dict(profile='best_match',inferred=True,
                reason='Matching tracklists and retained album coverage',edition_reconciliation=True,
                release_id=self.target,position=self.position,disc=self.disc,
                recording_id=option['catalog_recordings'][0],track_id=option['catalog_tracks'][0]))
        candidate = ReviewCandidate.objects.create(review=review,evidence=option,score=option['score'])
        ReviewDecision.objects.create(review=review,actor=actor,decision={
            'action':'approve','candidate':option,'candidate_id':candidate.pk,'original_rank':None,
            'edition_reconciliation':{'source':self.source,'target':self.target,'revision':self.revision,
                                       **({'automatic':True,**self.automatic} if self.automatic else {})}})
        review.state='approved'
        review.save(update_fields=['state','updated_at'])
        job.state='queued'
        job.step='review_retry'
        job.finished_at=None
        job.available_at=timezone.now()
        job.save(update_fields=['state','step','finished_at','available_at','updated_at'])
        if self.automatic:
            Event.objects.create(job_id=self.automatic['origin'],kind='edition_reconciliation',
                message='Best Match queued a protected edition correction.',
                data=dict(outcome='queued',reason='dominant_sibling',correction_job=str(job.pk),**self.automatic))
        Event.objects.create(job=job,kind='review_decision',message='approve',
                             data={'actor':actor.pk if actor else None,'edition_reconciliation':self.revision})


def available(target):
    return not (Location.objects.filter(track=target,present=True,role__in=['pre-share','jellyfin','raw']).exists()
        or PlacementReturn.objects.filter(track=target,restored_at=None).exists()
        or FileOperation.objects.filter(details__track=str(target.pk),state__in=['pending','conflict']).exists())


def compare(source,target,plan,srid,trid,config):
    old, new = source.edition, target.edition
    if (source.pk!=plan['track'].pk or old.pk==new.pk or old.album_id!=new.album_id
            or old.album.merged_into_id or not old.album_artist_id or old.album_artist_id!=new.album_artist_id
            or source.recording_id!=target.recording_id or source.recording.manual_fields
            or old.local_state or new.local_state or source.manual_fields or target.manual_fields
            or old.manual_fields or new.manual_fields or old.album.manual_fields):
        raise Error('Choose unprotected provider editions of one album with the same recording at this position.')
    tracks = [source,target]
    mapping = local_identity.mappings(tracks)
    if (mapping.get(('edition',old.pk))!={srid} or mapping.get(('edition',new.pk))!={trid}
            or len(mapping.get(('recording',source.recording_id),()))!=1
            or any(len(mapping.get(('track',t.pk),()))!=1 for t in tracks)):
        raise Error('Unique recording and release-track mappings are required.')
    roles = ['pre-share','jellyfin']
    if plan['source'].role not in roles or not plan['source'].managed:
        raise Error('Choose an existing managed pre-share or playback source.')
    if not available(target) or review_withdrawal.preview(new,config,[])['blocked']:
        raise Error('The target position is occupied, disputed or busy.')
    if any(a['blocked'] for a in plan['albums']):
        raise Error('Wait for outstanding album operations before changing a placement.')
    if Location.objects.filter(track=source,present=True,role__in=roles).exclude(
            pk__in=[loc.pk for loc in plan['locations']]).exists():
        raise Error('Other source versions need an individual placement decision.')
    # Bind both provider maps as well as the live source and target roster.
    revision = digest([plan['revision'],srid,trid,str(target.pk),str(target.recording_id),
        new.roster_revision,new.title,new.date,new.country,str(new.album_id),new.album_artist_credit,
        str(new.album_artist_id),target.title,target.disc,target.position,
        sorted([kind,str(pk),sorted(ids)] for (kind,pk),ids in mapping.items())])
    return Correction(srid,trid,target.disc,target.position,target,revision)


def preview(actor,source_release,target_release,disc,position):
    source = slot(source_release,disc,position)
    target = slot(target_release,disc,position)
    plan = return_review.preview(track_id=source.pk,actor=actor)
    return plan, compare(source,target,plan,source_release,target_release,configuration.effective())


def protected_singleton(original, root, base, target):
    """A protected correction may leave the old recording alone at the base.
    Never reuse that path. Only the approved edition's sibling can be chosen.
    """
    import stat
    from . import discovery, retention

    rows = list(original[:2])
    if len(rows)!=1:
        return False
    old = rows[0]
    if (not old.managed or not old.asset_id or old.track_id
            or not PlacementReturn.objects.filter(
                Q(review__reviewdecision__actor__isnull=False) |
                Q(review__reviewdecision__decision__edition_reconciliation__automatic=True),
                location=old,generation=old.generation,
                asset_id=old.asset_id,restored_at=None,review__state__in=['approved','resolved'],
                review__reviewdecision__decision__action='approve',
                review__reviewdecision__decision__has_key='edition_reconciliation',
                review__reviewdecision__decision__candidate__edition_uuid=str(target.edition_id)).exists()):
        return False
    path = retention.safe_path(root,old.relative_path)
    if path.parent!=base or not path.exists():
        return False
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and discovery.observation_matches(
        info,old.signature,old.portable_signature) and
        all(item==path or item.suffix.casefold() not in discovery.AUDIO_SUFFIXES for item in base.iterdir()))
