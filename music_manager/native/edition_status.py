"""Read-only visibility of provider editions after a protected correction."""
from django.db.models import Exists, F, OuterRef, Q, TextField, Value
from django.db.models.fields.json import KT, KeyTextTransform
from django.db.models.functions import Cast

from .models import (Edition, ExternalIdentity, FileOperation, Job, Location, MaintenanceEvent,
                     MetadataFact, MetadataRequest, PlacementReturn, Publication,
                     Review, ReviewCandidate, ReviewDecision, Track)


def corrected(config):
    # A detached file, a queued decision or a sibling with a similar title
    # alone cannot mark an edition as superseded. Follow the completed
    # decision to the exact same recording and slot on a populated sibling.
    target = Location.objects.filter(
        Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH']) |
        Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']),
        present=True,managed=True,asset__isnull=False,
        track__edition__album_id=OuterRef('track__edition__album_id'),
        track__recording_id=OuterRef('track__recording_id'),
        track__position=OuterRef('track__position'),track__disc=OuterRef('track__disc')
    ).exclude(track__edition_id=OuterRef('track__edition_id')).alias(
        installed=Cast('track_id',TextField())).filter(installed=OuterRef('placed'))
    return PlacementReturn.objects.filter(restored_at=None,review__state='resolved',
        review__job__state='succeeded',review__reviewdecision__decision__action='approve',
        review__reviewdecision__decision__has_key='edition_reconciliation'
    ).alias(placed=KeyTextTransform('track_id','review__job__result'),
            approved=KeyTextTransform('local_track_id','review__reviewdecision__decision__candidate')
    ).filter(Exists(target),placed=F('approved')).values('track__edition_id')


def new_activity():
    """Keep work visible even when its file was detached or only a raw job exists."""
    pk = OuterRef('pk')
    edition_text = Cast(pk, TextField())
    tracks = Track.objects.filter(edition_id=OuterRef(OuterRef('pk'))).annotate(
        text_id=Cast('pk',TextField())).values('text_id')
    releases = ExternalIdentity.objects.filter(provider='musicbrainz',kind='edition',
        entity_id=OuterRef(OuterRef('pk'))).values('external_id')
    active = ('pending','approved','retrying')
    linked = Review.objects.filter(state__in=active).alias(
        held_track=KeyTextTransform('track_id','job__result')).filter(
            Q(job__location__track__edition_id=pk) | Q(held_track__in=tracks))
    # Weak alternative hits across multiple releases do not require an
    # edition. Keep direct claims, manual selections and sole options visible.
    other = ReviewCandidate.objects.filter(review_id=OuterRef('review_id')).exclude(pk=OuterRef('pk'))
    claims = ReviewCandidate.objects.filter(review__state__in=active).alias(
        release=KT('evidence__release_id'), local=KT('evidence__local_track_id'),
        edition=KT('evidence__edition_uuid')
    ).filter(Q(release__in=releases) | Q(local__in=tracks) | Q(edition=edition_text)).filter(
        Q(evidence__edition_match=True) | Q(evidence__placement_match=True) |
        Q(evidence__manual_lookup=True) | ~Exists(other))
    decisions = ReviewDecision.objects.filter(decision__action='approve').alias(
        approved=KT('decision__candidate__edition_uuid')).filter(approved=edition_text).filter(
            Q(actor__isnull=False) | Q(review__state__in=active))
    operations = FileOperation.objects.filter(state__in=['pending','conflict']).alias(
        track_ref=KT('details__track'),edition_ref=KT('details__edition')).filter(
        Q(job__edition_id=pk) | Q(job__location__track__edition_id=pk) |
        Q(track_ref__in=tracks) | Q(edition_ref=edition_text))
    assets = MaintenanceEvent.objects.filter(kind='cover_install',state__in=['staging','ready','recorded']
        ).exclude(state='recorded',details__has_key='cleanup_closed_by').alias(
            ref=KT('details__edition')).filter(ref=edition_text)
    requests = MetadataRequest.objects.filter(state__in=['queued','running']).filter(
        Q(edition_id=pk) | Q(track__edition_id=pk))
    facts = MetadataFact.objects.filter(selected=True,manual=True)
    return [linked, claims, decisions, operations, assets, requests,
            facts.filter(edition_id=pk),facts.filter(track__edition_id=pk),
            facts.filter(medium__edition_id=pk),facts.filter(recording__track__edition_id=pk),
            facts.filter(album_id=OuterRef('album_id'))]


def inactive(config):
    # Restrict this projection to reconciled sources. Never delete or mutate
    # an edition, its tracklist, a return receipt or publication history.
    pk = OuterRef('pk')
    tracks = Track.objects.filter(edition_id=pk)
    protected = tracks.filter(~Q(manual_fields=[]) | ~Q(recording__manual_fields=[]) |
                              Q(provenance__has_key='preferred_pre_share_asset'))
    present = Location.objects.filter(track__edition_id=pk,present=True,
                                       role__in=['pre-share','jellyfin','share'])
    pending = PlacementReturn.objects.filter(track__edition_id=pk,
        review__state__in=['approved','pending','retrying'])
    # Historical failures may have been repaired by a later job. Outstanding
    # intents and current publication conflicts are checked independently.
    work = Job.objects.filter(edition_id=pk,state__in=['running','queued','review'])
    published = Publication.objects.filter(edition_id=pk).exclude(
        state__in=['withdrawn','incomplete','incompatible'],details__manifest__isnull=True)
    return Edition.objects.filter(pk__in=corrected(config),local_state='',manual_fields=[],
        album__manual_fields=[],album__merged_into=None).exclude(provenance__has_key='artwork_review').filter(
        ~Exists(present),~Exists(protected),~Exists(pending),~Exists(work),~Exists(published),
        *(~Exists(query) for query in new_activity()))


def visible(query, config, activity):
    archived = Q(pk__in=inactive(config).values('pk'))
    if activity == 'all':
        return query.annotate(inactive=archived)
    return query.filter(archived if activity == 'inactive' else ~archived).annotate(
        inactive=Value(activity == 'inactive'))


def history(edition):
    """Follow both ends of the correction through its durable review, once per decision."""
    from uuid import UUID
    from django.db.models import Subquery
    origins = PlacementReturn.objects.filter(track__edition=edition).values('review_id')
    decisions = ReviewDecision.objects.filter(decision__action='approve',
        decision__has_key='edition_reconciliation').alias(target=KT('decision__candidate__edition_uuid'))
    # Two independently indexed lookups, with no traversal of global event history.
    ids = decisions.filter(review_id__in=origins).values('pk').union(
        decisions.filter(target=str(edition.pk)).values('pk'))
    source = PlacementReturn.objects.filter(review_id=OuterRef('review_id')).order_by('pk')
    rows = ReviewDecision.objects.filter(pk__in=ids).annotate(
        old=Subquery(source.values('track__edition_id')[:1]),
        new=KT('decision__candidate__edition_uuid'),chosen=KT('decision__candidate__local_track_id'),
        final=KeyTextTransform('track_id','review__job__result'),
        disc=Subquery(source.values('track__disc')[:1]),position=Subquery(source.values('track__position')[:1]),
    ).order_by('-created_at','-pk').values('created_at','old','new','disc','position','chosen','final',
        'actor_id','review__job_id','review__job__state','review__state')[:10]
    for row in rows:
        try:
            destination = UUID(str(row['new']))
        except ValueError:
            continue
        incoming = destination == edition.pk
        state = row['review__job__state']
        if state == 'succeeded':
            state = ('completed' if row['review__state']=='resolved' and row['chosen'] and
                     row['chosen']==row['final'] else 'changed')
        yield dict(when=row['created_at'], disc=row['disc'], position=row['position'],
                   incoming=incoming, other=row['old'] if incoming else destination,
                   automatic=row['actor_id'] is None, state=state, job=row['review__job_id'])
