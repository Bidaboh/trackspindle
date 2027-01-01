"""Keep a dependent placement out of later independent audio and album votes.

These markers never change audio eligibility or the expected tracklist. Writers
run within the same association transaction as the placement or retained copy.
"""
from django.db.models import Case, Exists, OuterRef, Q, When
from django.utils import timezone

from .models import BestMatchPlacement, Job, PlacementReturn, Publication


def best_match(choice):
    return ('best_match' in choice or choice.get('route_code') == 'best_match'
            or choice.get('route') == 'Best match')


def record(row, choice, asset, track, *, manual=False):
    if manual:
        # Follow only the lineage of the staff-verified pair on this track.
        # inherit() preserves the originating job even for an archived Share
        # copy that may later be registered again with identical bytes.
        approved = Q(asset=asset)
        returned = row.result.get('manual_return') or {}
        if returned.get('review'):
            restored = PlacementReturn.objects.filter(review_id=returned['review'],
                track=track, restored_at__isnull=False).values('asset_id')
            approved |= Q(asset_id__in=restored)
        placements = uncontested(BestMatchPlacement.objects.filter(track=track))
        verified = placements.filter(approved).values('job_id')
        placements.filter(job_id__in=verified).delete()
    elif choice.get('copy_proof') and choice.get('method')!='exact_bytes':
        # Preserve the original marker if the accepted source is byte-identical.
        # A new duplicate must never become an independent album vote.
        BestMatchPlacement.objects.get_or_create(asset=asset,track=track,defaults={
            'job':row,'inferred':False,'explanation':{'profile':'best_match',
            'reason':('Acoustic identity and timing agree with the existing retained position.'
                      if choice.get('method')=='retained_acoustic' else
                      'Verified copy of the retained audio at the same position.')}})
    elif best_match(choice):
        explanation = choice['best_match']
        if not isinstance(explanation, dict) or not explanation:
            raise ValueError('Missing Best match placement evidence.')
        BestMatchPlacement.objects.update_or_create(asset=asset, track=track, defaults={
            'job': row, 'created_at': timezone.now(), 'explanation': explanation,
            'inferred': explanation.get('inferred', explanation.get('edition_inferred')) is True})


def inherit(copies):
    """Propagate a placement to tag-only copies and converted Share outputs.

    Each (track, source, output) edge is from the verified registration. Do not
    infer a link from matching tags, a recording ID or similar audio.
    """
    edges = {}
    for track, source, output in copies:
        if source and str(source) != str(output):
            edges.setdefault((str(track), str(source)), set()).add(output)
    if not edges:
        return
    sources = BestMatchPlacement.objects.filter(
        asset_id__in={key[1] for key in edges}, track_id__in={key[0] for key in edges})
    derived = [BestMatchPlacement(track_id=row.track_id, asset_id=output,
        job_id=row.job_id, inferred=row.inferred, explanation=row.explanation)
        for row in sources for output in edges.get((str(row.track_id), str(row.asset_id)), ())]
    if derived:
        BestMatchPlacement.objects.bulk_create(derived, update_conflicts=True,
            unique_fields=['asset','track'], update_fields=['job','inferred','explanation','created_at'])


def uncontested(rows):
    """A manual hold outranks saved quality and duplicate preferences."""
    return rows.filter(~Exists(PlacementReturn.objects.filter(
        asset_id=OuterRef('asset_id'), track_id=OuterRef('track_id'), restored_at=None)))


def require_uncontested(track_id, *assets):
    if PlacementReturn.objects.filter(track_id=track_id, asset_id__in=assets, restored_at=None).exists():
        raise ValueError('A source or prepared copy was returned to Review. Resolve the placement first.')


def pending_share(edition):
    return Exists(Publication.objects.filter(edition_id=OuterRef(edition),
        state__in=['withdrawal_pending','withdrawal_blocked']))


def independent_locations(rows):
    """Exclude exact challenged or inferred pairs, including managed derivatives."""
    dependent = BestMatchPlacement.objects.filter(asset_id=OuterRef('asset_id'), track_id=OuterRef('track_id'))
    return uncontested(rows).filter(~Exists(dependent)).exclude(
        Q(role='share', managed=True) & pending_share('track__edition_id'))


def dependent_jobs(jobs):
    """A new, unplaced scan of inferred bytes is not an independent neighbor."""
    def blocked(query):
        assets = query.filter(asset_id=OuterRef('location__asset_id'))
        return Case(When(location__track_id=None, then=Exists(assets)),
                    default=Exists(assets.filter(track_id=OuterRef('location__track_id'))))
    return set(Job.objects.filter(pk__in=jobs).filter(
        blocked(BestMatchPlacement.objects.all()) |
        blocked(PlacementReturn.objects.filter(restored_at=None)) |
        (Q(location__role='share', location__managed=True) & pending_share('location__track__edition_id')) |
        Exists(BestMatchPlacement.objects.filter(job_id=OuterRef('pk')))
    ).values_list('pk', flat=True))


def original_raw_jobs(jobs):
    """Permit only the original, still-bound input to describe its own bytes."""
    from .models import MetadataCopy
    asset = OuterRef('location__asset_id')
    return set(Job.objects.filter(pk__in=jobs, kind='raw', location__role='raw',
        location__managed=False, location__present=True).exclude(
        location__asset__quality__contains={'publication_derivative':True}).filter(
            Exists(BestMatchPlacement.objects.filter(job_id=OuterRef('pk'), asset_id=asset,
                                                    track_id=OuterRef('location__track_id'))),
            ~Exists(PlacementReturn.objects.filter(asset_id=asset, restored_at=None)),
            ~Exists(MetadataCopy.objects.filter(output_id=asset))
        ).values_list('pk', flat=True))
